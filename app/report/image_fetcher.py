"""
商品图片下载器（需求优化计划 1.2：商品实物图片）

从采集数据的 tags 中提取图片 URL（生产源：Tavily include_images 返回的
商品图；兜底源：LLM 兜底数据自带 URL），下载到报告输出目录，供 Markdown
相对路径引用与 PDF base64 内嵌，随 zip 打包下载。

设计约束：
- best-effort：单图下载失败/超时/非图片内容只跳过该图，绝不影响报告生成
- 上限保护：最多 6 张、单张 5MB，防止异常数据拖垮报告产出
- SSRF 防护：仅允许 http(s) 且目标为公网地址——URL 校验 + 每一跳重定向
  复检，内网/链路本地/保留/多播地址一律拒绝（拒绝按 best-effort 跳过）。
  回环地址例外放行：本地开发与 e2e mock 的图片服务都在 127.0.0.1
"""

from pathlib import Path
from urllib.parse import urljoin, urlparse
import asyncio
import ipaddress
import socket

from app.logger import get_logger

logger = get_logger(__name__)

MAX_IMAGES = 6                        # 报告最多嵌入的商品图片数
MAX_IMAGE_BYTES = 5 * 1024 * 1024     # 单图大小上限
DOWNLOAD_TIMEOUT = 10.0               # 单图下载超时（秒）
MAX_REDIRECTS = 3                     # 单图重定向跳数上限（每跳均过 SSRF 校验）

# content-type → 文件扩展名（未识别类型按 png 保存，主流渲染器按内容嗅探）
_EXT_BY_CONTENT_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def _assert_public_http_url(url: str) -> None:
    """SSRF 校验：仅 http(s) 且解析出的全部地址不属于非公网网段。

    回环地址放行（本地开发与 e2e mock 依赖）；私有/链路本地/保留/多播/
    未指定地址抛 ValueError（调用方按 best-effort 跳过该图）。域名解析
    为同步 I/O，调用方须放入线程池执行。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"非 http(s) 图片 URL: {url!r}")
    try:
        infos = socket.getaddrinfo(
            parsed.hostname, parsed.port,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as e:
        raise ValueError(f"图片域名解析失败: {parsed.hostname!r}, {e}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback:
            continue  # 本地开发 / e2e mock
        if ip.is_private or ip.is_link_local or ip.is_reserved \
                or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"图片 URL 指向非公网地址: {url!r} -> {ip}")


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

    async def _guarded_stream_get(client: "httpx.AsyncClient", url: str):
        """带 SSRF 复检的受限流式 GET：返回未读的流式响应（调用方负责关闭）。

        逐跳跟随重定向（上限 MAX_REDIRECTS），每一跳重新校验目标地址后再
        请求；关闭客户端级自动重定向（follow_redirects=False），确保被投毒
        的重定向目标同样过闸。中间跳响应立即 aclose，不读 body 不留句柄。
        返回的响应体未读：调用方以 aiter_bytes 流式消费（大小上限在流式
        路径上生效，防止超大响应先全量进内存），用毕必须 aclose。
        DNS 解析（getaddrinfo）为同步 I/O，经线程池执行不阻塞事件循环。
        """
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await asyncio.to_thread(_assert_public_http_url, current)
            req = client.build_request("GET", current)
            resp = await client.send(req, stream=True)
            if resp.status_code not in _REDIRECT_STATUSES:
                return resp
            location = resp.headers.get("location")
            await resp.aclose()  # 中间跳：拿到 Location 即关闭，不读 body
            if not location:
                raise ValueError(f"重定向缺少 Location: {current!r}")
            current = urljoin(current, location)
        raise ValueError(f"重定向跳数超过上限 {MAX_REDIRECTS}: {url!r}")

    async def download_one(index: int, url: str, client: "httpx.AsyncClient") -> str | None:
        """下载单张图：成功返回文件名，任何失败只告警并返回 None"""
        resp = None
        try:
            resp = await _guarded_stream_get(client, url)
            ctype = resp.headers.get("content-type", "").split(";")[0].strip()
            if resp.status_code != 200 or not ctype.startswith("image/"):
                raise ValueError(f"status={resp.status_code}, content-type={ctype!r}")
            # 声明超限的提前中止：Content-Length 可信时省一次无效传输
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_IMAGE_BYTES:
                raise ValueError(f"图片声明大小超过上限 {MAX_IMAGE_BYTES} 字节")
            # 流式读取并逐块计数：累计超过上限立即中止，杜绝"先全量进内存
            # 再校验"导致上限形同虚设（图片 URL 来自公网搜索结果，不可信）
            chunks: list[bytes] = []
            received = 0
            async for chunk in resp.aiter_bytes():
                received += len(chunk)
                if received > MAX_IMAGE_BYTES:
                    raise ValueError(f"图片超过大小上限 {MAX_IMAGE_BYTES} 字节")
                chunks.append(chunk)
            content = b"".join(chunks)
            ext = _EXT_BY_CONTENT_TYPE.get(ctype, ".png")
            name = f"{stem}_img_{index}{ext}"
            path = output_dir / name
            # 文件写入为同步 I/O，放入线程池
            await asyncio.to_thread(path.write_bytes, content)
            return name
        except Exception as e:
            logger.warning("商品图片下载失败（跳过）: %s, %s", url, e)
            return None
        finally:
            # 流式响应必须显式关闭：含超限中止/异常路径，防句柄与连接泄漏
            if resp is not None:
                await resp.aclose()

    async with httpx.AsyncClient(
        timeout=DOWNLOAD_TIMEOUT, follow_redirects=False
    ) as client:
        # 并发下载共用一个连接池；结果按提交顺序排列，失败项为 None
        results = await asyncio.gather(
            *(download_one(i, url, client) for i, url in enumerate(urls))
        )
    saved = [name for name in results if name]
    if saved:
        logger.info("商品图片已并发下载 %d/%d 张", len(saved), len(urls))
    return saved
