# 🧠 商品分析 Agent

> **多 Agent 商品分析系统** — 基于 LangGraph Supervisor 模式，从小红书、抖音、淘宝、亚马逊、得物等多平台采集数据，进行 12 维度分析，生成结构化报告（Markdown/PDF）。

---

## 核心能力

| 能力 | 说明 |
|------|------|
| **意图识别** | LLM 自动区分"商品分析请求"与"普通对话" |
| **多源数据采集** | Tavily 网络检索 + LLM 兜底生成；RAG（Milvus 混合检索）检索侧已实现，但建库/灌入未随仓库提供——未自行建库灌入时该数据源静默跳过（见下方 Milvus 配置说明） |
| **12 维分析** | 爆款/配色/价格带/品类/材质/风格/人群/购买动机/痛点/使用场景/购买路径/生命周期 |
| **并行分析** | 12 个维度通过 `asyncio.gather` 并行调用 LLM，秒级完成 |
| **报告生成** | 固定模板的 Markdown 报告，支持 PDF 导出与 ZIP 打包（md + 统计图表 + 商品实物图） |
| **Human-in-the-Loop** | 生成概览 → 用户确认/反馈 → 迭代改进 → 输出终稿 |
| **流式输出** | LLM 推理结果逐 token 推送到前端，实时展示 |
| **记忆管理** | 短期记忆（滑动窗口 20 条）+ 滚动摘要记忆（溢出内容 LLM 压缩后持续注入上下文） |
| **用户认证** | 注册/登录 + JWT 令牌，分析任务与用户绑定 |
| **任务管理** | 任务列表、状态跟踪、报告下载、删除 |
| **LLM 降级** | 阿里百炼额度不足时自动降级到本地 Ollama 模型 |
| **暗色模式** | 前端支持毛玻璃 UI + 主题切换 |

---

## 架构设计

### 系统架构

![架构图](png/架构图.png)

### Agent 工作流

![业务流程图](png/业务流程.png)

---

## 快速开始

### 环境要求

- Python >= 3.11
- Milvus（可选，Docker 部署）
- 阿里百炼 API Key（可选，有 Ollama 时可降级运行）
- Tavily API Key（可选，推荐）
- Ollama（可选，阿里百炼降级方案）

### 安装

```bash
# 1. 克隆项目
git clone <repo-url> && cd cross-agent

# 2. 创建虚拟环境
python -m venv .venv && source .venv/bin/activate

# 3. 安装依赖
pip install -e .

# 4. 配置环境变量
cp .env.example .env
# 编辑 .env，填入必要的 API Key
```

### 启动

**方式一：阿里百炼（主后端）**
```bash
# 确保 .env 中已配置 DASHSCOPE_API_KEY
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

**方式二：仅使用本地 Ollama（无需 API Key）**
```bash
# 提前启动 Ollama 并拉取模型
ollama pull qwen3:8b
ollama pull dengcao/Qwen3-Embedding-4B:Q4_K_M

# 修改 .env 清空 DASHSCOPE_API_KEY 即可触发降级
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

访问 **http://localhost:8000**

---

## 配置说明

### 环境变量（`.env`）

```bash
# === 阿里百炼（主后端，与 Ollama 二选一或共存）===
DASHSCOPE_API_KEY=sk-xxxxxxxxxxxx
DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1

# === Tavily 网络搜索（推荐）===
TAVILY_API_KEY=tvly-xxxxxxxxxxxx

# === Milvus 向量数据库（可选）===
MILVUS_HOST=localhost
MILVUS_PORT=19530
# 注意：RAG 检索侧已实现（查询重写 → Embedding → 向量检索），
# 但随仓库不提供建库与数据灌入管线——集合需自行通过
# app/rag/milvus_client.py 的 create_collection()/insert() 建库灌入；
# 未建库时检索返回空并自动降级到其他数据源，不影响主流程

# === Ollama 本地模型（降级方案）===
# 当阿里百炼额度不足或未配置时自动降级
# OLLAMA_BASE_URL=http://localhost:11434/v1      # 默认值
# OLLAMA_MODEL=qwen3:8b                          # 对话模型
# OLLAMA_EMBEDDING_MODEL=dengcao/Qwen3-Embedding-4B:Q4_K_M   # 向量模型

# === 用户认证 / JWT ===
JWT_SECRET_KEY=your-secret-key-here              # 未配置则每次启动随机密钥（重启后需重新登录）；生产环境务必配置固定值
JWT_EXPIRE_HOURS=24

# === 服务配置 ===
APP_HOST=0.0.0.0
APP_PORT=8000
```

