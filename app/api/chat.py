"""
SSE + REST API — 基于 LangGraph 的对话端点

端点：
  POST /api/chat            — 发送消息，返回 SSE 流（token/status/overview）
  POST /api/chat/decide     — 用户决策（confirm/reject），返回 SSE 流
  POST /api/chat/terminate  — 终止当前分析
  GET  /api/chat/session/{session_id} — 查询会话状态（刷新/重启后恢复决策界面）
  GET  /health              — 健康检查
  GET  /download/{filename} — 旧版匿名报告下载

执行流程（product_analysis）：
  1. 快速意图识别（chat.py 内完成）
  2. 若为产品分析 → 调用 LangGraph StateGraph
  3. Graph 执行：intent_recognition → data_collector → multi_dim_analyzer
     → quality_review → overview_generator → human_feedback (interrupt)
  4. SSE 流结束后，等待用户决策
  5. POST /api/chat/decide → Command(resume=...) 恢复 Graph
  6. confirm → final_report_generator → END
     reject → multi_dim_analyzer → ... → human_feedback (再次 interrupt)

SSE 事件：
  event: token        data: {"content": "..."}
  event: done         data: {"intent": "..."}
  event: status       data: {"content": "..."}
  event: stage        data: {"step": "params|collect|analyze|review|overview|report"}
  event: dimension    data: {"dimension": "配色", "status": "done|failed", "index": 3, "total": 12}
  event: overview     data: {...}
  event: report_ready data: {markdown_url, pdf_url}
  event: task_status  data: {task_id, status, progress}
  event: error        data: {"content": "..."}
"""

import asyncio
import json
import threading
import time
from pathlib import Path
from datetime import datetime
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel
from langgraph.types import Command

from app.config import settings
from app.models.state import INITIAL_STATE
from app.llm.client import get_llm_client
from app.memory.short_term import ShortTermMemory
from app.memory.rolling_summary import RollingSummary
from app.memory.long_term import get_long_term_memory
from app.memory.skill_store import get_available_skills_text
from app.report.generator import get_report_generator, commit_report_files, collect_report_assets
from app.agent.prompts import INTENT_PROMPT
from app.auth import get_user_by_token
from app.task.manager import TaskManager
from app.agent.graph import get_analysis_graph
from app.logger import get_logger

router = APIRouter()
logger = get_logger(__name__)


class ChatRequest(BaseModel):
    content: str
    session_id: str = ""


class DecideRequest(BaseModel):
    session_id: str
    action: str = ""
    feedback: str = ""


# ==================== SSE 辅助 ====================


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _resolve_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return request.query_params.get("token", "")


# ==================== 会话记忆 ====================

# 会话级对话历史缓存（进程内，普通对话与分析共享；LRU 上限防内存无限增长）
_SESSION_HISTORIES: dict[str, list[dict]] = {}
# 会话滚动摘要（摘要记忆：溢出窗口的对话压缩后继续注入上下文），随历史同生命周期
_SESSION_SUMMARIES: dict[str, RollingSummary] = {}
_HISTORY_ORDER: list[str] = []
MAX_HISTORY_SESSIONS = 200


def _get_history(session_id: str) -> list[dict]:
    """获取会话的对话历史（跨请求保留，配合 ShortTermMemory 裁剪窗口）"""
    if session_id not in _SESSION_HISTORIES:
        _SESSION_HISTORIES[session_id] = []
        _HISTORY_ORDER.append(session_id)
        if len(_HISTORY_ORDER) > MAX_HISTORY_SESSIONS:
            evicted = _HISTORY_ORDER.pop(0)
            _SESSION_HISTORIES.pop(evicted, None)
            _SESSION_SUMMARIES.pop(evicted, None)
    return _SESSION_HISTORIES[session_id]


def _get_summary(session_id: str) -> RollingSummary:
    """获取会话滚动摘要（调用方均与 _get_history 成对出现，随之一起淘汰）"""
    return _SESSION_SUMMARIES.setdefault(session_id, RollingSummary())


async def _remember(session_id: str, role: str, content: str) -> list[dict]:
    """写入会话历史并收集溢出消息触发滚动摘要（best-effort，不抛错）

    Returns:
        裁剪后的会话消息列表（即 ShortTermMemory 窗口内的消息）
    """
    messages, dropped = ShortTermMemory(window=settings.short_term_window) \
        .add_and_get_overflow(_get_history(session_id), role, content)
    if dropped:
        summary = _get_summary(session_id)
        summary.record_overflow(dropped)
        await summary.maybe_update(get_llm_client())
    return messages


# ==================== 流式生成器 ====================


