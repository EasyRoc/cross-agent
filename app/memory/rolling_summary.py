"""
滚动摘要记忆（摘要记忆接入，README 路线图 P2）

短期记忆窗口裁掉的对话不再直接丢弃：溢出消息累积到阈值后调用 LLM 压缩成
一段持续滚动的会话摘要，注入后续普通对话上下文，让超出窗口的早期信息
（商品需求、用户偏好、反馈结论）仍可被引用。

设计约束：
- best-effort：摘要生成失败只记日志、溢出消息保序回退待下轮重试，
  绝不阻塞对话主链路
- pending 封顶防膨胀（LLM 持续不可用时丢弃最老的溢出消息）
- 进程内缓存，与会话历史同生命周期（LRU 淘汰由 chat.py 统一管理）
"""

from app.config import settings
from app.logger import get_logger

logger = get_logger(__name__)

# 触发一次摘要压缩所需的溢出消息条数（约 3 轮对话）
MIN_PENDING_MESSAGES = 6
# pending 硬上限：超过时丢弃最老的一半，防止 LLM 不可用时无界增长
MAX_PENDING_MESSAGES = 200
# 参与摘要的单条消息内容截断长度（防超长消息撑爆 prompt）
_PER_MESSAGE_CHARS = 200

SUMMARY_PROMPT = """你是对话摘要器。请把早期对话内容压缩成一段简洁摘要，保留：用户提到的商品与需求、表达过的偏好与反馈、达成的关键结论。直接输出摘要正文，不要任何解释或前后缀。

早期对话：
{dropped}

已有摘要（与新内容合并成一段，可为空）：
{existing}"""


def _format_messages(messages: list[dict]) -> str:
    """把消息列表格式化为摘要 prompt 的对话文本"""
    lines = []
    for m in messages:
        role = "用户" if m.get("role") == "user" else "助手"
        content = str(m.get("content", ""))[:_PER_MESSAGE_CHARS]
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


class RollingSummary:
    """会话滚动摘要：收集短期记忆溢出消息，累积后调用 LLM 压缩合并"""

    def __init__(self):
        self.text = ""
        self._pending: list[dict] = []

    def record_overflow(self, dropped: list[dict]):
        """记录本轮被短期记忆裁掉的消息"""
        if not dropped:
            return
        self._pending.extend(dropped)
        if len(self._pending) > MAX_PENDING_MESSAGES:
            # 丢最老的一半，保留较新的上下文
            self._pending = self._pending[len(self._pending) // 2:]
            logger.warning("滚动摘要 pending 超上限，已丢弃最老的溢出消息")

    async def maybe_update(self, llm) -> bool:
        """溢出消息累积到阈值时调用 LLM 滚动更新摘要

        Returns:
            本次是否实际更新了摘要
        """
        if len(self._pending) < MIN_PENDING_MESSAGES:
            return False
        dropped, self._pending = self._pending, []
        try:
            prompt = SUMMARY_PROMPT.format(
                dropped=_format_messages(dropped),
                existing=self.text or "（无）",
            )
            result = await llm.chat(
                messages=[{"role": "user", "content": prompt}],
                model=settings.summary_model,
            )
        except Exception as e:
            # best-effort：失败的消息保序回退，待下一轮溢出时重试
            logger.warning("滚动摘要生成失败（不影响对话）: %s", e)
            self._pending = dropped + self._pending
            return False
        new_text = (result or "").strip()
        if new_text:
            self.text = new_text
            logger.info("滚动摘要已更新，长度 %d，合并 %d 条溢出消息",
                        len(new_text), len(dropped))
            return True
        self._pending = dropped + self._pending
        return False

    def apply(self, messages: list[dict]) -> list[dict]:
        """把摘要作为 system 消息注入对话上下文（无摘要时原样返回）"""
        if not self.text:
            return messages
        system = {
            "role": "system",
            "content": f"以下是本会话更早内容的摘要，供延续上下文参考：\n{self.text}",
        }
        return [system, *messages]
