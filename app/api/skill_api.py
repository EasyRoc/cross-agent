"""
SKILL 管理 API 路由

提供分析 SKILL 模板的增删改查（需鉴权）。SKILL 全局共享（预置 + 用户
自定义），分析链路经 LLM 意图识别按名称命中后覆盖分析参数。

端点清单：
  GET    /api/skills            — SKILL 列表（按使用次数降序，需鉴权）
  POST   /api/skills            — 创建 SKILL（重名 409，需鉴权）
  PUT    /api/skills/{skill_id} — 更新 SKILL（需鉴权）
  DELETE /api/skills/{skill_id} — 删除 SKILL（需鉴权）
"""

import asyncio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.user_api import require_user
from app.memory.skill_store import get_skill_store
from app.models.enums import Platform, ALL_DIMENSIONS
from app.models.skill import Skill
from app.logger import get_logger

router = APIRouter(prefix="/api")
logger = get_logger(__name__)

# 输入上限：防滥用与超长 prompt 注入
MAX_NAME_LEN = 30
MAX_DESC_LEN = 200
MAX_INSTRUCTIONS_LEN = 500
MAX_LIST_ITEMS = 12


class SkillRequest(BaseModel):
    """创建/更新 SKILL 请求体"""

    name: str
    description: str = ""
    icon: str = "🛠"
    platforms: list[str] = Field(default_factory=lambda: ["全网"])
    dimensions: list[str] = Field(default_factory=list)
    time_range: str = "近30天"
    instructions: str = ""
    id: str = ""  # 更新时携带；创建时留空由服务端生成


def _sanitize(req: SkillRequest) -> Skill:
    """请求体 → 合法 Skill：文本截断 + 平台宽松消毒 + 维度严格枚举过滤

    维度必须过滤到枚举合法值：预设覆盖参数后下游按维度 fan-out 出
    N 个分析任务，非法维度会产生垃圾 LLM 调用；平台仅透传给采集器
    （未知平台由 tavily 网络检索兜底），做去空/去重/截断即可。
    """
    name = req.name.strip()[:MAX_NAME_LEN]
    if not name:
        raise HTTPException(status_code=400, detail="SKILL 名称不能为空")

    # tavily 为系统保留的检索通道，不作为用户可选平台
    platforms: list[str] = []
    for p in req.platforms:
        p = p.strip()[:12]
        if p and p != Platform.TAVILY.value and p not in platforms:
            platforms.append(p)
    platforms = platforms[:MAX_LIST_ITEMS]

    valid_dims = set(ALL_DIMENSIONS)
    dimensions = [d.strip() for d in req.dimensions if d.strip() in valid_dims][:MAX_LIST_ITEMS]

    time_range = req.time_range.strip()[:20] or "近30天"
    return Skill(
        id=req.id.strip(),
        name=name,
        description=req.description.strip()[:MAX_DESC_LEN],
        icon=(req.icon.strip() or "🛠")[:8],
        platforms=platforms or ["全网"],
        dimensions=dimensions,
        time_range=time_range,
        instructions=req.instructions.strip()[:MAX_INSTRUCTIONS_LEN],
    )


@router.get("/skills")
async def list_skills(user: dict = Depends(require_user)):
    """SKILL 列表（按使用次数降序，预置 + 用户自定义）"""
    skills = await asyncio.to_thread(get_skill_store().list_all)
    return {"skills": [s.model_dump() for s in skills]}


@router.post("/skills")
async def create_skill(req: SkillRequest, user: dict = Depends(require_user)):
    """创建 SKILL（名称唯一，重名返回 409）"""
    skill = _sanitize(req)
    skill.id = ""  # 创建一律由服务端生成 id，防客户端指定撞预置 id
    try:
        skill = await asyncio.to_thread(get_skill_store().save, skill)
    except Exception as e:
        # SQLite UNIQUE 冲突（name 重复）
        if "UNIQUE" in str(e):
            raise HTTPException(status_code=409, detail=f"SKILL 名称已存在: {skill.name}")
        raise
    logger.info("SKILL 已创建: %s (%s)", skill.name, skill.id)
    return {"skill": skill.model_dump()}


@router.put("/skills/{skill_id}")
async def update_skill(skill_id: str, req: SkillRequest, user: dict = Depends(require_user)):
    """更新 SKILL（整体替换可编辑字段）"""
    store = get_skill_store()
    existing = await asyncio.to_thread(store.get_by_id, skill_id)
    if not existing:
        raise HTTPException(status_code=404, detail="SKILL 不存在")
    skill = _sanitize(req)
    skill.id = skill_id
    try:
        skill = await asyncio.to_thread(store.save, skill)
    except Exception as e:
        if "UNIQUE" in str(e):
            raise HTTPException(status_code=409, detail=f"SKILL 名称已存在: {skill.name}")
        raise
    skill.use_count = existing.use_count  # upsert 不回写 use_count，显式还原
    logger.info("SKILL 已更新: %s (%s)", skill.name, skill.id)
    return {"skill": skill.model_dump()}


@router.delete("/skills/{skill_id}")
async def delete_skill(skill_id: str, user: dict = Depends(require_user)):
    """删除 SKILL"""
    deleted = await asyncio.to_thread(get_skill_store().delete, skill_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="SKILL 不存在")
    logger.info("SKILL 已删除: %s", skill_id)
    return {"message": "SKILL 已删除"}