async def _chat_stream(content: str, session_id: str, current_user: dict | None):
    """处理用户消息：普通对话直接流式回复，商品分析走 LangGraph。

    current_user 由 /api/chat 端点前置解析（匿名限流需要先区分认证态）。
    """
    llm = get_llm_client()

    if current_user:
        logger.info("用户已认证: %s (session=%s)", current_user["username"], session_id)

    # ---------- 1. 快速意图识别 ----------
    try:
        # SKILL 清单注入（SQLite 读取为同步 I/O，放入线程池），供 LLM
        # 在意图识别的同时完成 SKILL 名称匹配（需求计划 5.3）
        skills_text = await asyncio.to_thread(get_available_skills_text)
        result = await llm.chat_json(
            messages=[{"role": "user", "content": INTENT_PROMPT.format(
                user_input=content, available_skills=skills_text)}],
            model=settings.intent_model,
        )
        intent = result.get("intent", "normal_chat")
        confidence = float(result.get("confidence", 0.0))
        matched_skill = result.get("skill") or ""
    except Exception as e:
        logger.error("意图识别失败: %s", e)
        intent = "normal_chat"
        confidence = 0.0
        matched_skill = ""

    logger.info("意图识别结果: %s (confidence=%.2f)", intent, confidence)

    # ---------- 2. 普通对话（不走 graph，直接流式 LLM） ----------
    if intent != "product_analysis" or confidence < 0.7:
        logger.info("普通对话模式，流式回复")
        messages = await _remember(session_id, "user", content)
        full = ""
        try:
            # 摘要记忆：窗口外早期内容以 system 消息形式延续进上下文
            async for t in llm.chat_stream(
                messages=_get_summary(session_id).apply(messages), temperature=0.7
            ):
                full += t
                yield _sse("token", {"content": t})
        except Exception as e:
            # 流中途异常（限流重试耗尽/额度降级拒绝拼接/网络中断）：必须以
            # error 事件收尾——SSE 直接断流会让前端 isProcessing 恒 true、
            # 输入区锁死。部分内容不写回会话历史（与下方 graph 路径一致）
            logger.error("普通对话流式失败: %s", e, exc_info=True)
            yield _sse("error", {"content": "回复生成中断，请重试"})
            return
        # 助手回复写回会话历史，下一轮对话可延续上下文
        await _remember(session_id, "assistant", full)
        yield _sse("done", {"intent": "normal_chat"})
        return

    # ---------- 3. 商品分析 — 走 LangGraph ----------
    # 未登录用户不允许使用商品分析
    if not current_user:
        yield _sse("error", {"content": "请先登录后再使用商品分析功能"})
        return

    # 分析请求同样写入会话历史（溢出部分进入滚动摘要），后续普通对话可延续上下文
    await _remember(session_id, "user", content)

    state = dict(INITIAL_STATE)
    state["messages"] = [{"role": "user", "content": content}]
    state["intent"] = "product_analysis"
    state["intent_confidence"] = confidence
    state["user_id"] = current_user["id"]
    # LLM 命中的 SKILL 名称（无命中为空串）：节点侧按名称加载预设覆盖参数
    state["skill_name"] = matched_skill if intent == "product_analysis" else ""

    # 检查是否已有中断中的图（同一个 session_id 发来第二条消息）。
    # 守卫必须前置到任务创建之前：否则守卫触发后任务永久停留在 running，
    # 会被"每用户单活跃任务"唯一索引锁死该用户的所有后续分析。
    graph = await get_analysis_graph()
    config = {"configurable": {"thread_id": session_id}}
    try:
        snapshot = await graph.aget_state(config)
        if snapshot and snapshot.next:
            yield _sse("error", {"content": "当前分析尚未完成，请先决策或终止"})
            return
    except ValueError:
        pass  # 新会话，无已有 checkpoint
    except Exception as e:
        logger.error("读取会话状态失败: %s", e, exc_info=True)
        yield _sse("error", {"content": "会话状态读取失败，请稍后重试"})
        return

    # 创建任务（状态机：pending → running 在分析真正开始时设置）
    current_task_id = None
    try:
        manager = TaskManager()
        current_task_id = await asyncio.to_thread(
            manager.create_task,
            user_id=current_user["id"],
            product_name=content[:50],
            session_id=session_id,
        )
        await asyncio.to_thread(
            manager.update_task, current_task_id, status=TaskManager.STATUS_RUNNING
        )
        state["task_id"] = current_task_id
        yield _sse("task_status", {
            "task_id": current_task_id, "status": "running", "progress": "任务已创建",
        })
    except RuntimeError as e:
        yield _sse("error", {"content": str(e)})
        return

    yield _sse("status", {"content": "正在分析请求参数并采集数据..."})

    try:
        async for mode, chunk in graph.astream(state, config, stream_mode=["updates", "custom"]):
            # 自定义事件：按 kind 分发——参数定稿事件与维度级进度共用 custom 通道
            if mode == "custom":
                if isinstance(chunk, dict) and chunk.get("kind") == "params":
                    yield _sse("params", chunk)
                else:
                    yield _sse("dimension", chunk)
                continue

            name = next(iter(chunk))
            upd = chunk[name]
            if not upd:
                continue

            if name == "intent_recognition":
                # 参数提取完成 → 进入采集阶段
                yield _sse("stage", {"step": "params"})

            elif name == "data_collector":
                await _update_task_progress(current_task_id, "数据采集")
                yield _sse("stage", {"step": "collect"})
                yield _sse("status", {
                    "content": f"已采集 {len(upd.get('raw_data', []))} 条商品数据，正在进行多维度分析...",
                })

            elif name == "multi_dim_analyzer":
                await _update_task_progress(current_task_id, "多维度分析")
                yield _sse("stage", {"step": "analyze"})
                yield _sse("status", {
                    "content": f"已完成 {len(upd.get('analysis_results', {}))} 个维度分析，正在进行质量审核...",
                })

            elif name == "quality_review":
                await _update_task_progress(current_task_id, "质量审核")
                yield _sse("stage", {"step": "review"})
                review = upd.get("quality_review", {})
                score = review.get("score", 80)
                passed = review.get("passed", True)
                if passed:
                    yield _sse("status", {"content": f"质量审核通过（得分 {score}）"})
                elif review.get("forced"):
                    yield _sse("status", {"content": f"质量审核得分 {score}，已达重试上限，生成概览供人工确认"})
                else:
                    yield _sse("status", {"content": f"质量审核得分 {score}，尝试改进中..."})

            elif name == "overview_generator":
                await _update_task_progress(current_task_id, "生成概览")
                yield _sse("stage", {"step": "overview"})
                overview = upd.get("overview", {})
                if overview:
                    yield _sse("overview", {"data": overview})

            # human_feedback → graph 执行 interrupt → astream 自然结束

    except asyncio.CancelledError:
        # 客户端断开（页面刷新/断网）时 uvicorn 取消 SSE 生成器，图执行随之
        # 中止且不会持久化中途 checkpoint——任务若不处理将永久 running，
        # 占死唯一活跃名额、会话端点谎报 idle、前端无恢复出口。
        # 如实标记 terminated（"放弃"语义），尽力清理残留 checkpoint 后
        # 重新抛出取消信号，由 ASGI 层正常收尾。
        # 注意：取消路径中 asyncio.to_thread 不可靠（ awaiting 任务已被取消），
        # 这里同步执行单行 SQLite UPDATE，短暂阻塞可接受（teardown 一次性）。
        if current_task_id:
            TaskManager().update_task(
                current_task_id,
                status=TaskManager.STATUS_TERMINATED,
                error_message="客户端连接断开，分析已中断",
            )
            logger.warning("客户端断开，任务已标记终止: task=%s", current_task_id)
        try:
            await _cleanup_checkpoint(session_id)
        except Exception as e:
            logger.warning("断连后清理 checkpoint 失败（不影响终态化）: %s", e)
        raise

    except Exception as e:
        logger.error("分析流程出错: %s", e, exc_info=True)
        if current_task_id:
            await asyncio.to_thread(
                TaskManager().update_task,
                current_task_id, status="failed", error_message=str(e),
            )
        await _cleanup_checkpoint(session_id)
        yield _sse("error", {"content": f"分析过程出错: {str(e)}"})


