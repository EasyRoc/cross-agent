"""
任务管理器

管理用户的分析任务生命周期。使用 SQLite 持久化存储。

任务状态机：
  pending → running → completed
                    → failed
                    → terminated

约束：
  - 每个用户同一时间只能有一个 pending 或 running 状态的任务
    （由部分唯一索引在数据库层强制，杜绝并发创建的竞态）
  - 任务报告文件按 user_id 子目录隔离

连接策略：
  进程内共享单个连接（WAL + busy_timeout），DDL 仅首次执行，
  所有操作经线程锁串行化；异步调用方须以 asyncio.to_thread 调用本类方法。
"""

import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

from app.config import settings
from app.logger import get_logger

logger = get_logger(__name__)

TASKS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    product_name TEXT NOT NULL,
    session_id TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    progress TEXT DEFAULT '',
    report_md_path TEXT DEFAULT '',
    report_pdf_path TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

TASKS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_tasks_user_status
ON tasks(user_id, status);
"""

TASKS_LIST_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_tasks_user_time
ON tasks(user_id, created_at DESC);
"""

# 单活跃任务约束：同一用户最多一条 pending/running 记录（数据库层强制）
TASKS_ACTIVE_UNIQUE_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_user_active
ON tasks(user_id) WHERE status IN ('pending', 'running');
"""

# update_task 允许更新的字段白名单（防止列名拼接注入）
UPDATABLE_FIELDS = {
    "status", "progress", "report_md_path", "report_pdf_path",
    "error_message", "product_name",
}

# 任务状态机合法取值：pending → running → completed/failed/terminated
VALID_STATUSES = {"pending", "running", "completed", "failed", "terminated"}

# ===== 进程内共享连接（按路径缓存，跨线程复用） =====
_conn_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_conn_path: str | None = None


def _get_shared_conn(db_path: Path) -> sqlite3.Connection:
    """获取共享数据库连接（首次创建时建表建索引并启用 WAL）"""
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
        conn.execute(TASKS_TABLE_SQL)
        conn.execute(TASKS_INDEX_SQL)
        conn.execute(TASKS_LIST_INDEX_SQL)
        _migrate_schema(conn)
        try:
            conn.execute(TASKS_ACTIVE_UNIQUE_SQL)
        except sqlite3.OperationalError:
            # 旧数据中已存在并发双活跃任务时索引创建失败，记录但不阻塞启动
            logger.warning("单活跃任务唯一索引创建失败（可能存在历史脏数据）")
        conn.commit()
        _conn = conn
        _conn_path = str(db_path)
        logger.info("任务数据库连接就绪: %s（WAL 已启用）", db_path)
        return _conn


def _migrate_schema(conn: sqlite3.Connection):
    """旧库轻量迁移：补齐后加的列（幂等，建表 SQL 已含新列时无操作）

    SQLite 的 ALTER TABLE 仅支持 ADD COLUMN，够用于追加场景；
    在 _conn_lock 内调用，无并发风险。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "session_id" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN session_id TEXT DEFAULT ''")
        logger.info("任务表迁移：新增 session_id 列")


class TaskManager:
    """任务管理器（同步方法，异步调用方须用 asyncio.to_thread 包裹）"""

    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_TERMINATED = "terminated"

    def __init__(self, db_path: str = None):
        self.db_path = Path(db_path or settings.task_db_path)

    def _conn(self) -> sqlite3.Connection:
        return _get_shared_conn(self.db_path)

    def has_running_task(self, user_id: str) -> bool:
        """检查用户是否有正在运行或等待中的任务"""
        with _conn_lock:
            row = self._conn().execute(
                "SELECT id FROM tasks WHERE user_id=? AND status IN ('pending', 'running')",
                (user_id,),
            ).fetchone()
            return row is not None

    def get_active_task(self, user_id: str) -> dict | None:
        """获取用户当前唯一的活跃任务（pending/running，唯一索引保证至多一条）"""
        with _conn_lock:
            row = self._conn().execute(
                "SELECT * FROM tasks WHERE user_id=? AND status IN ('pending', 'running')",
                (user_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_task_by_session(self, user_id: str, session_id: str) -> dict | None:
        """按会话 ID 查用户任务（取最近一条，供会话恢复端点在 checkpoint
        已清理后锚定终态）"""
        if not session_id:
            return None
        with _conn_lock:
            row = self._conn().execute(
                "SELECT * FROM tasks WHERE user_id=? AND session_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (user_id, session_id),
            ).fetchone()
            return dict(row) if row else None

    def create_task(self, user_id: str, product_name: str, session_id: str = "") -> str:
        """创建新任务

        Args:
            user_id: 用户 ID
            product_name: 商品名称
            session_id: 关联的会话 ID（用于终态后定位并清理 checkpoint）

        Returns:
            任务 ID

        Raises:
            RuntimeError: 用户已有活跃任务（由唯一索引在数据库层判定，
                并发创建也不会产生双活跃任务）
        """
        task_id = str(uuid4())
        with _conn_lock:
            try:
                self._conn().execute(
                    "INSERT INTO tasks (id, user_id, product_name, session_id) VALUES (?, ?, ?, ?)",
                    (task_id, user_id, product_name, session_id),
                )
                self._conn().commit()
            except sqlite3.IntegrityError:
                raise RuntimeError("用户已有进行中的任务，请等待完成")
        logger.info("任务已创建: id=%s, user=%s, product=%s", task_id, user_id, product_name)
        return task_id

    def update_task(self, task_id: str, **kwargs):
        """更新任务字段

        Args:
            task_id: 任务 ID
            **kwargs: 要更新的字段和值（仅限白名单字段）

        Raises:
            ValueError: 包含白名单之外的字段
        """
        if not kwargs:
            return
        bad = set(kwargs) - UPDATABLE_FIELDS
        if bad:
            raise ValueError(f"非法的任务更新字段: {bad}")
        if "status" in kwargs and kwargs["status"] not in VALID_STATUSES:
            raise ValueError(f"非法的任务状态: {kwargs['status']}")
        fields = ", ".join(f"{k}=?" for k in kwargs)
        values = list(kwargs.values()) + [task_id]
        with _conn_lock:
            self._conn().execute(
                f"UPDATE tasks SET {fields}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                values,
            )
            self._conn().commit()

    def get_task(self, task_id: str) -> dict | None:
        """获取任务详情"""
        with _conn_lock:
            row = self._conn().execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            return dict(row) if row else None

    def delete_task(self, task_id: str, user_id: str) -> bool:
        """删除任务（校验所有权）

        Args:
            task_id: 任务 ID
            user_id: 用户 ID

        Returns:
            是否成功删除
        """
        with _conn_lock:
            row = self._conn().execute(
                "SELECT id FROM tasks WHERE id=? AND user_id=?", (task_id, user_id)
            ).fetchone()
            if not row:
                return False
            self._conn().execute("DELETE FROM tasks WHERE id=?", (task_id,))
            self._conn().commit()
            logger.info("任务已删除: id=%s, user=%s", task_id, user_id)
            return True

    def list_user_tasks(
        self, user_id: str, limit: int = 20, offset: int = 0
    ) -> list[dict]:
        """获取用户的任务列表（按创建时间倒序）"""
        with _conn_lock:
            rows = self._conn().execute(
                "SELECT * FROM tasks WHERE user_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (user_id, limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
