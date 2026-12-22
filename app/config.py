"""
全局配置模块

使用 pydantic-settings 从环境变量和 .env 文件加载配置。
所有配置项集中管理，各模块通过 `from app.config import settings` 引用。

环境变量配置项（.env 文件）：
- DASHSCOPE_API_KEY / DASHSCOPE_BASE_URL: 阿里百炼 API
- TAVILY_API_KEY: Tavily 网络搜索 API
- MILVUS_HOST / MILVUS_PORT: Milvus 向量数据库
- APP_HOST / APP_PORT: Web 服务地址
"""

from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    """应用配置类，所有配置项的集中定义

    配置加载优先级：环境变量 > .env 文件 > 默认值
    """
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    # ==================== 阿里百炼 LLM ====================
    # API Key，从 https://bailian.console.aliyun.com/ 获取
    dashscope_api_key: str = ""
    # 阿里百炼兼容 OpenAI SDK 的端点
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # ==================== Tavily 网络搜索 ====================
    # 可选配置，不配置时自动跳过 Tavily 检索，使用 LLM 兜底
    tavily_api_key: Optional[str] = None

    # ==================== Milvus 向量数据库 ====================
    # 本地 Docker 部署的 Milvus 单机版地址
    milvus_host: str = "localhost"
    milvus_port: int = 19530

    # ==================== Web 服务 ====================
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # ==================== LLM 模型选择 ====================
    # 不同任务使用不同模型，平衡速度与效果
    intent_model: str = "qwen-plus"          # 意图识别：快速低成本
    analysis_model: str = "qwen-max"         # 数据分析：强推理能力
    report_model: str = "qwen-max"           # 报告生成：长文本能力强
    embedding_model: str = "text-embedding-v3"  # 文本向量化
    summary_model: str = "qwen-plus"         # 摘要生成

    # ==================== 记忆系统 ====================
    short_term_window: int = 20   # 短期记忆保留的最大消息条数

    # ==================== Human-in-the-Loop ====================
    max_iterations: int = 3  # 用户拒绝后最大重新分析次数

    # ==================== 质量审核 ====================
    max_quality_retries: int = 2  # 质量审核未通过时的最大自动重新采集次数

    # ==================== 输入防护 ====================
    chat_content_max_chars: int = 8000  # 单条聊天/分析输入的最大字符数（防超大 payload 进入 prompt/历史/checkpoint）
    # 匿名 /api/chat 按 IP 固定窗口限流（成本防护：意图识别与普通对话直连
    # LLM 消耗付费配额；认证用户不受限）。进程内状态，重启清零；多 worker 各自计数
    chat_anon_rate_limit: int = 30  # 窗口内匿名请求数上限，0 关闭限流
    chat_anon_window_minutes: int = 60  # 匿名限流窗口（分钟）

    # ==================== Ollama 本地模型（降级方案） ====================
    # 当阿里百炼额度不足时自动降级到本地 Ollama 模型
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "qwen3:8b"
    ollama_embedding_model: str = "dengcao/Qwen3-Embedding-4B:Q4_K_M"
    # 额度枯竭降级后，经过该冷却时长自动试回阿里百炼
    fallback_cooldown_minutes: int = 60

    # ==================== Milvus 集合配置 ====================
    milvus_collection: str = "product_catalog"  # 商品目录集合名
    milvus_dense_dim: int = 1024  # 密集向量维度

    # ==================== RAG 检索参数 ====================
    rag_top_k: int = 20  # 检索返回 TOP K 条结果（显式传参时可覆盖）

    # ==================== 报告输出 ====================
    report_output_dir: str = "reports"  # 报告文件输出目录

    # ==================== 用户认证 ====================
    # JWT 签名密钥：未配置时按次启动生成随机密钥（安全默认——公开的默认值
    # 无法再被用来离线伪造 token），代价是重启后所有登录态失效；生产环境
    # 请在 .env 配置固定密钥
    jwt_secret_key: str = ""
    jwt_expire_hours: int = 24  # Token 过期时间（小时）
    # 认证接口防爆破限流（进程内状态，重启清零；多 worker 部署各自计数）
    login_max_failures: int = 5  # 同一 (IP, 用户名) 连续失败锁定阈值
    login_lock_minutes: int = 15  # 登录锁定窗口（分钟），窗口过后自动解锁
    register_rate_limit: int = 50  # 同一 IP 注册次数上限
    register_window_minutes: int = 60  # 注册限流窗口（分钟）

    # ==================== 数据库 ====================
    auth_db_path: str = "data/auth.db"  # 用户认证数据库路径
    task_db_path: str = "data/tasks.db"  # 任务管理数据库路径
    checkpoint_db_path: str = "data/checkpoints.db"  # LangGraph 会话 checkpoint 路径
    memory_db_path: str = "data/memory.db"  # 长期记忆数据库路径


# 全局单例，各模块直接导入使用
settings = Settings()
