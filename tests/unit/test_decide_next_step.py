"""decide_next_step 单元回归：HIL 决策路由与最大迭代边界

路由错误会把用户拖入错误的分支（拒绝后不重析、或无限重析）。
max_iterations 边界用 monkeypatch 钉死，不依赖 .env 配置。
"""

import pytest

from app.config import settings
from app.agent.nodes.human_feedback import decide_next_step


@pytest.fixture()
def max_iter_3(monkeypatch):
    monkeypatch.setattr(settings, "max_iterations", 3)
    return 3


class TestDecideNextStep:
    def test_confirmed_routes_to_report(self):
        assert decide_next_step({"status": "confirmed"}) == "confirmed"

    def test_rejected_below_limit_reanalyzes(self, max_iter_3):
        assert decide_next_step({"status": "rejected", "iteration": 1}) == "rejected"
        assert decide_next_step({"status": "rejected", "iteration": 2}) == "rejected"

    def test_rejected_at_limit_terminates(self, max_iter_3):
        # iteration >= max_iterations 即终止（第 3 轮不再重析）
        assert decide_next_step({"status": "rejected", "iteration": 3}) == "terminated"
        assert decide_next_step({"status": "rejected", "iteration": 4}) == "terminated"

    def test_rejected_zero_iteration_reanalyzes(self, max_iter_3):
        assert decide_next_step({"status": "rejected", "iteration": 0}) == "rejected"

    def test_terminated_and_unknown_status_terminate(self):
        assert decide_next_step({"status": "terminated"}) == "terminated"
        assert decide_next_step({"status": "weird"}) == "terminated"
        assert decide_next_step({}) == "terminated"
