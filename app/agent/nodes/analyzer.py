"""
多维分析节点

对采集到的商品数据，从多个维度并行分析。
每个维度调用一次 LLM，通过 asyncio.gather 实现并行执行。

分析维度（12 个）：爆款、配色、价格带、品类、材质、风格、
人群、购买动机、痛点、使用场景、购买路径、生命周期

支持 HIL 反馈重新分析（iteration > 0 时使用 REANALYSIS_PROMPT）。
"""

import asyncio
import json
from langgraph.config import get_stream_writer
from app.llm.client import get_llm_client
from app.config import settings
from app.agent.prompts import ANALYSIS_PROMPT, REANALYSIS_PROMPT
from app.models.enums import ALL_DIMENSIONS
from app.logger import get_logger

logger = get_logger(__name__)


async def analyze_all_dimensions(state: dict) -> dict:
    """并行分析所有维度

    内部使用 asyncio.gather 同时调用 LLM 分析每个维度，
    显著减少总体等待时间。

    Args:
        state: 当前 AgentState
            state.params.dimensions: 需要分析的维度列表
            state.raw_data: 采集到的商品数据
            state.iteration: 当前迭代次数（0 为首次）
            state.feedback: 用户反馈（重新分析时使用）

    Returns:
        更新后的状态子集：
        - analysis_results: {维度名: 分析文本} 字典
        - status: 保持 pending
    """
    llm = get_llm_client()
    params = state.get("params", {})
    raw_data = state.get("raw_data", [])
    feedback = state.get("feedback", "")
    iteration = state.get("iteration", 0)
    instructions = params.get("instructions", "")

    product = params.get("product", "")
    time_range = params.get("time_range", "近30天")
    dimensions = params.get("dimensions", ALL_DIMENSIONS)

    logger.info("===== 维度分析开始 =====")
    logger.info("商品: %s | 维度: %d 个 | 迭代: 第 %d 轮",
                 product, len(dimensions), iteration + 1)

    # 序列化商品数据供 LLM 使用：按条数截断（前 15 条），
    # 不按字符截断——硬切字符串可能截断 JSON 转义序列产生脏数据
    data_json = json.dumps(raw_data[:15], ensure_ascii=False, indent=2)

    # 自定义流写入器：逐维度向前端发射进度事件（stream_mode="custom"）。
    # 不在流式上下文中调用节点时（如单测直连）返回空操作，保证不抛异常
    try:
        stream_writer = get_stream_writer()
    except RuntimeError:
        stream_writer = None

    def emit_dimension(dim: str, index: int, ok: bool):
        if stream_writer is None:
            return
        try:
            stream_writer({
                "dimension": dim,
                "status": "done" if ok else "failed",
                "index": index,
                "total": len(dimensions),
            })
        except Exception as e:  # 进度事件失败不影响分析主流程
            logger.debug("维度进度事件发送失败: %s", e)

    async def analyze_one(dim: str, index: int) -> tuple[str, str]:
        """分析单个维度

        Args:
            dim: 维度名称

        Returns:
            (维度名, 分析文本) 元组
        """
        if feedback and iteration > 0:
            # 重新分析：参考用户反馈
            prompt = REANALYSIS_PROMPT.format(
                feedback=feedback,
                dimension=dim,
                raw_data=data_json,
            )
        else:
            # 首次分析
            prompt = ANALYSIS_PROMPT.format(
                product=product,
                time_range=time_range,
                dimension=dim,
                raw_data=data_json,
            )

        # SKILL 附加指令（用户自定义模板）：追加在维度 Prompt 尾部，
        # 不改动共享模板；首析与反馈重析均生效
        if instructions:
            prompt += f"\n\n附加分析指令（用户自定义 SKILL，需重点落实）：\n{instructions}"

        try:
            result = await llm.chat(
                messages=[{"role": "user", "content": prompt}],
                model=settings.analysis_model,
            )
            logger.debug("维度 '%s' 分析完成（%d 字符）", dim, len(result.strip()))
            emit_dimension(dim, index, ok=True)
            return dim, result.strip()
        except Exception as e:
            logger.error("维度 '%s' 分析失败: %s", dim, e)
            emit_dimension(dim, index, ok=False)
            return dim, f"分析失败: {str(e)}"

    # 并行执行所有维度分析
    tasks = [analyze_one(dim, i) for i, dim in enumerate(dimensions)]
    results = await asyncio.gather(*tasks)

    # 汇总结果
    analysis_results = {}
    for dim, result in results:
        analysis_results[dim] = result

    logger.info("===== 维度分析完成: %d/ %d 个 =====",
                 len(results), len(dimensions))

    return {
        "analysis_results": analysis_results,
        "status": "pending",
    }
