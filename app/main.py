"""
商品分析 Agent — FastAPI 应用入口

启动命令：
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

API 端点：
    GET  /              — 前端页面
    GET  /health       — 健康检查
    GET  /download/... — 报告下载
    POST /api/chat     — 发送消息（SSE 流式响应）
    POST /api/chat/decide — 用户决策（SSE 流式响应）
"""

from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from starlette.datastructures import MutableHeaders

from app.api.chat import router as chat_router
from app.api.user_api import router as user_router
from app.api.skill_api import router as skill_router
from app.config import settings
from app.logger import setup_logging, get_logger

# ===== 初始化日志系统 =====
setup_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动横幅与关闭日志（替代已弃用的 on_event 钩子）"""
    # ---- 启动 ----
    logger.info("=" * 50)
    logger.info("商品分析 Agent 启动")
    logger.info("配置文件: .env")
    logger.info("LLM 模型: intent=%s, analysis=%s, report=%s",
                settings.intent_model, settings.analysis_model, settings.report_model)
    logger.info("Milvus: %s:%s", settings.milvus_host, settings.milvus_port)
    logger.info("Tavily: %s", "已配置" if settings.tavily_api_key else "未配置（使用 LLM 兜底）")
    logger.info("JWT 密钥: %s", "已配置" if settings.jwt_secret_key else "未配置（本次启动使用临时随机密钥，重启后登录态失效）")
    logger.info("服务地址: http://%s:%s", settings.app_host, settings.app_port)
    logger.info("=" * 50)
    yield
    # ---- 关闭 ----
    logger.info("商品分析 Agent 关闭")


# ===== 创建 FastAPI 应用 =====
app = FastAPI(
    title="商品分析 Agent",
    description="多 Agent 商品分析系统 · LangGraph Supervisor · 多渠道数据采集 · 多维度分析",
    version="0.1.0",
    lifespan=lifespan,
)

# ===== 安全响应头中间件（纯 ASGI 实现） =====
# 不用 BaseHTTPMiddleware：它会把响应体包成新的可迭代对象、逐块经过
# 代理层处理，对 SSE 流式端点有缓冲/断流风险；纯 ASGI 包装只拦
# http.response.start 消息补头，其余消息原样透传，对流式与文件下载零影响。
# 全应用此前无任何安全响应头：登录页含密码表单可被恶意站 iframe 嵌套
# 点击劫持；报告/图片下载无 nosniff 时受 MIME 嗅探；Referrer 未显式收紧。
_SECURITY_HEADERS = (
    # 禁止被 iframe 嵌套（防点击劫持）
    ("X-Frame-Options", "DENY"),
    # 禁 MIME 嗅探：报告/图片按声明类型处理，同源受控内容不被嗅探成可执行类型
    ("X-Content-Type-Options", "nosniff"),
    # 跨源仅送 origin（配合"凭据不进 URL"的既有加固，防御纵深）
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    # CSP 只取不约束资源加载的三条非破坏性指令：frame-ancestors 是
    # X-Frame-Options 的现代替代（双保险为标准做法）；base-uri 阻断
    # <base> 注入重定向相对 URL；form-action 阻断表单外发（登录/注册
    # 均同源提交不受影响）。default-src/script-src 需内联脚本 nonce 化
    # 改造，未设——前端不受任何加载限制，行为零变化
    ("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"),
)


class SecurityHeadersMiddleware:
    """为所有 HTTP 响应补齐标准安全响应头

    setdefault 语义：后端已显式设置的同名头不被覆盖（幂等）。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_security_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=message.setdefault("headers", []))
                for name, value in _SECURITY_HEADERS:
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


app.add_middleware(SecurityHeadersMiddleware)
logger.info("安全响应头中间件已注册（X-Frame-Options / X-Content-Type-Options / Referrer-Policy）")

# ===== 挂载路由 =====
app.include_router(chat_router)
app.include_router(user_router)
app.include_router(skill_router)
logger.info("API 路由挂载完成")

# ===== 挂载静态文件（前端） =====
static_dir = Path(__file__).parent.parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    logger.info("静态文件目录: %s", static_dir)
else:
    logger.warning("静态文件目录不存在: %s", static_dir)


@app.get("/login")
async def login_page():
    """登录页面

    HTML 页面带 no-cache：浏览器每次重验证（ETag 304 省流量），
    升级后不会用旧 HTML 搭配新 JS/CSS 造成前后端不匹配。
    """
    login_path = static_dir / "login.html"
    if login_path.exists():
        return FileResponse(str(login_path), headers={"Cache-Control": "no-cache"})
    return {"message": "登录页面不存在"}


@app.get("/")
async def root():
    """根路径：返回前端页面（no-cache 语义同 /login）"""
    index_path = static_dir / "index.html"
    if index_path.exists():
        logger.debug("返回前端页面")
        return FileResponse(str(index_path), headers={"Cache-Control": "no-cache"})
    logger.warning("前端页面不存在")
    return {"message": "商品分析 Agent API 已启动", "docs": "/docs"}
