"""
SKILL 模板持久化存储

与长期记忆共用 memory.db（独立 skills 表），沿用仓库既有的
共享单连接 + threading.RLock + WAL + busy_timeout 模式（参考
app/memory/long_term.py 与 app/task/manager.py）。

同步实现：异步调用方必须以 asyncio.to_thread 包裹。
预置 SKILL 首次建表时 INSERT OR IGNORE 写入，用户可更新/删除。
"""

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.config import settings
from app.logger import get_logger
from app.models.skill import Skill

logger = get_logger(__name__)

SKILL_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS skills (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    definition TEXT NOT NULL,
    use_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

# 预置 SKILL（首次初始化写入；维度取值均在 Dimension 枚举内）
PRESET_SKILLS = [
    Skill(id="preset_hot", name="爆款挖掘", icon="🔥",
          platforms=["淘宝", "抖音"], dimensions=["爆款", "价格带", "购买动机"],
          instructions="重点关注近7天销量增长率超过50%的商品，分析其成为爆款的核心驱动因素"),
    Skill(id="preset_comp", name="竞品监控", icon="📊",
          platforms=["淘宝", "天猫"], dimensions=["爆款", "价格带", "痛点", "使用场景"],
          instructions="对比分析不同品牌的同品类商品，关注价格变化和新卖点"),
    Skill(id="preset_trend", name="设计趋势", icon="🎨",
          platforms=["小红书", "得物"], dimensions=["配色", "材质", "风格", "人群"],
          instructions="分析当下流行的设计元素，预测下一阶段的趋势方向"),
    Skill(id="preset_market", name="市场洞察", icon="📈",
          platforms=["全网"], dimensions=["品类", "生命周期", "价格带"],
          instructions="从宏观角度分析市场体量、增长趋势和竞争格局"),
    Skill(id="preset_user", name="用户画像", icon="👥",
          platforms=["小红书", "抖音"], dimensions=["人群", "购买动机", "痛点", "使用场景"],
          instructions="深入分析目标用户群体特征，挖掘用户真实需求和痛点"),
]

# ===== 进程内共享连接（按路径缓存，跨线程复用） =====

_conn_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_conn_path: str | None = None


def _get_shared_conn(db_path) -> sqlite3.Connection:
    """获取共享数据库连接（首次创建时建表、写入预置 SKILL 并启用 WAL）"""
    global _conn, _conn_path
    with _conn_lock:
        if _conn is not None and _conn_path == str(db_path):
            return _conn
        if _conn is not None:
            _conn.close()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(SKILL_TABLE_SQL)
        # 预置 SKILL：同名已存在（用户改过）则跳过，不覆盖用户数据
        for skill in PRESET_SKILLS:
            conn.execute(
                "INSERT OR IGNORE INTO skills (id, name, definition) VALUES (?, ?, ?)",
                (skill.id, skill.name, skill.model_dump_json()),
            )
        conn.commit()
        _conn = conn
        _conn_path = str(db_path)
        logger.info("SKILL 数据库连接就绪: %s（WAL 已启用）", db_path)
        return _conn


def _row_to_skill(row) -> Skill | None:
    """definition JSON → Skill（畸形数据降级为 None，不阻塞列表）"""
    try:
        skill = Skill.model_validate_json(row["definition"])
        skill.use_count = row["use_count"]
        return skill
    except Exception as e:
        logger.warning("SKILL 定义解析失败（id=%s）: %s", row["id"], e)
        return None


class SkillStore:
    """SKILL 持久化存储（同步方法，异步调用方须用 asyncio.to_thread 包裹）"""

    def __init__(self, db_path: str = None):
        self.db_path = Path(db_path or settings.memory_db_path)

    def _conn(self) -> sqlite3.Connection:
        return _get_shared_conn(self.db_path)

    def list_all(self) -> list[Skill]:
        """列出全部 SKILL（按使用次数降序）"""
        with _conn_lock:
            rows = self._conn().execute(
                "SELECT id, definition, use_count FROM skills ORDER BY use_count DESC, created_at"
            ).fetchall()
        return [s for s in (_row_to_skill(r) for r in rows) if s]

    def get_by_name(self, name: str) -> Skill | None:
        """按名称精确查找（LLM 意图识别返回的 skill 名）"""
        if not name:
            return None
        with _conn_lock:
            row = self._conn().execute(
                "SELECT id, definition, use_count FROM skills WHERE name = ?", (name,)
            ).fetchone()
        return _row_to_skill(row) if row else None

    def get_by_id(self, skill_id: str) -> Skill | None:
        """按 ID 查找"""
        with _conn_lock:
            row = self._conn().execute(
                "SELECT id, definition, use_count FROM skills WHERE id = ?", (skill_id,)
            ).fetchone()
        return _row_to_skill(row) if row else None

    def save(self, skill: Skill) -> Skill:
        """新建或更新 SKILL（按 id upsert；name 唯一约束冲突上抛）

        Returns:
            落库后的 Skill（补齐 id/时间戳）

        Raises:
            sqlite3.IntegrityError: 名称与既有 SKILL 重复
        """
        if not skill.id:
            skill.id = f"custom_{uuid4().hex[:12]}"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _conn_lock:
            self._conn().execute(
                """INSERT INTO skills (id, name, definition, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name, definition=excluded.definition,
                   updated_at=excluded.updated_at""",
                (skill.id, skill.name, skill.model_dump_json(), now),
            )
            self._conn().commit()
        return skill

    def delete(self, skill_id: str) -> bool:
        """删除 SKILL，返回是否存在"""
        with _conn_lock:
            cur = self._conn().execute("DELETE FROM skills WHERE id = ?", (skill_id,))
            self._conn().commit()
        return cur.rowcount > 0

    def increment_use(self, skill_id: str):
        """命中使用后递增计数（供列表按常用度排序）"""
        with _conn_lock:
            self._conn().execute(
                "UPDATE skills SET use_count = use_count + 1 WHERE id = ?", (skill_id,)
            )
            self._conn().commit()


_store: SkillStore | None = None


def get_skill_store() -> SkillStore:
    """获取 SKILL 存储单例"""
    global _store
    if _store is None:
        _store = SkillStore()
    return _store


def get_available_skills_text() -> str:
    """渲染意图识别 prompt 的可用 SKILL 清单（同步 I/O，调用方 to_thread）"""
    skills = get_skill_store().list_all()
    if not skills:
        return "无"
    return "\n".join(f"- {s.name}：{s.description or '自定义分析模板'}" for s in skills)
