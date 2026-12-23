"""
Tavily 网络检索 MCP

通过 Tavily Search API 进行网络检索，获取公开的商品和市场信息。
当 RAG 和各平台 MCP 数据不足时，也负责 LLM 兜底生成模拟数据。

数据来源优先级：
1. RAG（公司私有商品库）
2. 各平台 MCP（电商平台接口）
3. Tavily（网络检索） ← 本模块
4. LLM 兜底生成（完全由 LLM 生成模拟数据）
"""

import asyncio

from app.config import settings
from app.mcp.base import BaseMCP, ProductResult
from app.logger import get_logger

logger = get_logger(__name__)

# Tavily 搜索结果提取 prompt：从网页搜索结果中提取结构化商品信息
SEARCH_PROMPT = """你是一个商品信息采集助手。请根据以下搜索结果为用户提供结构化商品信息。

搜索结果：
{search_results}

用户查询：{query}

请从以上结果中提取商品信息，按以下 JSON 格式返回（数组）：
[
  {{
    "name": "商品名称",
    "price": 价格数字,
    "category": "品类",
    "material": "材质",
    "color": "配色",
    "style": "风格",
    "target_audience": "目标人群",
    "description": "描述"
  }}
]
如果某些字段无法从结果中推断，请留空字符串。
最多返回 5 条商品。"""

# LLM 兜底生成 prompt：当没有任何外部数据时，由 LLM 生成合理模拟数据
FALLBACK_PROMPT = """你是一个电商商品分析专家。用户需要分析以下品类/商品的市场情况，请根据你的知识生成合理的模拟商品数据。

品类：{query}
平台：{platform}
时间范围：{time_range}

请生成 5 条具有代表性的商品，按 JSON 格式返回：
[
  {{
    "name": "商品名称",
    "price": 价格数字,
    "category": "品类",
    "material": "材质",
    "color": "配色",
    "style": "风格",
    "target_audience": "目标人群",
    "description": "商品描述",
    "tags": ["标签1", "标签2"]
  }}
]

要求：数据要合理、有区分度，覆盖不同价格带和风格。"""


def _parse_price(value) -> float:
    """容错解析价格：支持数字、'1,299'、'¥1299.00' 等格式

    解析失败返回 0.0（ProductResult 约定：缺失字段留空，0 表示未知），
    避免单条脏数据让 float() 抛异常丢掉整批结果。
    """
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        cleaned = "".join(ch for ch in cleaned if ch.isdigit() or ch == ".")
        try:
            return float(cleaned) if cleaned else 0.0
        except ValueError:
            return 0.0
    return 0.0


def _normalize_tags(value) -> list:
    """tags 字段容错：非 list（如模型返回字符串）时丢弃，避免下游序列化失败"""
    return value if isinstance(value, list) else []


