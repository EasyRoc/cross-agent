"""
商品图片下载器（需求优化计划 1.2：商品实物图片）

从采集数据的 tags 中提取图片 URL（生产源：Tavily include_images 返回的
商品图；兜底源：LLM 兜底数据自带 URL），下载到报告输出目录，供 Markdown
相对路径引用与 PDF base64 内嵌，随 zip 打包下载。

设计约束：
- best-effort：单图下载失败/超时/非图片内容只跳过该图，绝不影响报告生成
- 上限保护：最多 6 张、单张 5MB，防止异常数据拖垮报告产出
"""

from pathlib import Path
import asyncio

from app.logger import get_logger

logger = get_logger(__name__)

MAX_IMAGES = 6                        # 报告最多嵌入的商品图片数
MAX_IMAGE_BYTES = 5 * 1024 * 1024     # 单图大小上限
DOWNLOAD_TIMEOUT = 10.0               # 单图下载超时（秒）

# content-type → 文件扩展名（未识别类型按 png 保存，主流渲染器按内容嗅探）
_EXT_BY_CONTENT_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def _extract_image_urls(raw_data: list) -> list[str]:
    """从采集数据各商品的 tags 中提取图片 URL（去重保序，截取前 MAX_IMAGES 张）"""
    urls: list[str] = []
    for item in raw_data or []:
        if not isinstance(item, dict):
            continue
        for tag in item.get("tags") or []:
            if isinstance(tag, str) and tag.startswith(("http://", "https://")):
                urls.append(tag)
    seen: set[str] = set()
    unique = [u for u in urls if not (u in seen or seen.add(u))]
    return unique[:MAX_IMAGES]


async def fetch_product_images(raw_data: list, output_dir: Path, stem: str) -> list[str]:
    """并发下载商品图片到 output_dir，返回文件名列表（{stem}_img_{i}.png 形态）

    文件名与统计图表同规则由报告名派生，收集端（落盘/重试/zip）按
    {stem}_img_* 模式即可识别。并发下载把最坏尾延迟从 张数×单图超时
    （外网图最多 6×10s）压缩到单图超时；任一图失败只跳过并告警。

    编号在提交时预分配：中间某图失败会留下编号缺位（如 img_0、img_2），
    收集端按通配符匹配不受影响。

    Args:
        raw_data: 采集商品数据（dict 列表，tags 字段可能携带图片 URL）
        output_dir: 报告输出目录（图片与报告 md 同目录，供相对路径引用）
        stem: 报告文件名（不含扩展名），用作图片文件名前缀

    Returns:
        实际落盘的图片文件名列表（相对 output_dir，按提交顺序）
    """
    urls = _extract_image_urls(raw_data)
    if not urls:
        return []

    import httpx  # openai SDK 依赖已引入，此处复用

    async def download_one(index: int, url: str, client: "httpx.AsyncClient") -> str | None:
        """下载单张图：成功返回文件名，任何失败只告警并返回 None"""
        try:
            resp = await client.get(url)
            ctype = resp.headers.get("content-type", "").split(";")[0].strip()
            if resp.status_code != 200 or not ctype.startswith("image/"):
                raise ValueError(f"status={resp.status_code}, content-type={ctype!r}")
            if len(resp.content) > MAX_IMAGE_BYTES:
                raise ValueError(f"图片超过大小上限 {MAX_IMAGE_BYTES} 字节")
            ext = _EXT_BY_CONTENT_TYPE.get(ctype, ".png")
            name = f"{stem}_img_{index}{ext}"
            path = output_dir / name
            # 文件写入为同步 I/O，放入线程池
            await asyncio.to_thread(path.write_bytes, resp.content)
            return name
        except Exception as e:
            logger.warning("商品图片下载失败（跳过）: %s, %s", url, e)
            return None

    async with httpx.AsyncClient(
        timeout=DOWNLOAD_TIMEOUT, follow_redirects=True
    ) as client:
        # 并发下载共用一个连接池；结果按提交顺序排列，失败项为 None
        results = await asyncio.gather(
            *(download_one(i, url, client) for i, url in enumerate(urls))
        )
    saved = [name for name in results if name]
    if saved:
        logger.info("商品图片已并发下载 %d/%d 张", len(saved), len(urls))
    return saved
