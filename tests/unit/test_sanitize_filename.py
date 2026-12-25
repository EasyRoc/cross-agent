"""sanitize_filename 单元回归：路径穿越与非法字符消毒矩阵

历史上由 /tmp 一次性探针验证（eeaee5e 轮），固化为持久测试。
商品名源自用户输入经 LLM 提取，直接拼路径会造成任意文件写入。
"""

import pytest

from app.report.generator import sanitize_filename


class TestSanitizeFilename:
    def test_path_traversal_flattened(self):
        # ../ 与 / 全部消毒为下划线，产物不含路径分隔符
        out = sanitize_filename("../../etc/passwd")
        assert "/" not in out
        assert ".." not in out
        assert out == "etc_passwd"

    def test_all_special_chars_becomes_report(self):
        # 纯特殊字符消毒后为空，回退 "report" 保证文件名永不为空
        assert sanitize_filename("../..") == "report"
        assert sanitize_filename("...") == "report"
        assert sanitize_filename("") == "report"
        assert sanitize_filename("///") == "report"

    def test_normal_chinese_name_preserved(self):
        assert sanitize_filename("男式衬衫") == "男式衬衫"
        assert sanitize_filename("iPhone 15-ProMax_256G") == "iPhone_15-ProMax_256G"

    def test_illegal_filename_chars_replaced(self):
        out = sanitize_filename('a/b\\c:*?"<>|d')
        for ch in '/\\:*?"<>|':
            assert ch not in out

    def test_max_len_clamped(self):
        out = sanitize_filename("长" * 200)
        assert len(out) <= 80

    def test_max_len_custom(self):
        assert len(sanitize_filename("a" * 100, max_len=10)) == 10

    def test_never_returns_dotfile(self):
        # strip("._-") 保证产物不以点开头（隐藏文件）
        out = sanitize_filename(".hidden")
        assert not out.startswith(".")