class TavilyMCP(BaseMCP):
    """Tavily 网络检索 MCP

    提供两种能力：
    1. search(): 通过 Tavily API 检索网络，再用 LLM 提取结构化信息
    2. fallback_generate(): 无外部数据时，LLM 直接生成模拟数据
    """

    def __init__(self):
        self.api_key = settings.tavily_api_key
        self._client = None

    @property
    def client(self):
        """延迟初始化 Tavily 客户端，避免缺少 API Key 时报错"""
        if self._client is None and self.api_key:
            try:
                from tavily import TavilyClient
                self._client = TavilyClient(api_key=self.api_key)
                logger.info("Tavily 客户端初始化成功")
            except Exception as e:
                logger.warning("Tavily 客户端初始化失败: %s", e)
                self._client = None
        return self._client

    async def search(
        self,
        query: str,
        time_range: str = "近30天",
        limit: int = 10,
        **kwargs,
    ) -> list[ProductResult]:
        """通过 Tavily 搜索网络商品信息

        流程：Tavily API 搜索 → LLM 提取结构化数据 → 映射为 ProductResult

        Args:
            query: 搜索关键词
            time_range: 时间范围（近7天/近30天/近90天）
            limit: 返回结果数量上限

        Returns:
            商品数据列表，无结果或出错时返回空列表
        """
        # 未配置 API Key 时直接返回空
        if not self.api_key or not self.client:
            logger.warning("Tavily 未配置 API Key，跳过网络检索")
            return []

        # 时间范围映射（Tavily 仅支持 day/week/month/year，无 90 天档位，
        # 近90天按 month 处理，由 prompt 中的时间范围描述补充语义）
        time_map = {"近7天": "week", "近30天": "month", "近90天": "month"}
        t_range = time_map.get(time_range)
        logger.info("Tavily 搜索: query=%s, time_range=%s", query, time_range)

        # 调用 Tavily API（SDK 为同步实现，放入线程池避免阻塞事件循环）
        # include_images：响应附带商品图片 URL（需求计划 1.2 图片来源）
        try:
            response = await asyncio.to_thread(
                self.client.search,
                query=f"{query} 商品 市场 分析 趋势",
                search_depth="advanced",
                max_results=limit,
                include_images=True,
                time_range=t_range,
            )
            results = response.get("results", [])
            # 图片 URL 暂存到首个商品的 tags（图片归属到具体商品的元数据
            # Tavily 不提供，报告侧只按 URL 下载展示，不参与分析维度统计）
            image_urls = [
                img if isinstance(img, str) else str(img.get("url", ""))
                for img in (response.get("images") or [])
            ]
            image_urls = [u for u in image_urls if u.startswith(("http://", "https://"))]
            logger.info("Tavily 返回 %d 条结果、%d 张图片", len(results), len(image_urls))
        except Exception as e:
            logger.error("Tavily API 调用失败: %s", e)
            return []

        # 没有搜索结果时提前返回
        if not results:
            return []

        # 用 LLM 从搜索结果中提取结构化商品信息
        from app.llm.client import get_llm_client
        llm = get_llm_client()

        search_text = "\n\n".join(
            f"标题：{r.get('title','')}\n内容：{r.get('content','')}\n链接：{r.get('url','')}"
            for r in results[:10]
        )

        try:
            result_json = await llm.chat_json(
                messages=[{
                    "role": "user",
                    "content": SEARCH_PROMPT.format(search_results=search_text, query=query)
                }],
            )
            items = result_json if isinstance(result_json, list) else result_json.get("results", [])
            logger.debug("LLM 从搜索结果中提取了 %d 条商品", len(items))
        except Exception as e:
            logger.error("LLM 提取商品信息失败: %s", e)
            items = []

        # 映射为统一 ProductResult 格式（价格/tags 容错，脏数据不中断整批）
        products = []
        for item in items[:5]:
            if not isinstance(item, dict):
                # LLM 偶发在列表中混入非 dict 元素（如字符串）：跳过该元素，
                # 其余商品正常映射——此处在 try 之外，不设防会中断整批
                logger.warning("LLM 提取结果含非 dict 元素，已跳过: %r", item)
                continue
            products.append(ProductResult(
                platform="tavily",
                name=item.get("name", ""),
                price=_parse_price(item.get("price", 0)),
                category=item.get("category", ""),
                material=item.get("material", ""),
                color=item.get("color", ""),
                style=item.get("style", ""),
                target_audience=item.get("target_audience", ""),
                description=item.get("description", ""),
                tags=_normalize_tags(item.get("tags")),
            ))

        # 商品图片 URL 暂存进首个商品的 tags，随数据流入报告侧下载嵌入
        # （无商品时图片无处挂载，直接丢弃）
        if products and image_urls:
            products[0].tags.extend(image_urls[:3])

        return products

    async def fallback_generate(
        self,
        query: str,
        platform: str = "全网",
        time_range: str = "近30天",
    ) -> list[ProductResult]:
        """LLM 兜底生成商品数据

        当所有数据源（RAG、MCP、网络检索）都无数据时，
        由 LLM 根据自身知识生成合理的模拟商品数据。

        Args:
            query: 商品查询
            platform: 平台名称
            time_range: 时间范围

        Returns:
            模拟商品数据列表
        """
        logger.info("LLM 兜底生成数据: query=%s, platform=%s", query, platform)

        from app.llm.client import get_llm_client
        llm = get_llm_client()

        try:
            result_json = await llm.chat_json(
                messages=[{
                    "role": "user",
                    "content": FALLBACK_PROMPT.format(
                        query=query, platform=platform, time_range=time_range
                    )
                }],
            )
            items = result_json if isinstance(result_json, list) else result_json.get("results", [])
            logger.info("LLM 生成了 %d 条商品数据", len(items))
        except Exception as e:
            logger.error("LLM 兜底生成失败: %s", e)
            items = []

        products = []
        for item in items[:5]:
            if not isinstance(item, dict):
                # 与 search() 同款防御：兜底路径是数据源全空时的最后防线，
                # 单个脏元素中断整批等于分析彻底无数据
                logger.warning("LLM 兜底结果含非 dict 元素，已跳过: %r", item)
                continue
            products.append(ProductResult(
                platform="llm_fallback",
                name=item.get("name", ""),
                price=_parse_price(item.get("price", 0)),
                category=item.get("category", ""),
                material=item.get("material", ""),
                color=item.get("color", ""),
                style=item.get("style", ""),
                target_audience=item.get("target_audience", ""),
                description=item.get("description", ""),
                tags=_normalize_tags(item.get("tags")),
            ))

        return products