### LLM 模型配置（`app/config.py`）

| 用途 | 阿里百炼（默认） | Ollama（降级） |
|------|------------------|----------------|
| 意图识别 | `qwen-plus` | `qwen3:8b` |
| 数据分析 | `qwen-max` | `qwen3:8b` |
| 报告生成 | `qwen-max` | `qwen3:8b` |
| 文本向量化 | `text-embedding-v3` | `dengcao/Qwen3-Embedding-4B:Q4_K_M` |
| 摘要记忆 | `qwen-plus` | `qwen3:8b` |

### LLM 降级机制

当阿里百炼返回额度不足（HTTP 402/429）错误时，客户端自动切换为 Ollama 本地模型：

```
阿里百炼 ──正常──→ 使用云端付费模型
     │ 额度不足
     └──────→ Ollama 本地模型（自动降级，后续请求不再重试百炼）
```

切换后日志会输出警告 `阿里百炼额度不足，降级到本地 Ollama 模型`，所有后续请求（对话、流式、向量化）均走 Ollama。

---

## 使用指南

### 用户认证

首次使用需注册账号，登录后分析任务会自动绑定到当前用户，可在右侧"我的任务"面板查看历史任务和下载报告。

未登录用户只能进行普通对话，无法发起商品分析。

### 分析商品

在输入框输入分析请求，例如：

```
男性衬衫爆款分析
运动鞋2025年流行趋势与配色
夏季女装价格带与风格
母婴用品购买动机分析
```

### 分析流程

1. **输入请求** → 输入商品分析需求
2. **意图识别** → 系统自动判断是否为分析请求
3. **数据采集** → 从 RAG、Tavily、LLM 多渠道采集
4. **并行分析** → 12 维度同时分析（侧边栏实时显示进度）
5. **概览确认** → 侧边栏展示分析概览（Flexbox 布局，按钮始终可见）
6. **确认/反馈** → 确认则生成报告，拒绝可输入改进建议（最多 3 轮迭代）
7. **下载报告** → Markdown / PDF 格式下载

