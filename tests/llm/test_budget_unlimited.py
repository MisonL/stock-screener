"""预算上限配 0 = **不限预算**（v0.2.256）。

2026-12-19 运维决定：不限制日预算。此前 `llm.budget.agent: [10500000, 1100000]`
在繁忙日（实测 589 attempt/天）会于 14:30 前后预扣见底，agent 当天剩下的时间
一条回合都不产出（2026-12-16 / 12-17 实测），尾盘的行情收不到。

口径：

- `0` = 该维度**不限**（与 `llm.timeouts.agent_call_s: 0` = 不设超时同一惯例）。
- 负数是**配错**，直接报错——错了要响，不能默默当成不限。
- **记账照旧**：不限的是"能不能再花"，不是"花了记不记"。`llm_budget` 与
  `token_audit` 两条流水照常写，成本页与 `budget_gap_note` 仍有数可查。
- agent 侧连带失效的两道门：**硬上限**（`_budget_exhausted_now`）与
  **预算配速**（`_paced_out`）——配速的目的是把一份固定额度摊到全天，
  没有额度就没有配速这回事。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from core.clock import FixedClock, SH
from llm.budget import Budget

T0 = datetime(2026, 10, 30, 10, 0, tzinfo=SH)


@pytest.fixture
def clock():
    return FixedClock(T0)


@pytest.fixture
def unlimited(conn, clock):
    return Budget(conn, "agent", (0, 0), clock)


def test_zero_is_unlimited(unlimited):
    assert unlimited.unlimited is True
    assert unlimited.unlimited_in is True and unlimited.unlimited_out is True
    assert unlimited.allow(10 ** 9, 10 ** 9) is True
    assert unlimited.deduct(10 ** 9, 10 ** 9) is True
    assert unlimited.remaining() == (float("inf"), float("inf"))


def test_unlimited_still_books_the_spend(unlimited, conn):
    """**不限的是上限，不是账**：预扣与真实用量照旧落库。"""
    unlimited.deduct(300, 50)
    row = conn.execute(
        "SELECT tokens_in, tokens_out FROM llm_budget WHERE pool='agent'").fetchone()
    assert (row[0], row[1]) == (300, 50)


def test_one_dimension_can_be_unlimited_alone(conn, clock):
    """两维独立：输入不限、输出照常封顶。"""
    b = Budget(conn, "agent", (0, 200), clock)
    assert b.unlimited is False
    assert b.unlimited_in is True and b.unlimited_out is False
    assert b.allow(10 ** 9, 100) is True
    assert b.allow(10 ** 9, 201) is False
    assert b.deduct(10 ** 9, 100) is True
    assert b.deduct(10 ** 9, 100) is True          # 恰好到 200，仍在上限内
    assert b.deduct(10 ** 9, 1) is False           # 输出维度照常封顶


def test_negative_limit_is_rejected(conn, clock):
    """负数是配错，不是"不限"——错了要响。"""
    with pytest.raises(ValueError):
        Budget(conn, "agent", (-1, 100), clock)


def test_agent_is_not_exhausted_and_not_paced_when_unlimited(conn, clock):
    """两道门在不限预算时整体不存在：硬上限不触发、配速不拦心跳。"""
    from agent.main import AgentMain

    class _Budget:
        limit_in = 0
        limit_out = 0
        unlimited = True
        unlimited_in = True
        unlimited_out = True

        def remaining(self):
            return (float("inf"), float("inf"))

        def _used(self):
            return (10 ** 7, 10 ** 6)

    m = AgentMain.__new__(AgentMain)
    m.deps = SimpleNamespace(conn=conn, budget=_Budget())
    m.clock = clock
    assert m._budget_exhausted_now() is False, "不限预算却判成额度耗尽"
    assert m._pace_used() == 0.0, "不限预算却还在配速"
    assert m.budget_gap_note() == "", "不限预算却还在算'预扣与真实差几倍'"
