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
import threading
import time
from pathlib import Path
from urllib.parse import quote
from fastapi import APIRouter, HTTPException, Header, Depends, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from app.auth import register_user, login_user, get_user_by_token, MAX_PASSWORD_BYTES
from app.config import settings
from app.memory.long_term import get_long_term_memory
from app.report.generator import commit_report_files, collect_report_assets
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


async def require_user(authorization: str = Header("")) -> dict:
    """只从 Authorization header 解析 JWT，返回用户信息。

    曾经的 ?token= 查询参数兜底已按计划拆除（URL 携带凭据会落访问日志/
    浏览器历史/referrer），前端自下载改 blob+header 起即不再使用该通道。
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少认证信息")
    token_value = authorization[7:]
    # SQLite 查询为同步 I/O，放入线程池避免阻塞事件循环
    user = await asyncio.to_thread(get_user_by_token, token_value)
    if not user:
        raise HTTPException(status_code=401, detail="Token 无效或已过期")
    return user


# ==================== 认证接口防爆破限流 ====================
# 进程内状态（单进程部署；重启清零，多 worker 各自计数——如实记录于 README）。
# 登录：按 (IP, 用户名) 连续失败计数，达阈值锁定窗口期，锁定期内不查库
# 直接 429（统一拒绝语义，顺带消除"用户是否存在"的时序探测面）；
# 注册：按 IP 固定窗口限频，防批量刷号。

_rate_lock = threading.RLock()
# (ip, username) -> [连续失败次数, 首次失败时间戳]
_login_failures: dict[tuple[str, str], list] = {}
# ip -> [窗口内注册时间戳列表]
_register_hits: dict[str, list] = {}


def _prune_rate_state(now: float):
    """惰性清理过期限流状态（调用方需持有 _rate_lock）"""
    login_window = settings.login_lock_minutes * 60
    for key in [k for k, v in _login_failures.items() if now - v[1] > login_window]:
        del _login_failures[key]
    reg_window = settings.register_window_minutes * 60
    for ip in [ip for ip, ts in _register_hits.items() if not ts or now - ts[-1] > reg_window]:
        del _register_hits[ip]


def _client_ip(request: Request) -> str:
    """取客户端 IP（无连接信息时退化为 unknown，仅影响限流粒度）"""
    return request.client.host if request.client else "unknown"


def _check_login_allowed(ip: str, username: str):
    """登录前置限流检查：锁定期内直接 429（不触达 bcrypt）"""
    now = time.time()
    with _rate_lock:
        _prune_rate_state(now)
        entry = _login_failures.get((ip, username))
        if entry and entry[0] >= settings.login_max_failures:
            wait = int(settings.login_lock_minutes * 60 - (now - entry[1])) // 60 + 1
            raise HTTPException(
                status_code=429,
                detail=f"登录尝试次数过多，请约 {wait} 分钟后再试",
            )


def _record_login_failure(ip: str, username: str):
    """记录一次登录失败（首次失败起算锁定窗口）"""
    now = time.time()
    with _rate_lock:
        entry = _login_failures.setdefault((ip, username), [0, now])
        entry[0] += 1
        entry[1] = min(entry[1], now) if entry[0] > 1 else now


def _clear_login_failures(ip: str, username: str):
    """登录成功：清零该键的失败计数"""
    with _rate_lock:
        _login_failures.pop((ip, username), None)


def _check_and_record_register(ip: str):
    """注册前置限流检查并占位计数：窗口内超限返回 429"""
    now = time.time()
    window = settings.register_window_minutes * 60
    with _rate_lock:
        _prune_rate_state(now)
        hits = [t for t in _register_hits.get(ip, []) if now - t < window]
        if len(hits) >= settings.register_rate_limit:
            raise HTTPException(status_code=429, detail="注册过于频繁，请稍后再试")
        hits.append(now)
        _register_hits[ip] = hits


# ==================== 用户路由 ====================

MAX_USERNAME_CHARS = 30       # 用户名长度上限（字符）
MAX_DISPLAY_NAME_CHARS = 50   # 显示名长度上限（字符）


@router.post("/register")
async def register(request: Request, req: RegisterRequest):
    """用户注册（同 IP 有频率限制，防批量刷号）"""
    ip = _client_ip(request)
    _check_and_record_register(ip)  # 先限流后校验，错误响应不泄露限流前状态
    # 用户名/显示名先剥离首尾空白：登录侧统一 strip 比对，不剥离会造成
    # "带空白注册 → 永久无法登录"的锁死
    username = req.username.strip()
    display_name = req.display_name.strip()
    if len(username) < 2:
        raise HTTPException(status_code=400, detail="用户名至少 2 个字符")
    if len(username) > MAX_USERNAME_CHARS:
        raise HTTPException(status_code=400, detail=f"用户名过长（最多 {MAX_USERNAME_CHARS} 字符）")
    if len(display_name) > MAX_DISPLAY_NAME_CHARS:
        raise HTTPException(status_code=400, detail=f"显示名过长（最多 {MAX_DISPLAY_NAME_CHARS} 字符）")
    if len(req.password) < 4:
        raise HTTPException(status_code=400, detail="密码至少 4 个字符")
    if len(req.password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        # bcrypt 算法限制 72 字节：不提前校验会由底层抛英文 ValueError，
        # 被下方 except ValueError 误映射为 409（用户名冲突语义）
        raise HTTPException(status_code=400, detail=f"密码过长（最多 {MAX_PASSWORD_BYTES} 字节）")
    try:
        user = await asyncio.to_thread(register_user, username, req.password, display_name)
        logger.info("新用户注册: %s", username)
        return {"message": "注册成功", "user": user}
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/login")
async def login(request: Request, req: LoginRequest):
    """用户登录，返回 JWT token（连续失败触发锁定，防在线口令爆破）"""
    ip = _client_ip(request)
    username = req.username.strip()
    _check_login_allowed(ip, username)
    if len(req.password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        # 超长密码不可能匹配任何已注册哈希，提前返回 400 而非 401
        # （401 "凭据错误"会误导用户去改正用户名/密码本身）
        raise HTTPException(status_code=400, detail=f"密码过长（最多 {MAX_PASSWORD_BYTES} 字节）")
    try:
        result = await asyncio.to_thread(login_user, req.username, req.password)
    except ValueError as e:
        _record_login_failure(ip, username)
        raise HTTPException(status_code=401, detail=str(e))
    _clear_login_failures(ip, username)
    logger.info("用户登录: %s", req.username)
    return result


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
    """获取当前用户的任务列表（按创建时间倒序；分页参数钳制在合法区间）"""
    manager = TaskManager()
    # 钳制分页参数：page_size 负值会让 SQLite 把 LIMIT 视为"无上限"全量
    # 返回，page<=0 产生负 OFFSET；回显钳制后的实际生效值
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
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


def _delete_report_files(task: dict) -> None:
    """best-effort 清理任务的报告文件（md/pdf + 派生的图表/商品图）

    文件生命周期随任务记录：记录删除后 report_md_path/report_pdf_path
    指向的文件与按报告文件名派生规则收集的配套图片一并清理（completed
    在用户子目录、failed 源文件在 reports 根目录，collect_report_assets
    按文件所在目录派生、两处通用）。仅删除报告输出目录内的文件（防路径
    穿越）；单项失败只记告警（磁盘残留无害），不影响删除结果。
    同步磁盘 I/O，调用方必须以 asyncio.to_thread 包裹。
    """
    root = Path(settings.report_output_dir).resolve()
    md_path = task.get("report_md_path", "") or ""
    paths = [md_path, task.get("report_pdf_path", "") or ""]
    if md_path:
        paths += collect_report_assets(md_path)
    for p in paths:
        if not p:
            continue
        try:
            resolved = Path(p).resolve()
            if not resolved.is_relative_to(root) or not resolved.is_file():
                continue
            resolved.unlink()
            logger.info("任务报告文件已清理: %s", resolved)
        except OSError as e:
            logger.warning("任务报告文件清理失败（忽略）: %s, %s", p, e)


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str, user: dict = Depends(require_user)):
    """删除任务（仅终态任务可删：进行中任务须先终止）"""
    manager = TaskManager()
    task = await asyncio.to_thread(manager.get_task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="无权访问此任务")
    # 状态守卫：删除 pending/running 任务不会停止执行中的图——完成时
    # update_task 命中 0 行，报告文件已移入用户目录而无任务记录（孤儿），
    # 且行被删后每用户单活跃唯一索引失效、可双图并发。卡住任务的出口
    # 是终止（/api/chat/terminate），终止转终态后方可删除
    if task["status"] in (TaskManager.STATUS_PENDING, TaskManager.STATUS_RUNNING):
        raise HTTPException(status_code=409, detail="任务进行中，请先终止后再删除")
    ok = await asyncio.to_thread(manager.delete_task, task_id, user["id"])
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在或无权删除")
    # 文件生命周期随任务记录：记录已删，报告文件同步清理（best-effort）
    await asyncio.to_thread(_delete_report_files, task)
    return {"message": "任务已删除"}


@router.get("/tasks/{task_id}/download/{fmt}")
async def download_report(task_id: str, fmt: str, token: str = Query(""), user: dict = Depends(require_user)):
    """下载任务报告文件（md / pdf / zip 打包），凭据仅接受 Authorization header"""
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

    # 报告配套图片（图表 + 商品图）落盘失败时仍留在 reports 根目录，
    # 按报告文件名派生规则重新收集
    chart_paths = collect_report_assets(md_src)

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
    # 报告配套图片（图表 + 商品图）由报告文件名派生，与 md 同目录
    chart_paths = collect_report_assets(md_path)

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
