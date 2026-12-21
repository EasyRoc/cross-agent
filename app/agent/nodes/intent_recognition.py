"""
意图识别节点

作为 LangGraph 的入口节点，负责：
1. 判断用户输入是"商品分析请求"还是"普通对话"
2. 如果是分析请求，提取商品、平台、维度、时间等参数
3. 将结果写回 AgentState，供后续节点使用

路由逻辑：
- product_analysis + confidence >= 0.7 → 进入数据采集流程
- normal_chat 或 confidence < 0.7 → 直接 LLM 回复，流程结束
"""

import asyncio
import json
import re
from app.llm.client import get_llm_client
from app.config import settings
from app.agent.prompts import INTENT_PROMPT, PARAMS_EXTRACT_PROMPT
from app.models.enums import Platform, Dimension, ALL_DIMENSIONS
from app.logger import get_logger

logger = get_logger(__name__)


def _normalize_params(params: dict, user_input: str) -> dict:
    """参数提取结果的 schema 防御

    LLM 偶发把数组字段返回为字符串（如 dimensions="价格带,配色"），
    下游按 list 消费时会逐字符 fan-out 出大量单字维度的无效 LLM 调用、
    产出垃圾分析并照常生成报告（", ".join(platforms) 同样逐字拼接）。
    在参数进入图执行前统一规范化类型；对正常路径（list 参数）幂等。

    Args:
        params: chat_json 的解析结果（可能是任意 JSON 值）
        user_input: 用户原始输入（product 缺失/畸形时的回退值）

    Returns:
        字段类型可靠的参数字典
    """
    if not isinstance(params, dict):
        params = {}

    def _as_list(value, fallback: list[str]) -> list[str]:
        """字符串按中英文分隔符拆分；列表逐项取字符串；其余回退默认"""
        if isinstance(value, str):
            parts = [p.strip() for p in re.split(r"[,，、;；\s]+", value) if p.strip()]
            return parts or fallback
        if isinstance(value, (list, tuple)):
            items = [str(v).strip() for v in value if str(v).strip()]
            return items or fallback
        return fallback

    # product：非字符串或为空时回退用户原始输入（与任务命名同用 50 字符截断）
    product = params.get("product")
    if not isinstance(product, str) or not product.strip():
        product = user_input
    params["product"] = product.strip()[:50]

    params["platforms"] = _as_list(params.get("platforms"), [Platform.ALL.value])
    params["dimensions"] = _as_list(params.get("dimensions"), list(ALL_DIMENSIONS))

    # time_range：规范化为非空字符串（tavily 时间映射与 prompt 均按字符串消费）
    time_range = params.get("time_range")
    params["time_range"] = time_range.strip() if isinstance(time_range, str) and time_range.strip() else "近30天"

    return params


async def intent_recognition_node(state: dict) -> dict:
    """意图识别 + 参数提取

    快通路：若 state["intent"] 和 state["params"] 已预设（由 chat.py 提前识别），
    直接跳过 LLM 调用返回空更新。

    正常流程：从用户最新消息中识别意图，提取分析参数。

    Args:
        state: 当前 AgentState
            state.messages[-1].content 是用户最新输入

    Returns:
        更新后的状态子集：
        - intent: 识别结果（product_analysis / normal_chat）
        - intent_confidence: 置信度
        - params: 分析参数（仅 product_analysis 时有值）
        - status: 保持 pending
    """
    # ===== 快通路：两者都已预设 =====
    if state.get("intent") == "product_analysis" and state.get("params"):
        logger.info("意图和参数已预设，跳过识别")
        return {}

    # 获取用户最新输入
    user_input = state["messages"][-1]["content"] if state["messages"] else ""

    # ===== 半快通路：intent 已知，只需提取参数 =====
    if state.get("intent") == "product_analysis" and not state.get("params"):
        logger.info("意图已知，直接提取参数")
        return await _extract_params_only(
            user_input, user_id=state.get("user_id", ""),
            skill_name=state.get("skill_name", ""),
        )

    logger.info("意图识别: %s...", user_input[:60])

    # ===== Step 1: 意图识别（含 SKILL 名称匹配，清单读取为同步 I/O 入线程池） =====
    llm = get_llm_client()
    from app.memory.skill_store import get_available_skills_text
    skills_text = await asyncio.to_thread(get_available_skills_text)
    prompt = INTENT_PROMPT.format(user_input=user_input, available_skills=skills_text)

    try:
        result = await llm.chat_json(
            messages=[{"role": "user", "content": prompt}],
            model=settings.intent_model,
        )
        intent = result.get("intent", "normal_chat")
        confidence = float(result.get("confidence", 0.0))
        matched_skill = result.get("skill") or ""
        logger.info("意图识别结果: %s (confidence=%.2f, skill=%s)",
                     intent, confidence, matched_skill or "无")
    except Exception as e:
        logger.error("意图识别调用失败: %s，默认 normal_chat", e)
        intent = "normal_chat"
        confidence = 0.0
        matched_skill = ""

    # 非分析请求或置信度不足，直接返回
    if intent != "product_analysis" or confidence < 0.7:
        return {
            "intent": intent,
            "intent_confidence": confidence,
            "params": None,
            "status": "pending",
        }

    # ===== Step 2: 提取分析参数（SKILL 预设在其中覆盖） =====
    return await _extract_params_only(
        user_input, user_id=state.get("user_id", ""), skill_name=matched_skill,
    )