### API 接口（SSE + REST）

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/chat` | POST | 发送消息 / 发起分析，SSE 流式返回。输入校验：单条内容 ≤8000 字符（`CHAT_CONTENT_MAX_CHARS` 可覆盖）、会话标识 ≤64 字符，超长返回 400。匿名请求按 IP 固定窗口限流（`CHAT_ANON_RATE_LIMIT` 次 / `CHAT_ANON_WINDOW_MINUTES` 分钟，默认 30/60，超限返回 429；认证用户不受限） |
| `/api/chat/decide` | POST | 概览决策（confirm/reject/terminate），SSE 流式返回。入参钳制：会话标识 ≤64 字符、反馈 ≤8000 字符，超长返回 400。并发决策经会话级锁互斥：同一中断仅一次 resume 生效，后到者返回"不在等待决策"错误 |
| `/api/chat/terminate` | POST | 硬终止当前分析：清理会话 checkpoint，仅 pending/running 任务标记 terminated（会话标识 ≤64 字符，超长返回 400） |
| `/api/chat/session/{session_id}` | GET | 查询会话状态（刷新/重启后恢复界面，需鉴权）：waiting_decision 重建决策卡片 / completed 由任务记录锚定 / interrupted 提示分析已中断可发起新请求（断连或重启遗留的任务会被自动终态化，不占活跃名额） |
| `/api/register` · `/api/login` | POST | 用户注册 / 登录（返回 JWT）。注册输入校验：用户名 2–30 字符、显示名 ≤50 字符（均自动剥离首尾空白，与登录侧 strip 比对一致）。防爆破限流：登录同一 (IP, 用户名) 连续失败 5 次锁定 15 分钟（进程内状态，重启清零；多 worker 各自计数），注册同 IP 限 50 次/小时。`JWT_SECRET_KEY` 未配置时按次启动生成随机密钥（安全默认，重启后登录态失效） |
| `/api/me` | GET | 当前用户信息（需鉴权） |
| `/api/memory` | GET | 长期记忆摘要：偏好/分析历史/反馈历史（需鉴权） |
| `/api/skills` | GET · POST | SKILL 模板列表（预置 5 个）/ 创建（重名 409，需鉴权）；侧栏卡片支持点击填充、创建、编辑、删除 |
| `/api/skills/{id}` | PUT · DELETE | 更新 / 删除 SKILL（需鉴权）；分析时经 LLM 意图识别按名称命中，预设平台/维度/时间覆盖参数，附加指令注入分析 Prompt。预置 SKILL 删除后进程重启会自动恢复 |
| `/api/tasks` · `/api/tasks/{id}` | GET | 任务列表 / 详情（需鉴权） |
| `/api/tasks/{id}` | DELETE | 删除任务（需鉴权；仅终态任务可删——pending/running 返回 409，进行中任务先经 `/api/chat/terminate` 终止，防孤儿报告文件与并发图）；删除成功后同步清理该任务的报告 md/pdf 与配套图表、商品图（best-effort，仅限报告输出目录内） |
| `/api/tasks/{id}/download/md` · `/pdf` · `/zip` | GET | 报告下载 / 打包下载 md+图表+商品图+PDF（凭据仅接受 `Authorization: Bearer` header；曾支持的 `?token=` 查询参数已拆除，URL 不再携带/接受凭据） |
| `/api/tasks/{id}/retry` | POST | 重试落盘失败的任务：源文件重新提交进用户目录并转已完成（需鉴权；仅"failed 且已记录源路径"的任务可重试） |

全局安全响应头（纯 ASGI 中间件，覆盖页面 / API / 静态文件 / SSE / 下载全部响应，已显式设置的同名头不覆盖）：`X-Frame-Options: DENY` + CSP `frame-ancestors 'none'`（防点击劫持双保险）、`X-Content-Type-Options: nosniff`（防 MIME 嗅探）、`Referrer-Policy: strict-origin-when-cross-origin`（跨源仅送 origin）、CSP `base-uri 'self'; form-action 'self'`（阻断 base 注入与表单外发；不约束脚本/样式/图片加载，前端行为零变化）。HTML 页面（`/` 与 `/login`）另带 `Cache-Control: no-cache`：浏览器每次重验证（ETag 304），升级后不会用旧 HTML 搭配新静态资源。

请求体示例：

```json
// POST /api/chat
{"content": "男式衬衫爆款分析", "session_id": "uuid"}

