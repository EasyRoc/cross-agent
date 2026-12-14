"""
长期记忆模块

跨会话持久化用户维度的记忆，供参数提取时个性化注入：
- 用户偏好：常用平台、关注维度（随每次分析自动沉淀）
- 分析历史：曾分析的商品、时间范围、生成的报告
- 反馈历史：用户拒绝概览时提出的改进建议

连接策略与任务库一致：进程内共享单连接（WAL + busy_timeout），
所有操作经线程锁串行化；异步调用方须以 asyncio.to_thread 调用本类方法。
"""

import json
import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

from app.config import settings
from app.logger import get_logger

logger = get_logger(__name__)

# ===== 建表语句 =====

MEMORY_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS analysis_history (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    product TEXT NOT NULL,
    time_range TEXT DEFAULT '',
    platforms TEXT DEFAULT '',   -- JSON 数组
    dimensions TEXT DEFAULT '',  -- JSON 数组
    report_file TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_preferences (
    user_id TEXT PRIMARY KEY,
    platforms TEXT DEFAULT '',   -- JSON 数组：最近使用的平台
    dimensions TEXT DEFAULT '',  -- JSON 数组：最近使用的维度
    analysis_count INTEGER DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS feedback_history (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    product TEXT DEFAULT '',
    feedback TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_memory_history_user
ON analysis_history(user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_memory_feedback_user
ON feedback_history(user_id, created_at DESC);
"""

# ===== 进程内共享连接（按路径缓存，跨线程复用） =====

_conn_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_conn_path: str | None = None


def _get_shared_conn(db_path) -> sqlite3.Connection:
    """获取共享数据库连接（首次创建时建表并启用 WAL）"""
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
        conn.executescript(MEMORY_TABLES_SQL)
        conn.commit()
        _conn = conn
        _conn_path = str(db_path)
        logger.info("长期记忆数据库连接就绪: %s（WAL 已启用）", db_path)
        return _conn


def _load_json(text: str) -> list:
    try:
        value = json.loads(text) if text else []
        return value if isinstance(value, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


class LongTermMemory:
    """长期记忆（同步方法，异步调用方须用 asyncio.to_thread 包裹）"""

    def __init__(self, db_path: str = None):
        self.db_path = Path(db_path or settings.memory_db_path)

    def _conn(self) -> sqlite3.Connection:
        return _get_shared_conn(self.db_path)

    # ---------- 写入 ----------

    def add_analysis(
        self,
        user_id: str,
        product: str,
        time_range: str = "",
        platforms: list = None,
        dimensions: list = None,
        report_file: str = "",
    ):
        """记录一次分析，并把本次使用的平台/维度沉淀为用户偏好"""
        platforms = platforms or []
        dimensions = dimensions or []
        with _conn_lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO analysis_history (id, user_id, product, time_range, platforms, dimensions, report_file)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(uuid4()), user_id, product, time_range,
                 json.dumps(platforms, ensure_ascii=False),
                 json.dumps(dimensions, ensure_ascii=False),
                 report_file),
            )
            conn.execute(
                """
                INSERT INTO user_preferences (user_id, platforms, dimensions, analysis_count, updated_at)
                VALUES (?, ?, ?, 1, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    platforms = excluded.platforms,
                    dimensions = excluded.dimensions,
                    analysis_count = analysis_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (user_id,
                 json.dumps(platforms, ensure_ascii=False),
                 json.dumps(dimensions, ensure_ascii=False)),
            )
            conn.commit()
        logger.debug("长期记忆：分析记录已保存 user=%s product=%s", user_id, product)

    def add_feedback(self, user_id: str, product: str, feedback: str):
        """记录用户拒绝概览时提出的改进建议"""
        with _conn_lock:
            self._conn().execute(
                "INSERT INTO feedback_history (id, user_id, product, feedback) VALUES (?, ?, ?, ?)",
                (str(uuid4()), user_id, product, feedback),
            )
            self._conn().commit()

    # ---------- 读取 ----------

    def get_context(self, user_id: str, max_history: int = 5, max_feedback: int = 3) -> str:
        """生成注入参数提取 prompt 的记忆上下文（无记忆时返回空字符串）"""
        with _conn_lock:
            conn = self._conn()
            pref = conn.execute(
                "SELECT platforms, dimensions, analysis_count FROM user_preferences WHERE user_id=?",
                (user_id,),
            ).fetchone()
            history = conn.execute(
                "SELECT product, time_range FROM analysis_history WHERE user_id=?"
                " ORDER BY created_at DESC LIMIT ?",
                (user_id, max_history),
            ).fetchall()
            feedback = conn.execute(
                "SELECT feedback FROM feedback_history WHERE user_id=?"
                " ORDER BY created_at DESC LIMIT ?",
                (user_id, max_feedback),
            ).fetchall()

        if not pref and not history:
            return ""

        lines = []
        if pref:
            platforms = _load_json(pref["platforms"])
            dimensions = _load_json(pref["dimensions"])
            if platforms:
                lines.append(f"常用平台：{'、'.join(map(str, platforms))}")
            if dimensions:
                lines.append(f"关注维度：{'、'.join(map(str, dimensions))}")
            lines.append(f"历史分析次数：{pref['analysis_count']}")
        if history:
            items = "；".join(
                f"{h['product']}（{h['time_range'] or '时间未指定'}）" for h in history
            )
            lines.append(f"最近分析过：{items}")
        if feedback:
            items = "；".join(f["feedback"][:50] for f in feedback)
            lines.append(f"最近的改进要求：{items}")
        return "\n".join(lines)

    def get_summary(self, user_id: str, max_history: int = 10, max_feedback: int = 10) -> dict:
        """返回用户记忆全量摘要（供 API 展示）"""
        with _conn_lock:
            conn = self._conn()
            pref = conn.execute(
                "SELECT platforms, dimensions, analysis_count, updated_at"
                " FROM user_preferences WHERE user_id=?",
                (user_id,),
            ).fetchone()
            history = conn.execute(
                "SELECT product, time_range, report_file, created_at FROM analysis_history"
                " WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                (user_id, max_history),
            ).fetchall()
            feedback = conn.execute(
                "SELECT product, feedback, created_at FROM feedback_history"
                " WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                (user_id, max_feedback),
            ).fetchall()

        return {
            "preferences": {
                "platforms": _load_json(pref["platforms"]) if pref else [],
                "dimensions": _load_json(pref["dimensions"]) if pref else [],
                "analysis_count": pref["analysis_count"] if pref else 0,
                "updated_at": pref["updated_at"] if pref else None,
            },
            "analysis_history": [dict(r) for r in history],
            "feedback_history": [dict(r) for r in feedback],
        }


# ==================== 全局单例 ====================

_long_term: LongTermMemory | None = None


def get_long_term_memory() -> LongTermMemory:
    """获取长期记忆单例"""
    global _long_term
    if _long_term is None:
        _long_term = LongTermMemory()
    return _long_term