# ==================== 决策并发守卫 ====================
# 会话级决策互斥：并发 decide（双击/双端）都会通过 snapshot.next 检查并
# 各自 resume 同一 interrupt——同一分析双跑、双份报告文件、任务双写。
# 锁覆盖"读快照 → 鉴权 → resume 完成"全程；后到者等锁后重读快照，
# 自然落入"会话不在等待决策状态"分支被拒（无新错误语义）。
_decide_locks: dict[str, asyncio.Lock] = {}
_decide_lock_order: list[str] = []
MAX_DECIDE_LOCKS = 500


def _get_decide_lock(session_id: str) -> asyncio.Lock:
    """取会话决策锁（LRU 上限防内存无限增长；淘汰跳过持锁中的锁）"""
    if session_id not in _decide_locks:
        _decide_locks[session_id] = asyncio.Lock()
        _decide_lock_order.append(session_id)
        if len(_decide_lock_order) > MAX_DECIDE_LOCKS:
            for old in _decide_lock_order:
                if not _decide_locks[old].locked():
                    _decide_lock_order.remove(old)
                    _decide_locks.pop(old, None)
                    break
    return _decide_locks[session_id]


async def _decide_stream(session_id: str, action: str, feedback: str, token: str):
    """处理用户决策：会话级互斥后委托（并发决策仅一次 resume 生效）"""
    async with _get_decide_lock(session_id):
        async for event in _decide_stream_locked(session_id, action, feedback, token):
            yield event


