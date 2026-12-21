"""
短期记忆模块

维护最近 N 条对话消息，超出窗口时自动原地裁剪。
短期记忆是 AgentState.messages 的管理工具，提供添加和裁剪方法。
"""

from app.logger import get_logger

logger = get_logger(__name__)


class ShortTermMemory:
    """短期记忆管理器

    特点：
    - 固定窗口大小，超过时原地丢弃最早的消息
    - 消息以 [{"role": "user"/"assistant", "content": str}] 格式存储
    - 只做简单的数组管理，不涉及语义理解

    用法：
        memory = ShortTermMemory(window=20)
        messages = memory.add(messages, "user", "你好")
        messages = memory.trim(messages)

    注意：add() 原地修改传入列表并返回同一对象——调用方若把列表存入
    缓存（如 _SESSION_HISTORIES），裁剪与追加都会同步生效，不会出现
    "返回副本导致缓存膨胀 / 新消息丢失"的问题。
    """

    def __init__(self, window: int = 20):
        """
        Args:
            window: 保留的最大消息条数
        """
        self.window = window
        logger.debug("短期记忆初始化，窗口大小: %d 条", window)

    def add(self, messages: list[dict], role: str, content: str) -> list[dict]:
        """添加一条消息到对话历史

        自动裁剪超出窗口的消息（原地修改，返回值即传入列表）。

        Args:
            messages: 当前消息列表（会被原地修改）
            role: 角色，user 或 assistant
            content: 消息内容

        Returns:
            同一消息列表（裁剪后）
        """
        messages, _ = self.add_and_get_overflow(messages, role, content)
        return messages

    def add_and_get_overflow(
        self, messages: list[dict], role: str, content: str
    ) -> tuple[list[dict], list[dict]]:
        """添加消息并返回 (裁剪后列表, 本次被裁掉的消息)

        与 add() 相同的原地语义，额外暴露溢出消息供滚动摘要收集
        （摘要记忆：被裁掉的对话压缩后继续注入上下文，而非直接丢弃）。
        """
        messages.append({"role": role, "content": content})
        dropped: list[dict] = []
        if len(messages) > self.window:
            trimmed = len(messages) - self.window
            dropped = messages[:trimmed]
            del messages[:trimmed]
            logger.debug("短期记忆已裁剪 %d 条消息", trimmed)
        return messages, dropped

    def trim(self, messages: list[dict]) -> list[dict]:
        """裁剪消息列表到窗口大小

        Args:
            messages: 当前消息列表

        Returns:
            裁剪后的消息列表
        """
        if len(messages) > self.window:
            logger.debug("裁剪短期记忆: %d → %d 条", len(messages), self.window)
            return messages[-self.window:]
        return messages
