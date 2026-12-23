"""
报告图表生成服务

从采集的商品数据（raw_data）生成统计图表，供最终报告嵌入：
- 价格带分布（柱状图）
- 配色占比（饼图）
- 平台来源占比（饼图）

设计约束：
- matplotlib 为同步 CPU 密集库，本模块方法为纯同步实现，
  异步调用方必须以 asyncio.to_thread 包裹（见需求计划衔接约束）
- 后端固定 Agg（无显示环境）
- 按数据可用性逐图降级：字段缺失/数据不足时跳过该图，不抛异常
- 图片文件名由报告文件名派生（{stem}_chart_N_名称.png），
  与报告同目录存放，便于随报告一并移动与相对路径引用
"""

from contextlib import contextmanager
from pathlib import Path
import threading

import matplotlib

matplotlib.use("Agg")  # 必须在 pyplot 导入前设置无显示后端

import matplotlib.pyplot as plt  # noqa: E402

from app.logger import get_logger

logger = get_logger(__name__)

# pyplot 的 figure 注册表/rcParams 为进程级全局状态，而调用方经
# asyncio.to_thread 在线程池执行——多用户并发分析时多线程竞用会导致
# 串图、保存失败或 close 竞态崩溃。图表生成轻量（<=3 张小图），模块级
# 锁整段串行化，代价可忽略。
_CHART_LOCK = threading.Lock()

# 中文字体优先级（macOS/Linux/Windows 常见字体；缺失时 matplotlib 回退默认字体，
# 中文可能显示为方框但不影响生成流程）
plt.rcParams["font.sans-serif"] = [
    "PingFang SC", "Hiragino Sans GB", "Heiti TC", "Microsoft YaHei",
    "Noto Sans CJK SC", "WenQuanYi Zen Hei", "Arial Unicode MS", "sans-serif",
]
plt.rcParams["axes.unicode_minus"] = False  # 负号显示

# 图表统一配色（品牌蓝系）
BAR_COLOR = "#2563eb"
PIE_COLORS = ["#2563eb", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#94a3b8"]

# 价格带分箱（元）
PRICE_BINS = [(0, 50), (50, 100), (100, 200), (200, 500), (500, 10000)]
PRICE_LABELS = ["0-50", "50-100", "100-200", "200-500", "500+"]


def _prices(raw_data: list[dict]) -> list[float]:
    """提取有效正数价格"""
    prices = []
    for item in raw_data:
        price = item.get("price", 0)
        if isinstance(price, (int, float)) and price > 0:
            prices.append(float(price))
    return prices


def _counts(raw_data: list[dict], key: str) -> dict[str, int]:
    """统计某字段取值分布（过滤空值），返回 {值: 次数} 按次数降序"""
    counter: dict[str, int] = {}
    for item in raw_data:
        value = str(item.get(key, "") or "").strip()
        if value:
            counter[value] = counter.get(value, 0) + 1
    return dict(sorted(counter.items(), key=lambda kv: kv[1], reverse=True))


@contextmanager
def _figure(figsize: tuple[float, float]):
    """创建 figure 的上下文管理器：构建阶段异常时关闭 figure

    pyplot 将 figure 注册在全局注册表中，不 close 就永远不会被 GC——
    异常路径泄漏的 figure 会在长期运行的进程中持续累积。
    """
    fig, ax = plt.subplots(figsize=figsize)
    try:
        yield fig, ax
    except Exception:
        plt.close(fig)
        raise


def _save(fig, output_dir: Path, stem: str, index: int, name: str) -> Path:
    """保存图表文件（消毒由报告文件名保证，此处只追加受控后缀）

    无论保存成败都关闭 figure，防止异常路径泄漏。
    """
    path = output_dir / f"{stem}_chart_{index}_{name}.png"
    try:
        fig.tight_layout()
        fig.savefig(path, dpi=120)
    finally:
        plt.close(fig)
    logger.info("报告图表已生成: %s", path)
    return path


def generate_charts(raw_data: list[dict], filename_stem: str, output_dir=None) -> list[str]:
    """从商品数据生成统计图表，返回生成的图片路径列表（相对 output_dir 的文件名）

    Args:
        raw_data: 采集的商品数据（ProductResult.to_dict() 列表）
        filename_stem: 报告文件名（不含扩展名），图表文件名由其派生
        output_dir: 图表输出目录，缺省为报告输出目录

    Returns:
        生成的图片文件名列表（按生成顺序）；无可用数据时返回空列表
    """
    from app.config import settings

    if not raw_data:
        logger.info("无商品数据，跳过图表生成")
        return []

    out_dir = Path(output_dir) if output_dir else Path(settings.report_output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # pyplot 全局状态非线程安全：整段生成在模块级锁内串行执行
    with _CHART_LOCK:
        return _generate_charts_locked(raw_data, filename_stem, out_dir)


def _generate_charts_locked(raw_data: list[dict], filename_stem: str, out_dir: Path) -> list[str]:
    """生成三张统计图表（调用方须持有 _CHART_LOCK）"""
    charts: list[str] = []

    # ---- 1. 价格带分布（柱状图）----
    try:
        prices = _prices(raw_data)
        if len(prices) >= 2:
            counts = [sum(1 for p in prices if lo <= p < hi) for lo, hi in PRICE_BINS]
            with _figure((6, 3.5)) as (fig, ax):
                ax.bar(PRICE_LABELS, counts, color=BAR_COLOR)
                ax.set_title("价格带分布")
                ax.set_xlabel("价格区间（元）")
                ax.set_ylabel("商品数量")
                path = _save(fig, out_dir, filename_stem, len(charts) + 1, "价格带")
            charts.append(path.name)
    except Exception as e:
        logger.warning("价格带图表生成失败（跳过）: %s", e)

    # ---- 2. 配色占比（饼图）----
    try:
        colors = _counts(raw_data, "color")
        if len(colors) >= 2:
            # 取前 5 项，其余合并为"其他"
            items = list(colors.items())
            top, rest = items[:5], items[5:]
            labels = [k for k, _ in top] + (["其他"] if rest else [])
            values = [v for _, v in top] + ([sum(v for _, v in rest)] if rest else [])
            with _figure((5, 4)) as (fig, ax):
                ax.pie(values, labels=labels, colors=PIE_COLORS[: len(labels)],
                       autopct="%1.0f%%", startangle=90)
                ax.set_title("配色占比")
                path = _save(fig, out_dir, filename_stem, len(charts) + 1, "配色")
            charts.append(path.name)
    except Exception as e:
        logger.warning("配色图表生成失败（跳过）: %s", e)

    # ---- 3. 平台来源占比（饼图）----
    try:
        platforms = _counts(raw_data, "platform")
        if len(platforms) >= 2:
            labels = list(platforms.keys())
            values = list(platforms.values())
            with _figure((5, 4)) as (fig, ax):
                ax.pie(values, labels=labels, colors=PIE_COLORS[: len(labels)],
                       autopct="%1.0f%%", startangle=90)
                ax.set_title("数据来源平台占比")
                path = _save(fig, out_dir, filename_stem, len(charts) + 1, "平台")
            charts.append(path.name)
    except Exception as e:
        logger.warning("平台图表生成失败（跳过）: %s", e)

    logger.info("图表生成完成: %d 张", len(charts))
    return charts