async def _decide_stream_locked(session_id: str, action: str, feedback: str, token: str):
    """处理用户决策：用 Command(resume=...) 恢复 LangGraph 执行。

    - confirm → 生成报告 → report_ready
    - reject  → 重新分析 → overview
    - terminate → 结束
    """
    graph = await get_analysis_graph()
    config = {"configurable": {"thread_id": session_id}}

    # 读取 checkpoint 中的会话状态
    try:
        snapshot = await graph.aget_state(config)
    except ValueError:
        yield _sse("error", {"content": "会话不存在或已过期"})
        return

    if not snapshot or not snapshot.next:
        yield _sse("error", {"content": "会话不在等待决策状态"})
        return

    # 决策鉴权：仅登录用户且为会话归属人可决策
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None
    if not current_user:
        yield _sse("error", {"content": "请先登录后再操作"})
        return
    owner_id = (snapshot.values or {}).get("user_id", "")
    if owner_id != current_user["id"]:
        logger.warning("用户 %s 试图操作他人会话 (session=%s)", current_user["id"], session_id)
        yield _sse("error", {"content": "无权操作该会话"})
        return

    state_values = snapshot.values
    current_task_id = state_values.get("task_id")
    download_token_prefix = f"?token={token}" if token else ""

    # 决策：terminate 直接设状态不回流
    if action == "terminate":
        try:
            async for _ in graph.astream(Command(resume={"action": "terminate"}), config, stream_mode="updates"):
                pass
        except Exception:
            pass
        if current_task_id:
            await asyncio.to_thread(
                TaskManager().update_task,
                current_task_id, status=TaskManager.STATUS_TERMINATED,
            )
        # 图已执行到 END，不会再写 checkpoint，可直接清理
        await _cleanup_checkpoint(session_id)
        logger.info("用户终止分析 (session=%s)", session_id)
        return

    # confirm / reject — 恢复图执行并流式输出
    resume_data = {"action": action}
    if action == "reject":
        resume_data["feedback"] = feedback
        # 反馈历史写入长期记忆（供后续分析的参数提取个性化参考）
        if feedback:
            try:
                product = (state_values.get("params") or {}).get("product", "")
                await asyncio.to_thread(
                    get_long_term_memory().add_feedback,
                    current_user["id"], product, feedback,
                )
            except Exception as e:
                logger.warning("保存反馈历史失败: %s", e)

    try:
        # 终局事件标记：概览（等待下一轮决策）/ 报告就绪 / 错误 任一即算有了明确结局。
        # 图经 terminated 路由（reject 达最大迭代、非法 action）直接到 END，
        # 不产生任何更新事件——必须兜底收尾，否则任务永久 running、前端永久挂起。
        saw_terminal = False
        # 任务到终态后需清理 checkpoint；删除必须等 astream 循环结束——
        # 图到达 END 时 LangGraph 还会写入终局 checkpoint，提前删会留下残行
        checkpoint_dirty = False
        async for mode, chunk in graph.astream(Command(resume=resume_data), config, stream_mode=["updates", "custom"]):
            # 自定义事件：维度级进度（reject 重新分析时也会经过 analyzer）
            if mode == "custom":
                yield _sse("dimension", chunk)
                continue

            name = next(iter(chunk))
            upd = chunk[name]
            if not upd:
                continue

            if name == "multi_dim_analyzer":
                yield _sse("stage", {"step": "analyze"})
                yield _sse("status", {"content": "正在根据反馈重新分析..."})

            elif name == "quality_review":
                yield _sse("stage", {"step": "review"})

            elif name == "overview_generator":
                yield _sse("stage", {"step": "overview"})
                overview = upd.get("overview", {})
                if overview:
                    saw_terminal = True
                    yield _sse("overview", {"data": overview})

            elif name == "final_report_generator":
                yield _sse("stage", {"step": "report"})
                yield _sse("status", {"content": "正在生成详细报告..."})
                report_content = upd.get("final_report", "")
                report_filename = upd.get("report_filename", "report")

                if not report_content:
                    saw_terminal = True
                    yield _sse("error", {"content": "报告内容为空"})
                    continue

                # 保存文件（save_pdf 失败时返回空字符串，报告仅提供 Markdown）
                # weasyprint 渲染与文件写入为同步阻塞操作，放入线程池
                report_gen = get_report_generator()
                md_path = await asyncio.to_thread(
                    report_gen.save_markdown, report_content, report_filename
                )
                pdf_path = await asyncio.to_thread(
                    report_gen.save_pdf, report_content, report_filename
                )

                # 认证用户：文件统一复制到用户目录 + 更新任务记录
                if current_task_id and state_values.get("user_id"):
                    manager = TaskManager()
                    user_dir = Path(settings.report_output_dir) / state_values["user_id"]
                    # 报告配套图片（统计图表 + 商品实物图）随报告一并提交
                    chart_paths = collect_report_assets(md_path)
                    try:
                        # mkdir 也在原子提交内：目录创建失败同样走优雅 failed
                        # 分支，而不是炸掉整条 SSE 流
                        user_dir.mkdir(parents=True, exist_ok=True)
                        # copy-then-commit：复制全部成功才删源文件（同步 I/O 在线程池执行）。
                        # 任一复制失败时清理目标半成品并抛 OSError——源文件保留在
                        # reports 根目录（数据不丢），任务记录保存源路径供重试端点恢复，
                        # 不会出现"报告已移走而任务记录无路径"的孤儿
                        md_user_path, pdf_user_path = await asyncio.to_thread(
                            commit_report_files, md_path, pdf_path, chart_paths, user_dir
                        )
                    except OSError as e:
                        logger.error("报告文件落盘失败: %s", e, exc_info=True)
                        await asyncio.to_thread(
                            manager.update_task,
                            current_task_id,
                            status="failed",
                            error_message=f"报告文件保存失败: {e}",
                            report_md_path=md_path,
                            report_pdf_path=pdf_path or "",
                        )
                        checkpoint_dirty = True
                        yield _sse("error", {"content": "报告文件保存失败，可在任务列表重试恢复"})
                        saw_terminal = True
                        continue

                    await asyncio.to_thread(
                        manager.update_task,
                        current_task_id,
                        status="completed",
                        progress='{"step": "completed"}',
                        report_md_path=str(md_user_path),
                        report_pdf_path=str(pdf_user_path) if pdf_user_path else "",
                    )
                    # 任务已到终态：标记待清理（等 astream 结束后执行，
                    # 避免删后图写入 END 终局 checkpoint 留残行）
                    checkpoint_dirty = True

                    yield _sse("task_status", {
                        "task_id": current_task_id,
                        "status": "completed",
                        "progress": "报告已生成",
                    })

                    saw_terminal = True
                    report_payload = {
                        "markdown_url": f"/api/tasks/{current_task_id}/download/md{download_token_prefix}",
                        "markdown_filename": md_user_path.name,
                    }
                    if pdf_user_path:
                        report_payload.update({
                            "pdf_url": f"/api/tasks/{current_task_id}/download/pdf{download_token_prefix}",
                            "pdf_filename": pdf_user_path.name,
                        })
                    yield _sse("report_ready", report_payload)
                else:
                    # 匿名用户（遗留路径）：使用通用下载目录
                    logger.info("报告已生成: md=%s, pdf=%s",
                                 Path(md_path).name, pdf_path or "无")
                    saw_terminal = True
                    payload = {
                        "markdown_url": f"/download/{Path(md_path).name}",
                        "markdown_filename": Path(md_path).name,
                    }
                    if pdf_path:
                        payload.update({
                            "pdf_url": f"/download/{Path(pdf_path).name}",
                            "pdf_filename": Path(pdf_path).name,
                        })
                    yield _sse("report_ready", payload)

        # astream 已结束：图不会再写 checkpoint，统一清理终态残留
        if checkpoint_dirty:
            await _cleanup_checkpoint(session_id)

        # 兜底：流正常结束但没有任何终局事件 → 图走了 terminated 路由到 END
        # （reject 达最大迭代上限 / 非法 action）。显式同步任务状态并通知前端，
        # 避免任务永久 running、前端永久挂起。
        if not saw_terminal:
            logger.info("决策后图自然终止（未产生终局事件）: session=%s", session_id)
            if current_task_id:
                await asyncio.to_thread(
                    TaskManager().update_task,
                    current_task_id, status=TaskManager.STATUS_TERMINATED,
                )
            await _cleanup_checkpoint(session_id)
            yield _sse("terminated", {"content": "已达最大迭代轮次，分析已终止"})

    except asyncio.CancelledError:
        # 决策流中断连（confirm 报告生成阶段刷新/断网）：resume 已消费中断点，
        # 图无法续跑——任务如实终态化，避免永久 running 占死活跃名额。
        # 同步单行写（取消路径 to_thread 不可靠），清理后重抛取消信号。
        if current_task_id:
            TaskManager().update_task(
                current_task_id,
                status=TaskManager.STATUS_TERMINATED,
                error_message="客户端连接断开，决策流程已中断",
            )
            logger.warning("客户端断开，决策任务已标记终止: task=%s", current_task_id)
        try:
            await _cleanup_checkpoint(session_id)
        except Exception as e:
            logger.warning("断连后清理 checkpoint 失败（不影响终态化）: %s", e)
        raise

    except Exception as e:
        logger.error("决策流程出错: %s", e, exc_info=True)
        if current_task_id:
            await asyncio.to_thread(
                TaskManager().update_task,
                current_task_id, status="failed", error_message=str(e),
            )
        await _cleanup_checkpoint(session_id)
        yield _sse("error", {"content": f"处理决策时出错: {str(e)}"})


