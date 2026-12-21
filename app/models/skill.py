"""
SKILL 模板数据模型

用户可定义的可复用分析配置模板：封装平台偏好、维度选择、默认时间范围
与附加分析指令。对话中经 LLM 意图识别按名称命中（见需求计划 5.2/5.3），
预设参数覆盖常规参数提取结果。
"""

from pydantic import BaseModel, Field


class Skill(BaseModel):
    """SKILL 模板"""

    id: str                                  # 唯一标识（预置为固定 id，自定义为 uuid）
    name: str                                # 技能名称（唯一，LLM 按名称匹配）
    description: str = ""                    # 描述（注入意图识别 prompt 供匹配参考）
    icon: str = "🛠"                         # 展示图标
    platforms: list[str] = Field(default_factory=lambda: ["全网"])  # 预设平台
    dimensions: list[str] = Field(default_factory=list)             # 预设维度（空=全维度）
    time_range: str = "近30天"               # 默认时间范围
    instructions: str = ""                   # 附加分析指令（注入各维度分析 Prompt）
    use_count: int = 0                       # 使用次数（命中即递增，供排序）