// POST /api/chat/decide
{"session_id": "uuid", "action": "confirm|reject|terminate", "feedback": "..."}
```

SSE 事件（`event: <名称>` + `data: <json>`）：

```text
token         {"content": "..."}                  // 流式 token
done          {"intent": "product_analysis"}      // 流式结束
status        {"content": "正在采集..."}           // 状态提示
stage         {"step": "params|collect|analyze|review|overview|report"}   // 阶段推进（驱动进度条）
dimension     {"dimension": "配色", "status": "done|failed", "index": 3, "total": 12}  // 维度级进度
params        {"params": {"product": "...", "platforms": [...], "dimensions": [...], "time_range": "..."}, "skill": ""}  // 真实分析参数（LLM 提取 + SKILL 预设覆盖后）
overview      {"data": {...}}                     // 分析概览
report_ready  {"markdown_url": "...", "pdf_url": "..."}
terminated    {"content": "..."}                  // 图侧自动终止（如 reject 达最大迭代），任务已标记 terminated
task_status   {"task_id": "...", "status": "..."}
error         {"content": "..."}                  // 错误
```

---

## 项目结构

```
cross-agent/
├── app/
│   ├── main.py               # FastAPI 入口 + 静态文件服务
│   ├── config.py             # 全局配置（环境变量加载）
│   ├── logger.py             # 统一日志配置
│   │
│   ├── auth/                 # 用户认证
│   │   └── __init__.py       # JWT 签发/验证 · bcrypt 密码哈希 · 注册/登录
│   │
│   ├── models/               # 数据模型
│   │   ├── enums.py          # 平台/维度/时间/状态 枚举
│   │   └── state.py          # AgentState TypedDict
│   │
│   ├── llm/                  # LLM 客户端（自动降级）
│   │   └── client.py         # LLMClient：统一 chat/stream/embed，百炼→Ollama 降级
│   │
│   ├── memory/               # 记忆系统
│   │   ├── short_term.py     # 短期记忆（滑动窗口 20 轮）
│   │   ├── rolling_summary.py # 滚动摘要记忆（溢出对话 LLM 压缩续用）
│   │   ├── long_term.py      # 长期记忆（跨会话偏好/分析历史/反馈历史）
│   │   └── skill_store.py    # SKILL 模板存储（预置 5 个）
│   │
│   ├── mcp/                  # 数据采集层
│   │   ├── base.py           # MCP 基类 + ProductResult 数据模型
│   │   ├── tavily.py         # Tavily 网络检索 + LLM 兜底
│   │   └── factory.py        # 工厂模式，并行采集
│   │
│   ├── rag/                  # RAG 检索
│   │   ├── milvus_client.py  # Milvus 连接/建集合/检索
│   │   ├── embedding.py      # 文本向量化
│   │   └── hybrid_search.py  # Query Rewrite → 向量检索
│   │
│   ├── agent/                # Agent 核心
│   │   ├── prompts.py        # 所有 LLM Prompt 模板
│   │   ├── graph.py          # LangGraph 图编排
│   │   └── nodes/            # 7 个 Agent 节点
│   │       ├── intent_recognition.py
│   │       ├── data_collector.py
│   │       ├── analyzer.py        # 12 维并行分析
│   │       ├── quality_review.py
│   │       ├── overview_generator.py
│   │       ├── report_generator.py
│   │       └── human_feedback.py
│   │
│   ├── api/                  # API 端点
│   │   ├── chat.py           # 对话 + 分析 SSE 端点（chat / decide / terminate）
│   │   └── user_api.py       # 用户 REST API（注册/登录/任务 CRUD）
│   │
│   ├── task/                 # 任务管理
│   │   └── manager.py        # SQLite 任务 CRUD
│   │
│   └── report/               # 报告生成
│       ├── generator.py      # Markdown/PDF 生成 + 配套图片收集
│       ├── charts.py         # 统计图表（matplotlib）
│       └── image_fetcher.py  # 商品实物图片下载（tags 图片 URL → 落盘嵌入）
│
├── static/                   # 前端静态文件
│   ├── index.html            # 主页面
│   ├── login.html            # 登录/注册页
│   ├── style.css             # 样式（毛玻璃 + 暗色模式 + 响应式）
│   ├── app.js                # SSE 流式客户端 + 聊天/决策 UI
│   └── tasks.js              # 任务列表组件 + 认证 UI
│
├── docs/
│   ├── 技术方案文档.md        # 完整技术设计
│   └── 需求优化计划.md        # 后续优化路线图
│
├── data/                     # SQLite 数据库（自动生成）
│   ├── auth.db               # 用户认证库
│   └── tasks.db              # 任务管理库
│
├── reports/                  # 报告输出目录（自动生成，含数据可视化图表 PNG）
├── .env.example              # 环境变量模板
├── pyproject.toml            # 依赖管理
└── README.md
```

---

## 依赖清单

| 包 | 版本 | 用途 |
|----|------|------|
| fastapi | >=0.111.0 | Web 框架 |
| uvicorn | >=0.29.0 | ASGI 服务器 |
| websockets | >=12.0 | ASGI WebSocket 库（uvicorn[standard] 附带，应用层走 SSE 未直接使用） |
| openai | >=1.30.0 | LLM 客户端（百炼 + Ollama OpenAI 兼容 API） |
| httpx | — | Ollama 原生 API 调用（transitive） |
| langgraph | >=0.2.0 | Agent 图编排 |
| langchain | >=0.3.0 | LangChain 生态 |
| langchain-community | >=0.3.0 | LangChain 生态集成 |
| rank-bm25 | >=0.2.2 | BM25 稀疏检索（RAG 混合检索） |
| pymilvus | >=2.4.0 | Milvus 向量数据库 |
| tavily | >=0.3.0 | 网络搜索 |
| sentence-transformers | >=3.0.0 | 文本向量化（可选） |
| weasyprint | >=62.0 | HTML → PDF 转换 |
| markdown | >=3.6 | Markdown → HTML（PDF 渲染前置） |
| jinja2 | >=3.1.0 | HTML 模板渲染（PDF 报告） |
| python-dotenv | >=1.0.0 | .env 文件加载 |
| pydantic-settings | >=2.2.0 | 环境变量加载 |
| aiofiles | >=23.0.0 | 异步文件操作 |
| bcrypt | >=4.1.0 | 密码哈希 |
| pyjwt | >=2.8.0 | JWT 令牌 |
| pytest | >=8.0 | 单元测试（dev，`tests/unit/`） |

---

## 开发计划

| 阶段 | 任务 | 状态 |
|------|------|------|
| **P0** | 项目骨架 + 配置管理 | ✅ |
| **P0** | 数据模型定义 | ✅ |
| **P0** | LLM 客户端（流式 + 降级） | ✅ |
| **P0** | LangGraph 图 + Supervisor 编排 | ✅ |
| **P0** | 数据采集（RAG + MCP + LLM） | ✅ |
| **P0** | 12 维度并行分析 | ✅ |
| **P0** | 质量审核 | ✅ |
| **P0** | 概览生成 + HIL 流程 | ✅ |
| **P0** | 最终报告生成 | ✅ |
| **P0** | SSE 流式实时通信（token/阶段/维度进度/概览事件） | ✅ |
| **P0** | 前端 UI（毛玻璃 + 暗色模式） | ✅ |
| **P1** | 记忆系统（短期记忆已接入） | ✅ |
| **P1** | Markdown/PDF 报告导出 | ✅ |
| **P1** | 用户认证 + 任务管理 | ✅ |
| **P1** | LLM 降级（百炼 → Ollama） | ✅ |
| **P2** | 摘要记忆接入 | ✅ |
| **P2** | Milvus 初始化 + 数据导入 | ⬜ |
| **P2** | 各电商平台 MCP 对接 | ⬜ |
| **P2** | 报告嵌入图片（图表 + 商品图） | ✅ |
| **P2** | OSS 文件上传 | ⬜ |
| **P3** | 跨会话长期记忆（偏好/分析历史/反馈历史，注入意图识别 + `/api/memory` 摘要） | ✅ |
| **P3** | 测试覆盖（e2e 黑盒 189 项断言 + 3 段重启恢复 + 单元测试 60 项防御矩阵） | ✅ |

单元测试（离线，无需启动服务）：`.venv/bin/python -m pytest tests/unit -q`——覆盖文件名消毒（路径穿越）、概览/审核 LLM schema 防御、HIL 决策路由边界、商品图片 SSRF 校验、长期记忆脏数据自愈五条纯函数防御线。

---

## 相关文档

- [技术方案文档](docs/技术方案文档.md) — 完整的技术架构设计
- [需求优化计划](docs/需求优化计划.md) — 后续功能优化路线图
- [优化实施方案](docs/优化实施方案.md) — 缺陷修复与体验优化的分阶段 Spec + Plan

---

## License

MIT