# ==================== SSE 端点 ====================


# ==================== 匿名聊天限流 ====================
# /api/chat 对未认证请求按 IP 固定窗口限频（成本防护：意图识别与普通
# 对话直连 LLM 消耗付费配额）。认证用户不受限（账号可追溯，分析并发
# 已由任务状态机约束）。进程内状态，重启清零；多 worker 各自计数。
_chat_rate_lock = threading.RLock()
# ip -> 窗口内匿名请求时间戳列表
_chat_anon_hits: dict[str, list[float]] = {}


def _prune_chat_rate_state(now: float):
    """惰性清理过期限流状态（调用方需持有 _chat_rate_lock）"""
    window = settings.chat_anon_window_minutes * 60
    for ip in [k for k, ts in _chat_anon_hits.items() if not ts or now - ts[-1] > window]:
        del _chat_anon_hits[ip]


def _check_chat_rate_limit(ip: str):
    """匿名聊天前置限流检查并占位计数：窗口内超限返回 429"""
    if settings.chat_anon_rate_limit <= 0:
        return
    now = time.time()
    window = settings.chat_anon_window_minutes * 60
    with _chat_rate_lock:
        _prune_chat_rate_state(now)
        hits = [t for t in _chat_anon_hits.get(ip, []) if now - t < window]
        if len(hits) >= settings.chat_anon_rate_limit:
            raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
        hits.append(now)
        _chat_anon_hits[ip] = hits


