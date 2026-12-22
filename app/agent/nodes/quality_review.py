"""
质量审核节点

在生成概览前对分析结果进行质量审核，确保：
1. 完整性：覆盖所有请求的分析维度
2. 数据支撑：结论有据可查
3. 一致性：各维度间不矛盾
4. 深度：分析有实质内容
5. 可操作性：建议切实可行

审核不通过时返回重新采集（最多 settings.max_quality_retries 次）；
达到上限后不再回退，直接生成概览，交由用户在确认环节把关。
"""

import json
from app.llm.client import get_llm_client
from app.config import settings
from app.agent.prompts import QUALITY_REVIEW_PROMPT
from app.logger import get_logger

logger = get_logger(__name__)


def _normalize_review(review: dict) -> dict:
    """审核结果的 schema 防御

    LLM 偶发把布尔字段返回为字符串（passed="false" 真值为真 → 带病数据
    误判通过、静默绕过质量门）、把分数返回为字符串（日志 %d 格式化抛
    异常 → 被外层 except 吞掉后畸形 review 原样进入判定）、把 issues/
    suggestions 返回为字符串（逐字符迭代且 dict.get 对字符串项崩溃，
    同样被 except 吞掉绕过质量门）。在进入判定与日志前统一规范化类型；
    对正常路径（bool/int/list 参数）幂等，就地修补保留附加键（如 forced）。
    """
    if not isinstance(review, dict):
        review = {}

    # passed：字符串按字面解析，其余非布尔值收敛为真值；缺省保持 True（fail-open，
    # 与调用失败时的"默认通过"分支语义一致）
    passed = review.get("passed", True)
    if isinstance(passed, str):
        review["passed"] = passed.strip().lower() not in ("false", "no", "0", "否")
    elif not isinstance(passed, bool):
        review["passed"] = bool(passed)

    # score：可转整数的用之，否则回退默认分
    score = review.get("score", 80)
    if isinstance(score, bool):
        score = 80
    try:
        review["score"] = int(score)
    except (TypeError, ValueError):
        review["score"] = 80

    def _as_list(value) -> list:
        if isinstance(value, str):
            return [value] if value.strip() else []
        return value if isinstance(value, list) else []

    # issues：非 dict 项包装为标准结构（下游日志按 issue.get 消费）
    issues = []
    for item in _as_list(review.get("issues")):
        if isinstance(item, dict):
            issues.append(item)
        elif str(item).strip():
            issues.append({"severity": "info", "description": str(item).strip()})
    review["issues"] = issues
    review["suggestions"] = [str(v) for v in _as_list(review.get("suggestions")) if str(v).strip()]
    review["missing_dimensions"] = [str(v) for v in _as_list(review.get("missing_dimensions")) if str(v).strip()]
    return review


async def quality_review_node(state: dict) -> dict:
    """质量审核

    调用 LLM 审核当前分析结果的质量。

    Args:
        state: 当前 AgentState
            state.params: 请求参数
            state.analysis_results: 各维度分析结果
            state.raw_data: 原始数据

    Returns:
        更新后的状态子集：
        - quality_review: 审核结果（passed/score/issues 等，须为 AgentState 已定义字段，
          否则 LangGraph 会按 schema 丢弃）
        - status: overview_generated（通过或达重试上限时）或 pending（需要改进）
        - quality_iteration: 未通过时的累计重试计数
    """
    llm = get_llm_client()
    params = state.get("params", {})
    analysis_results = state.get("analysis_results", {})
    raw_data = state.get("raw_data", [])
    quality_iteration = state.get("quality_iteration", 0)

    logger.info("===== 质量审核 =====")
    logger.info("参数: %s | 数据分析维度: %d | 数据量: %d",
                 params.get("product"), len(analysis_results), len(raw_data))

    prompt = QUALITY_REVIEW_PROMPT.format(
        params=json.dumps(params, ensure_ascii=False),
        analysis_results=json.dumps(analysis_results, ensure_ascii=False)[:4000],
        data_count=len(raw_data),
    )

    try:
        review = await llm.chat_json(
            messages=[{"role": "user", "content": prompt}],
            model=settings.intent_model,
        )
        review = _normalize_review(review)
        passed = review.get("passed", True)
        score = review.get("score", 80)
        issues = review.get("issues", [])
        suggestions = review.get("suggestions", [])

        logger.info("审核结果: %s (score=%d, issues=%d, suggestions=%d)",
                     "✅ 通过" if passed else "❌ 需改进",
                     score, len(issues), len(suggestions))

        if issues:
            for issue in issues:
                logger.info("  - [%s] %s", issue.get("severity", "info"), issue.get("description", ""))
        if suggestions:
            for sug in suggestions:
                logger.info("  - 建议: %s", sug)

    except Exception as e:
        logger.error("质量审核调用失败，默认通过: %s", e)
        review = {"passed": True, "score": 80, "issues": [], "missing_dimensions": [], "suggestions": []}

    if review.get("passed", True):
        return {
            "quality_review": review,
            "status": "overview_generated",
        }

    quality_iteration += 1
    if quality_iteration > settings.max_quality_retries:
        # 审核一直不过时不再无限回退，带病继续生成概览，交由用户在确认环节把关
        logger.warning(
            "质量审核未通过且已达重试上限 (%d 次)，跳过重新采集，生成概览供用户确认",
            settings.max_quality_retries,
        )
        review["forced"] = True
        return {
            "quality_review": review,
            "status": "overview_generated",
            "quality_iteration": quality_iteration,
        }

    logger.info("质量审核未通过（第 %d/%d 次），返回重新采集",
                 quality_iteration, settings.max_quality_retries)
    return {
        "quality_review": review,
        "status": "pending",
        "quality_iteration": quality_iteration,
    }
