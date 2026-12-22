"""
概览生成节点

将多维度分析结果汇总为一份简洁的概览，展示给用户确认。
概览包含：标题、摘要、核心发现、各维度结论。

概览数据将流式返回给用户，用户确认后才进入最终报告生成。
用户拒绝时可输入反馈重新分析。
"""

import json
import re
from datetime import datetime
from app.llm.client import get_llm_client
from app.config import settings
from app.agent.prompts import OVERVIEW_PROMPT
from app.logger import get_logger

logger = get_logger(__name__)


def _normalize_overview(overview: dict, product: str) -> dict:
    """概览结果的 schema 防御

    LLM 偶发把数组/对象字段返回为字符串或标量（与参数提取的
    dimensions="价格带,配色" 同类失效模式），前端按 list/dict 消费时
    要么抛 TypeError 中断整条 SSE 流（key_findings 为字符串），要么
    逐字符渲染垃圾条目（dimension_summaries 为字符串）。在概览进入
    状态前统一规范化类型；对正常路径（list/dict 参数）幂等。

    Args:
        overview: chat_json 的解析结果（可能是任意 JSON 值）
        product: 商品名（title 缺失/畸形时的回退值）

    Returns:
        字段类型可靠的概览字典
    """
    if not isinstance(overview, dict):
        overview = {}

    title = overview.get("title")
    overview["title"] = (
        title.strip() if isinstance(title, str) and title.strip()
        else f"{product} 市场分析"
    )
    summary = overview.get("summary")
    overview["summary"] = summary if isinstance(summary, str) else (str(summary) if summary else "")

    # key_findings：字符串按分隔符拆分；列表逐项取字符串；其余清空（前端按 [] 容忍）
    findings = overview.get("key_findings")
    if isinstance(findings, str):
        overview["key_findings"] = [
            p.strip() for p in re.split(r"[,，、;；\n]+", findings) if p.strip()
        ]
    elif isinstance(findings, list):
        overview["key_findings"] = [str(v) for v in findings if str(v).strip()]
    else:
        overview["key_findings"] = []

    # dimension_summaries：dict 逐项取串；列表/字符串按 "维度: 结论" 解析为 dict
    def _pairs_to_dict(items) -> dict:
        out = {}
        for item in items:
            s = str(item).replace("：", ":")
            key, _, val = s.partition(":")
            out[key.strip() or s.strip()] = val.strip()
        return out

    dim = overview.get("dimension_summaries")
    if isinstance(dim, dict):
        overview["dimension_summaries"] = {str(k): str(v) for k, v in dim.items()}
    elif isinstance(dim, list):
        overview["dimension_summaries"] = _pairs_to_dict([i for i in dim if str(i).strip()])
    elif isinstance(dim, str):
        overview["dimension_summaries"] = _pairs_to_dict(
            [p for p in re.split(r"[,，、;；\n]+", dim) if p.strip()]
        )
    else:
        overview["dimension_summaries"] = {}
    return overview


async def overview_generator_node(state: dict) -> dict:
    """生成分析概览

    调用 LLM 将所有维度的分析结果整合为一份结构化概览。

    Args:
        state: 当前 AgentState
            state.params: 分析参数
            state.analysis_results: 各维度分析结果
            state.raw_data: 原始数据

    Returns:
        更新后的状态子集：
        - overview: 概览数据（title, summary, key_findings, dimension_summaries）
        - status: overview_generated
    """
    llm = get_llm_client()
    params = state.get("params", {})
    analysis_results = state.get("analysis_results", {})
    raw_data = state.get("raw_data", [])

    product = params.get("product", "")
    time_range = params.get("time_range", "近30天")
    platforms = params.get("platforms", ["全网"])
    dimensions = params.get("dimensions", [])

    logger.info("===== 概览生成 =====")
    logger.info("商品: %s | 维度: %d 个 | 数据: %d 条",
                 product, len(analysis_results), len(raw_data))

    prompt = OVERVIEW_PROMPT.format(
        product=product,
        time_range=time_range,
        platforms=", ".join(platforms),
        data_count=len(raw_data),
        dimensions=", ".join(dimensions),
        analysis_results=json.dumps(analysis_results, ensure_ascii=False)[:5000],
    )

    try:
        overview = await llm.chat_json(
            messages=[{"role": "user", "content": prompt}],
            model=settings.report_model,
        )
    except Exception as e:
        logger.error("概览生成失败，使用默认概览: %s", e)
        overview = {
            "title": f"{product} 市场分析报告",
            "summary": f"对 {product} 在 {time_range} 内的市场情况进行分析",
            "key_findings": ["数据加载中..."],
            "dimension_summaries": {},
        }
    overview = _normalize_overview(overview, product)

    logger.info("概览生成完成: %s", overview.get("title", ""))
    logger.info("核心发现: %d 条", len(overview.get("key_findings", [])))
    logger.info("维度摘要: %d 个", len(overview.get("dimension_summaries", {})))

    # 补充元信息
    overview["product"] = product
    overview["time_range"] = time_range
    overview["platforms"] = platforms
    overview["data_count"] = len(raw_data)

    return {
        "overview": overview,
        "status": "overview_generated",
    }
