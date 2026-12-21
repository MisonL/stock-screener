"""**预扣口径与真实用量的差距必须被看见**（v0.2.186，生产实测）。

`Budget.deduct()` 扣的是保守预扣且不退不补——设计上接受"提前耗尽额度"，
但这个代价有多大，事后看只有一个现象：**下午 agent 忽然不说话**。

生产 2026-11-30：预扣 5,499,142 / 5,500,000 = 100%，真实 3,221,507 = 58.6%，
agent 从 14:22 起再无回合，而当天真实额度还剩 41%。
"""

from datetime import datetime
from types import SimpleNamespace

from tests.helpers import SH


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


def _boss(conn, used, limits=(5_500_000, 700_000)):
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(conn=conn)
    b.deps.budget = SimpleNamespace(
        limit_in=limits[0], limit_out=limits[1], _used=lambda: used)
    b.clock = _Clock(datetime(2026, 11, 30, 14, 22, tzinfo=SH))
    return b


def _audit(conn, real_in, real_out):
    with conn:
        conn.execute(
            "INSERT INTO token_audit(ts, pool, real_in, real_out, estimated,"
            " reserve_in, reserve_out, attempt_seq) VALUES ('2026-11-30T10:00:00+08:00',"
            " 'agent', ?, ?, 0, 0, 0, 1)", (real_in, real_out))


def test_note_spells_out_the_gap_and_suggests_a_limit(conn):
    """预扣 100%、真实 58.6% → 必须说清倍率并给出建议上限。"""
    b = _boss(conn, used=(5_499_142, 598_000))
    _audit(conn, 3_221_507, 161_124)
    note = b.budget_gap_note()
    assert "预扣已用 100%" in note, note
    assert "真实只用 59%" in note, note
    assert "上调到约" in note, note


def test_note_is_quiet_when_real_is_close_to_reserved(conn):
    """预扣与真实接近时不该喊"差距大"——否则这条提示会变成噪音。"""
    b = _boss(conn, used=(3_000_000, 400_000))
    _audit(conn, 2_900_000, 390_000)
    note = b.budget_gap_note()
    assert "上调到约" not in note, note


def test_note_without_audit_rows_still_works(conn):
    """没有真实用量可对照时也要能出话，只是不冒建议。"""
    b = _boss(conn, used=(5_000_000, 600_000))
    note = b.budget_gap_note()
    assert "预扣已用" in note, note
    assert "无真实用量可对照" in note, note


def test_note_never_raises_on_broken_budget(conn):
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(conn=conn, budget=None)
    b.clock = _Clock(datetime(2026, 11, 30, 14, 22, tzinfo=SH))
    assert b.budget_gap_note() == ""
