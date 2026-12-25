"""_normalize_review 单元回归：质量门 schema 防御矩阵

审核结果是 fail-open 的（调用失败默认通过），LLM 返回畸形类型时若
不规范化会把带病数据误判为通过、静默绕过质量门。历史上由 mock 畸形
子分支 + e2e 单场景覆盖（6975c25），这里固化为直调纯函数的精确矩阵。
"""

from app.agent.nodes.quality_review import _normalize_review


class TestPassed:
    def test_string_false_rejected(self):
        # 核心缺陷回归：passed="false" 真值为真 → 带病数据误判通过
        assert _normalize_review({"passed": "false"})["passed"] is False
        assert _normalize_review({"passed": "No"})["passed"] is False
        assert _normalize_review({"passed": "0"})["passed"] is False
        assert _normalize_review({"passed": "否"})["passed"] is False

    def test_string_true_accepted(self):
        assert _normalize_review({"passed": "true"})["passed"] is True
        assert _normalize_review({"passed": " 是 "})["passed"] is True

    def test_missing_key_stays_absent_consumer_defaults_true(self):
        # 实现契约：passed 为布尔或缺省时规范化器不写键，fail-open 兜底
        # 在消费侧 quality_review_node 的 review.get("passed", True)
        out = _normalize_review({})
        assert "passed" not in out
        assert out.get("passed", True) is True

    def test_non_bool_non_str_coerced(self):
        assert _normalize_review({"passed": 1})["passed"] is True
        assert _normalize_review({"passed": None})["passed"] is False


class TestScore:
    def test_valid_int_passthrough(self):
        assert _normalize_review({"score": 65})["score"] == 65

    def test_string_number_coerced(self):
        assert _normalize_review({"score": "72"})["score"] == 72

    def test_bool_is_not_score(self):
        # bool 是 int 子类，True 会变 1——显式收敛为默认分
        assert _normalize_review({"score": True})["score"] == 80

    def test_garbage_falls_back_default(self):
        assert _normalize_review({"score": "很差"})["score"] == 80
        assert _normalize_review({"score": None})["score"] == 80


class TestIssuesAndLists:
    def test_string_issue_wrapped_to_dict(self):
        out = _normalize_review({"issues": ["数据不足"]})
        assert out["issues"] == [{"severity": "info", "description": "数据不足"}]

    def test_dict_issues_kept_verbatim(self):
        issue = {"severity": "high", "description": "x"}
        assert _normalize_review({"issues": [issue]})["issues"] == [issue]

    def test_blank_and_scalar_issues_dropped(self):
        assert _normalize_review({"issues": ["  ", 42]})["issues"] == [{"severity": "info", "description": "42"}]
        assert _normalize_review({"issues": None})["issues"] == []

    def test_suggestions_and_missing_dimensions_filtered(self):
        out = _normalize_review({
            "suggestions": ["补价格带", " ", 7],
            "missing_dimensions": "配色",
        })
        assert out["suggestions"] == ["补价格带", "7"]
        assert out["missing_dimensions"] == ["配色"]

    def test_extra_keys_preserved(self):
        # 就地修补保留附加键（如 forced 标记）
        out = _normalize_review({"passed": "true", "forced": True})
        assert out["forced"] is True


class TestTopLevel:
    def test_non_dict_recovered_to_defaults(self):
        for bad in (None, [], "通过", 1):
            out = _normalize_review(bad)
            assert out.get("passed", True) is True  # 键缺省，消费侧默认通过
            assert out["score"] == 80
            assert out["issues"] == []

    def test_normal_path_idempotent(self):
        review = {
            "passed": False,
            "score": 55,
            "issues": [{"severity": "high", "description": "缺数据"}],
            "suggestions": ["补充"],
            "missing_dimensions": ["价格带"],
        }
        assert _normalize_review(dict(review)) == review
