"""
向量化服务

使用阿里百炼 text-embedding-v3 模型将文本转为向量，供 Milvus 检索使用。
"""

from app.llm.client import get_llm_client
from app.logger import get_logger

logger = get_logger(__name__)


class EmbeddingService:
    """向量化服务

    封装了阿里百炼的 Embedding 调用，提供便捷的向量化接口。

    用法：
        service = EmbeddingService()
        vector = await service.embed("男式衬衫")
    """

    def __init__(self):
        self.llm = get_llm_client()

    async def embed(self, text: str) -> list[float]:
        """单条文本向量化

        Args:
            text: 待向量化的文本

        Returns:
            float 向量列表
        """
        logger.debug("向量化文本: %s...", text[:50])
        vector = await self.llm.embed(text)
        logger.debug("向量化完成，维度 %d", len(vector))
        return vector


# ==================== 全局单例 ====================

_embedding: EmbeddingService | None = None


def get_embedding_service() -> EmbeddingService:
    """获取 Embedding 服务单例"""
    global _embedding
    if _embedding is None:
        logger.info("首次初始化 Embedding 服务")
        _embedding = EmbeddingService()
    return _embedding
