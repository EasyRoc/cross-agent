"""
报告生成器

负责将最终分析报告保存为 Markdown 和 PDF 格式。
- Markdown: 直接保存 .md 文件
- PDF: 经 Markdown → HTML → weasyprint → PDF 转换

PDF 转换依赖 weasyprint 库；转换失败时返回空路径（报告仍提供 Markdown 格式），
调用方不得以 Markdown 路径冒充 PDF 路径。
"""

import re
import shutil

import markdown
from pathlib import Path
from app.config import settings
from app.logger import get_logger

logger = get_logger(__name__)


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """消毒文件名：仅保留中英文/数字/下划线/连字符，防止路径穿越与非法字符

    商品名来自 LLM 参数提取（源头是用户输入），可能包含 ../、/ 等字符，
    直接拼路径会造成任意文件写入。
    """
    cleaned = re.sub(r"[^\w\-]", "_", name)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return cleaned[:max_len] or "report"


class ReportGenerator:
    """报告文件生成器

    将报告文本保存为文件，支持 Markdown 和 PDF 两种格式。

    用法：
        gen = ReportGenerator()
        md_path = gen.save_markdown(content, filename)
        pdf_path = gen.save_pdf(content, filename)
    """

    def __init__(self):
        self.output_dir = Path(settings.report_output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        logger.info("报告输出目录: %s", self.output_dir.absolute())

    def save_markdown(self, content: str, filename: str) -> str:
        """保存 Markdown 文件

        Args:
            content: Markdown 格式的报告内容
            filename: 文件名（不含扩展名）

        Returns:
            文件的完整路径
        """
        filepath = self.output_dir / f"{sanitize_filename(filename)}.md"
        filepath.write_text(content, encoding="utf-8")
        logger.info("Markdown 报告已保存: %s (%d 字符)", filepath, len(content))
        return str(filepath)

    def markdown_to_html(self, md_content: str) -> str:
        """将 Markdown 转换为 HTML

        使用 Python-Markdown 库，启用 extra 和 codehilite 扩展。

        Args:
            md_content: Markdown 文本

        Returns:
            HTML 字符串
        """
        return markdown.markdown(
            md_content,
            extensions=["extra", "codehilite", "toc"],
        )

    def _embed_images_as_base64(self, md_content: str) -> str:
        """将 Markdown 引用的本地图片转为 base64 内联 HTML，使 PDF 自包含

        仅处理 output_dir 内实际存在的相对路径图片（防路径穿越），
        外部 URL 与不存在的引用原样保留。
        """
        import base64

        def replace(match):
            alt, ref = match.group(1), match.group(2)
            if re.match(r"^[a-z]+://", ref):
                return match.group(0)
            img_path = (self.output_dir / ref).resolve()
            if not img_path.is_relative_to(self.output_dir.resolve()) or not img_path.is_file():
                return match.group(0)
            data = base64.b64encode(img_path.read_bytes()).decode()
            # mime 按引用后缀映射（商品图可能是 jpg/webp），未识别按 png
            mime = {
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
            }.get(img_path.suffix.lower(), "image/png")
            return f'<img alt="{alt}" src="data:{mime};base64,{data}" style="max-width:100%;">'

        return re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", replace, md_content)

    def save_pdf(self, md_content: str, filename: str) -> str:
        """将报告保存为 PDF

        流程：Markdown → 本地图片转 base64 → HTML → 添加样式 → weasyprint 渲染 PDF。

        Args:
            md_content: Markdown 格式的报告内容
            filename: 文件名（不含扩展名）

        Returns:
            PDF 文件的完整路径；weasyprint 不可用或渲染失败时返回空字符串
        """
        html_content = self.markdown_to_html(self._embed_images_as_base64(md_content))

        # 为 PDF 添加打印样式
        styled_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
body {{ font-family: 'PingFang SC', 'Microsoft YaHei', sans-serif; padding: 40px; line-height: 1.8; color: #333; }}
h1 {{ color: #1a1a1a; border-bottom: 2px solid #2563eb; padding-bottom: 10px; }}
h2 {{ color: #2563eb; margin-top: 30px; }}
h3 {{ color: #374151; }}
blockquote {{ background: #f3f4f6; padding: 10px 20px; border-left: 4px solid #2563eb; margin: 0; }}
p {{ margin: 8px 0; }}
ul {{ margin: 8px 0; }}
table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
th {{ background: #f3f4f6; }}
</style>
</head>
<body>
{html_content}
</body>
</html>"""

        filepath = self.output_dir / f"{sanitize_filename(filename)}.pdf"
        try:
            from weasyprint import HTML
            HTML(string=styled_html).write_pdf(str(filepath))
            logger.info("PDF 报告已保存: %s", filepath)
        except Exception as e:
            logger.warning("PDF 生成失败（%s），报告仅提供 Markdown 格式", e)
            return ""

        return str(filepath)


def collect_report_assets(md_path: str) -> list[str]:
    """按报告文件名派生规则收集其配套图片（统计图表 + 商品实物图）

    图表 {stem}_chart_*.png、商品图 {stem}_img_*.{png,jpg,webp}，与 md
    同目录（reports 根目录或用户目录）；供落盘提交、重试恢复、zip 打包
    三处统一使用，避免派生规则散落多处。

    Args:
        md_path: 报告 md 文件路径（所在目录即图片目录）

    Returns:
        图片文件路径列表（chart 在前、img 在后，各自按名称排序）
    """
    src = Path(md_path)
    stem = src.stem
    chart = sorted(str(p) for p in src.parent.glob(f"{stem}_chart_*.png"))
    imgs = sorted(
        str(p) for p in src.parent.glob(f"{stem}_img_*")
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
    )
    return chart + imgs


def commit_report_files(
    md_path: str, pdf_path: str | None, chart_paths: list[str], user_dir: Path
) -> tuple[Path, Path | None]:
    """把报告文件复制进用户目录后提交（copy-then-commit，替代逐文件 move）

    md/pdf 为必需交付物，严格原子：先全部复制为临时文件，任一失败则清理
    半成品并抛 OSError（源文件原地保留，数据不丢，可人工恢复）；全部复制
    成功后才 rename 到正式文件名并删除源文件——不会出现"报告已移走而
    任务记录无路径"的孤儿。落盘失败的任务可凭任务记录中的源路径
    （report_md_path/report_pdf_path）经重试端点恢复。

    图表为增强内容，逐个 best-effort：单个复制失败只记 warning（对应图片
    裂图），不阻塞报告交付。

    同步 I/O（含磁盘写），异步调用方必须以 asyncio.to_thread 包裹。

    Returns:
        (md 新路径, pdf 新路径或 None)

    Raises:
        OSError: md/pdf 复制失败（源文件保留）
    """
    staged: list[tuple[Path, Path]] = []  # (临时文件, 正式目标)
    try:
        for src in (md_path, pdf_path):
            if not src:
                continue
            src_path = Path(src)
            dest = user_dir / src_path.name
            tmp = user_dir / f".{src_path.name}.tmp"
            shutil.copyfile(src_path, tmp)
            staged.append((tmp, dest))
    except OSError:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        raise

    md_dest = pdf_dest = None
    for tmp, dest in staged:
        tmp.replace(dest)
        if dest.suffix == ".pdf":
            pdf_dest = dest
        else:
            md_dest = dest

    # 提交已成功，删除源文件属清理性质：失败只记日志，不影响交付
    for src in (md_path, pdf_path):
        if src:
            try:
                Path(src).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("报告源文件清理失败（不影响交付）: %s", e)

    for chart in chart_paths:
        src_path = Path(chart)
        try:
            shutil.copyfile(src_path, user_dir / src_path.name)
            src_path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("报告图表复制失败（报告不含该图）: %s", e)

    return md_dest, pdf_dest


# ==================== 全局单例 ====================

_report_gen: ReportGenerator | None = None


def get_report_generator() -> ReportGenerator:
    """获取报告生成器单例"""
    global _report_gen
    if _report_gen is None:
        logger.info("首次初始化报告生成器")
        _report_gen = ReportGenerator()
    return _report_gen