# 会话 ID 长度上限（前端为 uuid/时间戳形态 ≤36 字符，64 为宽松钳制）
MAX_SESSION_ID_CHARS = 64


@router.post("/api/chat")
async def chat(request: ChatRequest, raw_request: Request):
    """发送消息，返回 SSE 流。"""
    token = _resolve_token(raw_request)
    # 认证前置（terminate 端点同款模式）：匿名请求先限流后校验——错误
    # 响应不泄露限流前状态，超长 payload 也要占限流名额（防廉价刷量）
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None
    if not current_user:
        ip = raw_request.client.host if raw_request.client else "unknown"
        _check_chat_rate_limit(ip)
    # 输入长度校验在流开始前完成：超长 400 以 JSON 返回，前端走既有
    # !resp.ok 错误分支展示；避免 MB 级字符串进入 prompt/历史/checkpoint
    if len(request.content) > settings.chat_content_max_chars:
        raise HTTPException(
            status_code=400,
            detail=f"消息过长（最多 {settings.chat_content_max_chars} 字符）",
        )
    if len(request.session_id) > MAX_SESSION_ID_CHARS:
        raise HTTPException(status_code=400, detail="会话标识过长")
    return StreamingResponse(
        _chat_stream(request.content, request.session_id, current_user),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/chat/decide")
async def decide(request: DecideRequest, raw_request: Request):
    """用户决策（confirm/reject），返回 SSE 流。"""
    # 入参与 /api/chat 同规格钳制：feedback 整段进重分析 prompt 与长期
    # 记忆，无上限会被用来放大 LLM 调用成本与 checkpoint 体积
    if len(request.session_id) > MAX_SESSION_ID_CHARS:
        raise HTTPException(status_code=400, detail="会话标识过长")
    if len(request.feedback) > settings.chat_content_max_chars:
        raise HTTPException(
            status_code=400,
            detail=f"反馈内容过长（最多 {settings.chat_content_max_chars} 字符）",
        )
    token = _resolve_token(raw_request)
    return StreamingResponse(
        _decide_stream(request.session_id, request.action, request.feedback, token),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/chat/terminate")
async def terminate(request: DecideRequest, raw_request: Request):
    """终止当前分析（需登录且为会话归属人）。

    硬终止语义，双锚点清理：
    - checkpoint 带归属信息 → 校验归属，有残留节点（等待决策的 interrupt 或
      执行中途的 next）时删除 checkpoint 复位会话；
    - checkpoint 无归属信息（首节点完成前断连，aget_state 返回空快照）或无
      checkpoint → 以用户为锚点：每用户至多一条活跃任务（唯一索引保证），
      直接终止之；空快照不含任何用户数据，删除不构成信息风险；
    - 仅 pending/running 任务标记 terminated，completed/failed 终态不可改写。
    """
    # 会话标识与 decide 同规格钳制：超长 id 会进 checkpoint 线程 ID 与任务查询
    if len(request.session_id) > MAX_SESSION_ID_CHARS:
        raise HTTPException(status_code=400, detail="会话标识过长")
    token = _resolve_token(raw_request)
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None
    if not current_user:
        raise HTTPException(status_code=401, detail="请先登录")

    graph = await get_analysis_graph()
    config = {"configurable": {"thread_id": request.session_id}}
    try:
        snapshot = await graph.aget_state(config)
    except ValueError:
        snapshot = None

    values = (snapshot.values or {}) if snapshot else {}
    owner_id = values.get("user_id", "")
    if owner_id and owner_id != current_user["id"]:
        raise HTTPException(status_code=403, detail="无权操作该会话")

    # 删除残留 checkpoint：有 next（等待决策/中途残留）或快照无归属信息（孤儿
    # 快照）时清库复位；图已自然结束（next 为空且有归属）时保留会话恢复能力
    if snapshot and (snapshot.next or not owner_id):
        try:
            await graph.checkpointer.adelete_thread(request.session_id)
        except Exception as e:
            logger.warning("删除会话 %s 的 checkpoint 失败: %s", request.session_id, e)

    # 任务锚点：优先用 checkpoint 记录的任务；无归属快照/无快照时退化为当前
    # 用户的唯一活跃任务（兜底覆盖"断连早于首个 checkpoint 落盘"的场景）
    task_id = values.get("task_id", "")
    manager = TaskManager()
    if not task_id:
        active = await asyncio.to_thread(manager.get_active_task, current_user["id"])
        task_id = active.get("id", "") if active else ""
    if task_id:
        try:
            task = await asyncio.to_thread(manager.get_task, task_id)
            if (task and task.get("user_id") == current_user["id"]
                    and task.get("status") in (TaskManager.STATUS_PENDING, TaskManager.STATUS_RUNNING)):
                await asyncio.to_thread(
                    manager.update_task, task_id, status=TaskManager.STATUS_TERMINATED
                )
        except Exception as e:
            logger.warning("终止任务 %s 状态更新失败: %s", task_id, e)
    return {"status": "terminated", "content": "分析已终止。"}


@router.get("/api/chat/session/{session_id}")
async def get_session_state(session_id: str, raw_request: Request):
    """查询会话当前状态（需登录且为会话归属人）。

    用于前端刷新页面或服务重启后恢复界面：
    - waiting_decision: 分析已完成并等待用户决策，返回概览供前端重建决策卡片
    - completed:        报告已生成（报告文件从任务列表获取）
    - interrupted:      分析被中断（断连/服务重启），任务已终态化，可发起新请求
    - idle:             会话不存在或无进行中的分析
    """
    # 与 chat/decide/terminate 同规格钳制（置于鉴权前，廉价拒绝）：该值
    # 进入 aget_state 的 thread_id 与任务表等值查询，无界字符串不应到达
    if len(session_id) > MAX_SESSION_ID_CHARS:
        raise HTTPException(status_code=400, detail="会话标识过长")
    token = _resolve_token(raw_request)
    current_user = await asyncio.to_thread(get_user_by_token, token) if token else None
    if not current_user:
        raise HTTPException(status_code=401, detail="请先登录")

    graph = await get_analysis_graph()
    config = {"configurable": {"thread_id": session_id}}
    try:
        snapshot = await graph.aget_state(config)
    except ValueError:
        snapshot = None

    if not snapshot or not snapshot.values:
        # 终态会话的 checkpoint 已清理（防库膨胀）：completed 的恢复语义
        # 由任务记录锚定（任务创建时记录了 session_id）
        task = await asyncio.to_thread(
            TaskManager().get_task_by_session, current_user["id"], session_id
        )
        if task and task["status"] == TaskManager.STATUS_COMPLETED:
            return {"state": "completed", "task_id": task["id"]}
        if task and task["status"] in (TaskManager.STATUS_RUNNING,
                                       TaskManager.STATUS_TERMINATED):
            # running：断连取消处理尚在途（刷新后立刻查询的竞态窗口），或
            # 图尚无 checkpoint 的极早期；与下方 mid-state 分支同语义——
            # 惰性终态化并如实报告 interrupted，图若真在执行会被其完成时
            # 的终态更新覆盖（最终一致）。terminated：断连/手动终止的分析。
            if task["status"] == TaskManager.STATUS_RUNNING:
                await asyncio.to_thread(
                    TaskManager().update_task,
                    task["id"],
                    status=TaskManager.STATUS_TERMINATED,
                    error_message="分析执行中断（连接断开或服务重启），任务已自动终止",
                )
                logger.info("惰性终态化遗留 running 任务: task=%s", task["id"])
            return {"state": "interrupted", "task_id": task["id"]}
        return {"state": "idle"}

    owner_id = (snapshot.values or {}).get("user_id", "")
    if owner_id != current_user["id"]:
        raise HTTPException(status_code=403, detail="无权访问该会话")

    values = snapshot.values
    next_nodes = tuple(snapshot.next or ())
    # 仅当图停在 human_feedback 中断点（interrupt 等待决策）时才视为等待决策；
    # 其余 next 状态（如执行中途服务重启）不属于可恢复决策界面
    if "human_feedback" in next_nodes and values.get("overview"):
        return {
            "state": "waiting_decision",
            "overview": values.get("overview", {}),
            "task_id": values.get("task_id", ""),
            "product_name": (values.get("messages") or [{}])[-1].get("content", ""),
        }
    if values.get("final_report"):
        return {"state": "completed", "task_id": values.get("task_id", "")}
    # 图停在执行中途（服务重启遗留，或断连兜底）：执行它的流已不存在，
    # 任务不可能再到达终态——惰性标记 terminated 并如实报告 interrupted，
    # 避免任务永久 running 占死活跃名额、前端无限等待。
    # 竞态说明：同进程另一标签页在图执行中查询时也会走到这里，提前标记
    # 的 terminated 会被图完成时的 completed/failed 更新覆盖（最终一致）。
    task = await asyncio.to_thread(
        TaskManager().get_task_by_session, current_user["id"], session_id
    )
    if task and task["status"] == TaskManager.STATUS_RUNNING:
        await asyncio.to_thread(
            TaskManager().update_task,
            task["id"],
            status=TaskManager.STATUS_TERMINATED,
            error_message="分析执行中断（连接断开或服务重启），任务已自动终止",
        )
        logger.info("惰性终态化遗留 running 任务: task=%s", task["id"])
    if task and task["status"] in (TaskManager.STATUS_RUNNING, TaskManager.STATUS_TERMINATED):
        return {"state": "interrupted", "task_id": task["id"]}
    return {"state": "idle"}


# ==================== 遗留端点 ====================


@router.get("/health")
async def health():
    return {"status": "ok"}


@router.get("/download/{filename}")
async def download_report(filename: str):
    """旧版匿名报告下载（仅限 reports 目录内文件，防路径穿越）。"""
    report_dir = Path(settings.report_output_dir).resolve()
    filepath = (report_dir / filename).resolve()
    if not filepath.is_relative_to(report_dir) or not filepath.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    media_type = "application/octet-stream" if filepath.suffix == ".pdf" else "text/markdown"
    return FileResponse(path=str(filepath), filename=filepath.name, media_type=media_type)


# ==================== 辅助函数 ====================



async def _cleanup_checkpoint(session_id: str):
    """删除会话的 checkpoint（任务到达终态后调用，防 checkpoint 库无界膨胀）

    每次分析在 checkpoint 库写入逐超步的完整状态 JSON（含 raw_data、
    analysis_results、全部消息，实测每次分析 9-16 行），报告与任务状态
    在任务库/文件系统中已有持久副本，终态后 checkpoint 不再有用。
    best-effort：失败只记 warning，不影响交付。

    注意：仅任务终态（completed/failed/terminated）调用；
    waiting_decision（等待决策）会话必须保留以支持重启恢复。
    """
    if not session_id:
        return
    try:
        graph = await get_analysis_graph()
        await graph.checkpointer.adelete_thread(session_id)
        logger.info("已清理终态会话 checkpoint: %s", session_id)
    except Exception as e:
        logger.warning("清理会话 %s 的 checkpoint 失败: %s", session_id, e)


async def _update_task_progress(task_id: str | None, step: str):
    """更新任务进度（SQLite 写入为同步 I/O，放入线程池避免阻塞事件循环）"""
    if not task_id:
        return
    try:
        await asyncio.to_thread(
            # json.dumps 按语义正确构造（f-string 拼接不转义，step 含引号
            # 即写出非法 JSON，前端渲染循环裸 parse 会炸掉整次列表渲染）
            TaskManager().update_task, task_id,
            progress=json.dumps({"step": step}, ensure_ascii=False),
        )
    except Exception as e:
        logger.warning("更新任务进度失败: %s", e)
