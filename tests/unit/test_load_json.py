"""_load_json 单元回归：长期记忆脏数据自愈（db7300d 探针固化）

memory.db 的 JSON 字段历史上被多来源写入，畸形行不应让读取侧炸掉。
"""

from app.memory.long_term import _load_json


class TestLoadJson:
    def test_valid_list_passthrough(self):
        assert _load_json('[{"a": 1}, "b"]') == [{"a": 1}, "b"]

    def test_empty_string_returns_empty_list(self):
        assert _load_json("") == []

    def test_none_returns_empty_list(self):
        assert _load_json(None) == []

    def test_broken_json_returns_empty_list(self):
        assert _load_json('{"a": 1') == []
        assert _load_json("not json at all") == []

    def test_non_list_json_returns_empty_list(self):
        # 合法 JSON 但不是数组（dict/标量）同样收敛为 []
        assert _load_json('{"a": 1}') == []
        assert _load_json("42") == []
        assert _load_json('"str"') == []
        assert _load_json("null") == []

    def test_non_string_input_returns_empty_list(self):
        # 直插脏行可能是数字/字节等类型，TypeError 路径收敛为 []
        assert _load_json(42) == []
        assert _load_json(b"bytes") == []
