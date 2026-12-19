---
name: project-self-optimize
description: 对 cross-agent 项目执行一轮完整的自治优化流程：分析问题 → 需求方案 → 技术方案 → 开发实现 → 端到端测试验证 → 交付提交。定时优化任务每轮调用本 skill，用户也可手动调用（"跑一轮自治优化"）。
---

# cross-agent 项目自治优化（单轮）

对当前项目执行一轮完整的自治优化。每轮聚焦**一个**最有价值的问题，走完六步，全流程无需用户介入。六步缺一不可，顺序执行。

## 第 1 步：分析当前项目存在的问题

按以下来源收集候选问题，并核实代码现状（引用 `file:line`）：

1. `docs/需求优化计划.md` 中未完成的待办功能（报告图表 matplotlib / OSS 上传 / 自定义 SKILL 等，注意其中"衔接注意事项"一节的技术约束）
2. `docs/优化实施方案.md` 各阶段（P0–P3）是否有遗漏项或回归
3. 代码检查：明显 bug、错误处理缺失、安全隐患、性能问题、死代码
4. 近期 git log 引入的改动是否有后遗症（`git log --oneline -20`）
5. 运行 `bash tests/e2e/run_e2e.sh` 确认现有链路是否健康（失败本身就是最高优先级问题）

评估维度：影响面 × 严重度 × 单轮可完成度。选定**一个**问题作为本轮目标；若发现测试失败或阻塞性 bug，无条件优先于功能类问题。

## 第 2 步：编写需求方案

在回复中给出（不写中间文档文件）：问题描述、影响范围、本轮目标、**验收标准**（可测试的条目）、明确不做什么（边界）。范围必须小到一轮内可完成并验证。

## 第 3 步：输出技术方案

在回复中给出：涉及的文件与改动点、关键实现思路、与既有机制的衔接（如 checkpoint、任务状态机、SSE 事件协议）、风险与回退方式。若改动会改变对外行为（API/SSE/前端交互），必须同步更新 README 与 e2e 断言的计划。

## 第 4 步：开发实现

遵循仓库既有模式，不引入新模式：

- 同步 I/O（SQLite/文件/matplotlib 等同步库）在异步上下文中一律 `asyncio.to_thread`
- SQLite 沿用共享单连接 + `threading.RLock` + WAL + busy_timeout 模式（参考 `app/task/manager.py`）
- 配置项加到 `app/config.py`（pydantic-settings，环境变量可覆盖）
- 注释与 commit 信息用中文；LLM 返回值进前端一律 `textContent`/DOM API，禁拼 `innerHTML`
- 任务状态机合法值见 `app/task/manager.py` 的 `VALID_STATUSES`
- 改动 Prompt 时注意已收口在 `app/agent/prompts.py`，勿在别处复制

## 第 5 步：端到端测试验证

依次执行，任何一步失败先修复再继续：

1. `python3 -m py_compile` 所有改动的 Python 文件（用 `.venv/bin/python`）
2. 改动 JS/内联脚本时用 osascript JavaScriptCore 编译检查（node 不在 PATH）：
   `osascript -l JavaScript -e 'new Function($.NSString.stringWithContentsOfFileEncodingError("<文件>", $.NSUTF8StringEncoding, null).js)'`
3. 行为有变更时同步更新 `tests/e2e/e2e_client.py` 断言（行为变更类修复要改断言而不是删断言）
4. 运行 `bash tests/e2e/run_e2e.sh`——**所有断言与重启恢复场景必须全部通过**（runner 自带隔离环境、mock 状态复位与端口预检，无需手动清理）
5. 涉及前端交互的改动，用 browser-use 技能在真实浏览器冒烟主流程（登录 → 分析 → 概览确认 → 报告）

验证失败的处理：修复后重跑；同一问题两轮修复后仍失败，**还原本轮全部改动**（`git checkout -- <files>` / `git clean`，勿用破坏性命令），如实汇报失败原因，不进入第 6 步。

## 第 6 步：交付

- 单个 commit（本轮一个），中文消息：首行概要，正文列要点；`git push origin main`
- 汇报：本轮问题 → 方案摘要 → 验证结果（e2e 通过项数）→ commit 哈希 → 遗留问题
- **禁止空提交**：若第 1 步结论是"本轮无值得解决的问题"，如实汇报分析结论并结束，不提交
- 禁止：修改 `.env`、`data/`、`reports/`；force push / reset --hard 等破坏性操作；推送未通过验证的代码

## 项目速查

- 回归：`bash tests/e2e/run_e2e.sh`（mock LLM 端口 9377、应用端口 8123，可用 E2E_MOCK_PORT/E2E_APP_PORT 覆盖）
- mock LLM 是有状态的（前 6 请求 429、首轮质量审核固定不通过），runner 每次全新启动，勿跨轮复用旧进程
- Python：`.venv/bin/python`；git 身份 repo-local：roceasy &lt;roceasy@qq.com&gt;，直接提交 main
