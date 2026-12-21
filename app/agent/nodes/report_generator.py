"""
最终报告生成节点

用户确认概览后，由 LLM 生成完整的 Markdown 格式分析报告。
报告包含：核心发现、市场概况、多维度分析、策略建议、风险提示。

报告内容保存为 .md 和 .pdf 文件供用户下载。
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from app.llm.client import get_llm_client
from app.config import settings
from app.agent.prompts import REPORT_PROMPT
from app.report.generator import sanitize_filename
from app.logger import get_logger

logger = get_logger(__name__)


async def final_report_generator_node(state: dict) -> dict:
    """生成最终分析报告

    调用高能力模型（qwen-max）生成长篇 Markdown 报告。

    Args:
        state: 当前 AgentState
            state.params: 分析参数
            state.analysis_results: 各维度分析结果
            state.raw_data: 原始数据

    Returns:
        更新后的状态子集：
        - final_report: Markdown 格式的完整报告
        - report_filename: 报告文件名（不含后缀）
        - status: completed
    """
    llm = get_llm_client()
    params = state.get("params", {})
    analysis_results = state.get("analysis_results", {})
    raw_data = state.get("raw_data", [])

    product = params.get("product", "")
    time_range = params.get("time_range", "近30天")
    platforms = params.get("platforms", ["全网"])

    logger.info("===== 最终报告生成 =====")
    logger.info("商品: %s | 时间: %s | 来源: %s",
                 product, time_range, platforms)

    prompt = REPORT_PROMPT.format(
        product=product,
        time_range=time_range,
        platforms=", ".join(platforms),
        data_count=len(raw_data),
        generated_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        analysis_results=json.dumps(analysis_results, ensure_ascii=False)[:8000],
    )

    # 生成失败直接上抛：由 chat.py 的异常处理将任务标为 failed 并发送 SSE error 事件，
    # 绝不能把"报告生成失败"占位文本存成报告、把任务标为 completed
    report = await llm.chat(
        messages=[{"role": "user", "content": prompt}],
        model=settings.report_model,
    )
    report = report.strip()
    if not report:
        raise RuntimeError("报告生成返回空内容")
    logger.info("报告生成完成，长度 %d 字符", len(report))

    # 生成文件名（含时间戳 + 短随机段）：商品名经消毒防止路径穿越；
    # 时间戳精确到秒，两个用户同秒确认同名商品会碰撞——随机段保证唯一，
    # 避免后写者覆盖前者尚未移入用户目录的报告/图表文件
    filename = (f"{sanitize_filename(product)}_市场分析报告_"
                f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6]}")
    logger.info("报告文件名: %s", filename)

    # 报告图表：从采集数据生成统计图并追加到报告
    # （matplotlib 为同步 CPU 密集库，按衔接约束放入线程池）
    chart_files: list[str] = []
    try:
        from app.report.charts import generate_charts
        chart_files = await asyncio.to_thread(generate_charts, raw_data, filename)
    except Exception as e:
        logger.warning("图表生成失败（报告不含图表）: %s", e)

    if chart_files:
        # 相对路径引用：图片与报告文件同目录，PDF 生成时转 base64 内嵌
        chart_section = "\n\n## 数据可视化\n\n" + "\n\n".join(
            f"![{Path(name).stem.rsplit('_', 1)[-1]}]({name})"
            for name in chart_files
        )
        report += chart_section
        logger.info("报告已追加图表小节: %s", chart_files)

    # 商品实物图片：从采集数据 tags 提取图片 URL 下载到报告目录（需求计划 1.2），
    # 相对路径引用与图表同模式；下载 best-effort，失败不含小节
    try:
        from app.report.generator import get_report_generator
        from app.report.image_fetcher import fetch_product_images
        img_files = await fetch_product_images(
            raw_data, get_report_generator().output_dir, filename
        )
    except Exception as e:
        img_files = []
        logger.warning("商品图片获取失败（报告不含商品图）: %s", e)
    if img_files:
        img_section = "\n\n## 商品图片展示\n\n" + "\n\n".join(
            f"![商品图 {i + 1}]({name})" for i, name in enumerate(img_files)
        )
        report += img_section
        logger.info("报告已追加商品图片小节: %s", img_files)

    # 长期记忆：记录本次分析并沉淀平台/维度偏好（SQLite 写入放入线程池）
    user_id = state.get("user_id", "")
    if user_id:
        try:
            from app.memory.long_term import get_long_term_memory
            await asyncio.to_thread(
                get_long_term_memory().add_analysis,
                user_id,
                product,
                time_range=time_range,
                platforms=platforms,
                dimensions=params.get("dimensions", []),
                report_file=filename,
            )
        except Exception as e:
            logger.warning("保存长期记忆失败: %s", e)

    return {
        "final_report": report,
        "report_filename": filename,
        "status": "completed",
    }