async def _extract_params_only(user_input: str, user_id: str = "", skill_name: str = "") -> dict:
    """仅提取分析参数（intent 已确认为 product_analysis）。

    user_id 非空时把长期记忆（常用平台/维度、历史分析、改进要求）
    作为 system 消息注入，供参数提取个性化参考。
    skill_name 非空时加载对应 SKILL 预设：平台/维度/时间范围覆盖提取
    结果，附加指令并入 params 供分析 Prompt 注入（需求计划 5.3）。
    """
    from app.models.enums import Platform, ALL_DIMENSIONS
    from app.agent.prompts import PARAMS_EXTRACT_PROMPT

    llm = get_llm_client()
    platforms_str = ", ".join([p.value for p in Platform])
    dimensions_str = ", ".join(ALL_DIMENSIONS)
    params_prompt = PARAMS_EXTRACT_PROMPT.format(
        user_input=user_input,
        platforms=platforms_str,
        dimensions=dimensions_str,
    )

    # 长期记忆注入（SQLite 读取为同步 I/O，放入线程池）
    messages = [{"role": "user", "content": params_prompt}]
    if user_id:
        try:
            from app.memory.long_term import get_long_term_memory
            memory_context = await asyncio.to_thread(
                get_long_term_memory().get_context, user_id
            )
            if memory_context:
                messages.insert(0, {
                    "role": "system",
                    "content": "以下是该用户的历史偏好，仅供参考（本次请求的明确要求优先）：\n" + memory_context,
                })
                logger.info("参数提取注入长期记忆: user=%s", user_id)
        except Exception as e:
            logger.warning("读取长期记忆失败，跳过注入: %s", e)

    try:
        params = await llm.chat_json(
            messages=messages,
            model=settings.intent_model,
        )
        logger.info("参数提取完成: product=%s, platforms=%s, dimensions=%s, time=%s",
                     params.get("product"),
                     params.get("platforms"),
                     params.get("dimensions"),
                     params.get("time_range"))
    except Exception as e:
        logger.error("参数提取失败: %s，使用默认参数", e)
        params = {
            "product": user_input,
            "platforms": [Platform.ALL.value],
            "dimensions": ALL_DIMENSIONS,
            "time_range": "近30天",
        }

    # schema 防御：LLM 返回的字段类型畸形（如 dimensions 为字符串）在进入
    # 图执行前统一规范化，避免下游按字符 fan-out / 逐字拼接
    params = _normalize_params(params, user_input)

    # ===== SKILL 预设覆盖：平台/维度/时间以模板为准，附加指令并入 params =====
    if skill_name:
        try:
            from app.memory.skill_store import get_skill_store
            skill = await asyncio.to_thread(get_skill_store().get_by_name, skill_name)
        except Exception as e:
            logger.warning("读取 SKILL 失败（%s），按常规参数继续: %s", skill_name, e)
            skill = None
        if skill:
            if skill.platforms:
                params["platforms"] = skill.platforms
            if skill.dimensions:
                params["dimensions"] = skill.dimensions
            if skill.time_range:
                params["time_range"] = skill.time_range
            if skill.instructions:
                params["instructions"] = skill.instructions
            try:
                await asyncio.to_thread(get_skill_store().increment_use, skill.id)
            except Exception as e:
                logger.warning("SKILL 使用计数更新失败: %s", e)
            logger.info("SKILL 预设已覆盖参数: %s（平台=%s, 维度=%d 项）",
                         skill.name, params["platforms"], len(params["dimensions"]))
        else:
            logger.warning("意图识别返回的 SKILL 未找到: %s，按常规参数继续", skill_name)

    # 参数定稿后实时推送前端（侧栏"当前分析参数"展示真实值，含 SKILL 预设
    # 覆盖结果）。与 analyzer 的维度进度共用 custom 通道，按 kind 字段分发；
    # 不在流式上下文中调用时（单测直连）静默跳过，失败不影响分析主流程
    try:
        from langgraph.config import get_stream_writer
        stream_writer = get_stream_writer()
    except RuntimeError:
        stream_writer = None
    if stream_writer is not None:
        try:
            stream_writer({
                "kind": "params",
                "params": {
                    "product": params.get("product", ""),
                    "platforms": params.get("platforms", []),
                    "dimensions": params.get("dimensions", []),
                    "time_range": params.get("time_range", ""),
                },
                "skill": skill.name if skill_name and skill else "",
            })
        except Exception as e:
            logger.debug("参数事件发送失败: %s", e)

    return {
        "intent": "product_analysis",
        "params": params,
        "status": "pending",
    }
