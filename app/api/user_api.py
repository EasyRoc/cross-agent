"""
用户与任务管理 API 路由

提供用户注册/登录、任务列表/详情/下载等 RESTful 接口。

端点清单：
  POST /api/register         — 用户注册
  POST /api/login            — 用户登录
  GET  /api/me               — 获取当前用户信息（需鉴权）
  GET  /api/memory           — 长期记忆摘要（偏好/分析历史/反馈历史，需鉴权）
  GET  /api/tasks            — 用户任务列表（需鉴权）
  GET  /api/tasks/{id}       — 任务详情（需鉴权）
  GET  /api/tasks/{id}/download/md   — 下载 Markdown 报告（需鉴权）
  GET  /api/tasks/{id}/download/pdf  — 下载 PDF 报告（需鉴权）
  GET  /api/tasks/{id}/download/zip  — 报告打包下载：md + 图表 + PDF（需鉴权）
  POST /api/tasks/{id}/retry — 重试落盘失败的任务，恢复报告文件（需鉴权）
"""

import asyncio
from pathlib import Path
from urllib.parse import quote
from fastapi import APIRouter, HTTPException, Header, Depends, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from app.auth import register_user, login_user, get_user_by_token, MAX_PASSWORD_BYTES
from app.config import settings
from app.memory.long_term import get_long_term_memory
from app.report.generator import commit_report_files
from app.task.manager import TaskManager
from app.logger import get_logger

router = APIRouter(prefix="/api")
logger = get_logger(__name__)


# ==================== 请求/响应模型 ====================


class RegisterRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str


# ==================== 鉴权依赖 ====================


async def require_user(authorization: str = Header(""), token: str = "") -> dict:
    """从 Authorization header 或 token 查询参数解析 JWT，返回用户信息"""
    token_value = token
    if authorization.startswith("Bearer "):
        token_value = authorization[7:]
    if not token_value:
        raise HTTPException(status_code=401, detail="缺少认证信息")
    # SQLite 查询为同步 I/O，放入线程池避免阻塞事件循环
    user = await asyncio.to_thread(get_user_by_token, token_value)
    if not user:
        raise HTTPException(status_code=401, detail="Token 无效或已过期")
    return user


# ==================== 用户路由 ====================


@router.post("/register")
async def register(req: RegisterRequest):
    """用户注册"""
    if len(req.username) < 2:
        raise HTTPException(status_code=400, detail="用户名至少 2 个字符")
    if len(req.password) < 4:
        raise HTTPException(status_code=400, detail="密码至少 4 个字符")
    if len(req.password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        # bcrypt 算法限制 72 字节：不提前校验会由底层抛英文 ValueError，
        # 被下方 except ValueError 误映射为 409（用户名冲突语义）
        raise HTTPException(status_code=400, detail=f"密码过长（最多 {MAX_PASSWORD_BYTES} 字节）")
    try:
        user = await asyncio.to_thread(register_user, req.username, req.password, req.display_name)
        logger.info("新用户注册: %s", req.username)
        return {"message": "注册成功", "user": user}
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/login")
async def login(req: LoginRequest):
    """用户登录，返回 JWT token"""
    if len(req.password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        # 超长密码不可能匹配任何已注册哈希，提前返回 400 而非 401
        # （401 "凭据错误"会误导用户去改正用户名/密码本身）
        raise HTTPException(status_code=400, detail=f"密码过长（最多 {MAX_PASSWORD_BYTES} 字节）")
    try:
        result = await asyncio.to_thread(login_user, req.username, req.password)
        logger.info("用户登录: %s", req.username)
        return result
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))


@router.get("/me")
async def get_me(user: dict = Depends(require_user)):
    """获取当前用户信息"""
    return {"user": user}


@router.get("/memory")
async def get_memory(user: dict = Depends(require_user)):
    """获取当前用户的长期记忆摘要（用户偏好 + 分析历史 + 反馈历史）"""
    memory = await asyncio.to_thread(get_long_term_memory().get_summary, user["id"])
    return {"memory": memory}


# ==================== 任务路由 ====================


@router.get("/tasks")
async def list_tasks(page: int = 1, page_size: int = 20, user: dict = Depends(require_user)):
    """获取当前用户的任务列表（按创建时间倒序）"""
    manager = TaskManager()
    offset = (page - 1) * page_size
    tasks = await asyncio.to_thread(
        manager.list_user_tasks, user["id"], limit=page_size, offset=offset
    )
    return {"tasks": tasks, "page": page, "page_size": page_size}


@router.get("/tasks/{task_id}")
async def get_task(task_id: str, user: dict = Depends(require_user)):
    """获取任务详情"""
    manager = TaskManager()
    task = await asyncio.to_thread(manager.get_task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权访问此任务")
    return {"task": task}


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str, user: dict = Depends(require_user)):
    """删除任务"""
    manager = TaskManager()
    ok = await asyncio.to_thread(manager.delete_task, task_id, user["id"])
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在或无权删除")
    return {"message": "任务已删除"}


