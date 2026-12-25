"""_normalize_overview 单元回归：LLM 概览 schema 防御矩阵

LLM 偶发把数组/对象字段返回为字符串或标量（6975c25 轮实证的失效
模式），前端按 list/dict 消费会炸 SSE 流或渲染垃圾条目。历史上由
mock 畸形子分支 + e2e 黑盒覆盖，这里固化为直调纯函数的精确矩阵。
"""

from app.agent.nodes.overview_generator import _normalize_overview


class TestKeyFindings:
    def test_string_split_by_separators(self):
        out = _normalize_overview({"key_findings": "价格偏高，质量不错;包装一般\n需改进"}, "商品")
        assert out["key_findings"] == ["价格偏高", "质量不错", "包装一般", "需改进"]

    def test_list_items_stringified_and_empties_dropped(self):
        # 空白项被剔除；None 经 str() 强转为 "None" 保留（当前实现的防御性强转）
        out = _normalize_overview({"key_findings": ["a", 123, " ", None, "b"]}, "商品")
        assert out["key_findings"] == ["a", "123", "None", "b"]

    def test_scalar_becomes_empty_list(self):
        out = _normalize_overview({"key_findings": 42}, "商品")
        assert out["key_findings"] == []


class TestDimensionSummaries:
    def test_string_parsed_to_pairs(self):
        out = _normalize_overview({"dimension_summaries": "价格: 偏高，配色: 柔和"}, "商品")
        assert out["dimension_summaries"] == {"价格": "偏高", "配色": "柔和"}

    def test_full_width_colon_normalized(self):
        out = _normalize_overview({"dimension_summaries": "价格：偏高"}, "商品")
        assert out["dimension_summaries"] == {"价格": "偏高"}

    def test_list_parsed_to_pairs(self):
        out = _normalize_overview({"dimension_summaries": ["价格: 高", "质量: 好"]}, "商品")
        assert out["dimension_summaries"] == {"价格": "高", "质量": "好"}

    def test_dict_values_stringified(self):
        out = _normalize_overview({"dimension_summaries": {"价格": 3.5, "质量": None}}, "商品")
        assert out["dimension_summaries"] == {"价格": "3.5", "质量": "None"}

    def test_scalar_becomes_empty_dict(self):
        assert _normalize_overview({"dimension_summaries": 7}, "商品")["dimension_summaries"] == {}


class TestTopLevelDefense:
    def test_non_dict_input_recovered_with_fallback_title(self):
        for bad in (None, [], "概览", 42):
            out = _normalize_overview(bad, "男式衬衫")
            assert out["title"] == "男式衬衫 市场分析"
            assert out["key_findings"] == []
            assert out["dimension_summaries"] == {}

    def test_missing_or_blank_title_falls_back(self):
        assert _normalize_overview({}, "商品X")["title"] == "商品X 市场分析"
        assert _normalize_overview({"title": "   "}, "商品X")["title"] == "商品X 市场分析"

    def test_title_stripped(self):
        assert _normalize_overview({"title": "  报告标题  "}, "商品")["title"] == "报告标题"

    def test_summary_coerced_to_str(self):
        assert _normalize_overview({"summary": 123}, "商品")["summary"] == "123"
        assert _normalize_overview({"summary": None}, "商品")["summary"] == ""

    def test_normal_path_idempotent(self):
        overview = {
            "title": "标题",
            "summary": "摘要",
            "key_findings": ["一", "二"],
            "dimension_summaries": {"价格": "稳"},
        }
        assert _normalize_overview(dict(overview), "商品") == overview