@router.get("/tasks/{task_id}/download/{fmt}")
async def download_report(task_id: str, fmt: str, token: str = Query(""), user: dict = Depends(require_user)):
    """下载任务报告文件（md / pdf / zip 打包），支持 Authorization header 或 ?token= 查询参数"""
    manager = TaskManager()
    task = await asyncio.to_thread(manager.get_task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权访问此任务")
    if task["status"] != "completed":
        raise HTTPException(status_code=400, detail="任务未完成，无法下载")

    if fmt == "md":
        path = task.get("report_md_path", "")
    elif fmt == "pdf":
        path = task.get("report_pdf_path", "")
    elif fmt == "zip":
        return await _download_report_zip(task)
    else:
        raise HTTPException(status_code=400, detail="不支持的文件格式，仅支持 md/pdf/zip")

    if not path or not Path(path).exists():
        raise HTTPException(status_code=404, detail="报告文件不存在")

    filepath = Path(path)
    media_type = "application/octet-stream" if fmt == "pdf" else "text/markdown"
    return FileResponse(path=str(filepath), filename=filepath.name, media_type=media_type)


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: str, user: dict = Depends(require_user)):
    """重试落盘失败的任务：把保留在 reports 根目录的源文件重新提交进用户目录

    报告文件落盘失败时源文件原地保留、任务记录保存源路径（status=failed），
    排除磁盘满/权限等临时故障后重试即可恢复，无需重跑数分钟的分析。
    """
    manager = TaskManager()
    task = await asyncio.to_thread(manager.get_task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权访问此任务")
    # 仅"落盘失败"任务可重试：failed 且记录了 md 源路径（chat.py 失败分支写入）
    if task["status"] != "failed" or not task.get("report_md_path"):
        raise HTTPException(status_code=400, detail="该任务不支持重试")

    md_src = task["report_md_path"]
    pdf_src = task.get("report_pdf_path", "")
    if not Path(md_src).exists() or (pdf_src and not Path(pdf_src).exists()):
        raise HTTPException(status_code=400, detail="报告源文件已丢失，无法重试")

    md_stem = Path(md_src).stem
    # 图表落盘失败时仍留在 reports 根目录，按报告文件名派生规则重新收集
    report_root = Path(md_src).parent
    chart_paths = sorted(str(p) for p in report_root.glob(f"{md_stem}_chart_*.png"))

    user_dir = Path(settings.report_output_dir) / user["id"]
    try:
        user_dir.mkdir(parents=True, exist_ok=True)
        # 同步磁盘 I/O 放线程池；并发双击重试也幂等（copy+replace 结果一致）
        md_dest, pdf_dest = await asyncio.to_thread(
            commit_report_files, md_src, pdf_src, chart_paths, user_dir
        )
    except OSError as e:
        logger.error("任务重试落盘失败: task=%s, %s", task_id, e, exc_info=True)
        # 任务保持 failed 并刷新错误信息，用户可再次重试
        await asyncio.to_thread(
            manager.update_task, task_id, error_message=f"报告文件保存失败: {e}"
        )
        raise HTTPException(status_code=500, detail="报告文件保存失败，请稍后再次重试")

    await asyncio.to_thread(
        manager.update_task,
        task_id,
        status="completed",
        progress='{"step": "completed"}',
        report_md_path=str(md_dest),
        report_pdf_path=str(pdf_dest) if pdf_dest else "",
        error_message="",
    )
    logger.info("任务重试成功: task=%s", task_id)
    return {"message": "重试成功，报告已恢复", "task_id": task_id, "status": "completed"}


def _build_report_zip(md_path: str, pdf_path: str, chart_paths: list[str]) -> bytes:
    """把报告 md / pdf / 图表 PNG 打包为 zip 字节流（同步 I/O，调用方 to_thread）"""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for filepath in [md_path, pdf_path, *chart_paths]:
            if filepath and Path(filepath).exists():
                zf.write(filepath, arcname=Path(filepath).name)
    return buf.getvalue()


async def _download_report_zip(task: dict):
    """报告打包下载：md + 图表 PNG（+ PDF），一次拿走完整可本地阅读的报告"""
    md_path = task.get("report_md_path", "")
    if not md_path or not Path(md_path).exists():
        raise HTTPException(status_code=404, detail="报告文件不存在")

    md_stem = Path(md_path).stem
    # 图表文件名由报告文件名派生（{stem}_chart_*.png），与 md 同目录
    report_dir = Path(md_path).parent
    chart_paths = sorted(str(p) for p in report_dir.glob(f"{md_stem}_chart_*.png"))

    pdf_path = task.get("report_pdf_path", "")
    payload = await asyncio.to_thread(_build_report_zip, md_path, pdf_path, chart_paths)
    zip_name = f"{md_stem}.zip"
    # HTTP 头仅支持 latin-1：中文文件名用 RFC 5987 filename* 编码，ASCII 部分作回退
    ascii_stem = "".join(
        ch for ch in md_stem if ch.isascii() and (ch.isalnum() or ch in "-_ .")
    ).strip() or "report"
    logger.info("报告打包下载: task=%s, md+图表%d张+pdf=%s", task["id"],
                len(chart_paths), "有" if pdf_path else "无")
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_stem}.zip"; '
                f"filename*=UTF-8''{quote(zip_name)}"
            )
        },
    )
