"""满额通知必须说真话（v0.2.226，评审 P1）。

2026-12-08 09:52 实际推送：「今天通道 B 的 15 条名额已用完，后续便签会压到明天」。
但当时只用了上午封顶的 8 条——当天 13:00 后又推了 6 条。而且键
`agent.cap_notice.20261208` 写死，真正 15 条耗尽时**再也不会通知**。
"""

from datetime import datetime
from types import SimpleNamespace

from agent.main import AgentMain
from tests.helpers import SH


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


class _Pusher:
    def __init__(self):
        self.bodies = []

    def agent_note(self, decision, grounded, code=None, target=None, **kw):
        self.bodies.append(decision.body)
        return "seq-1"


def _boss(conn, when, cap=15, morning=8, seq="seq-1"):
    b = AgentMain.__new__(AgentMain)
    p = _Pusher()
    agent = SimpleNamespace(channel_b_daily_cap=cap)
    if morning is not None:
        agent.channel_b_morning_cap = morning
    b.deps = SimpleNamespace(conn=conn, pusher=p,
                             cfg=SimpleNamespace(agent=agent))
    b.clock = _Clock(when)
    return b, p


def test_missing_morning_cap_key_notifies_the_default(conn):
    """缺键时满额通知说的是默认预留值（8/7），不是总量（15）。"""
    b, p = _boss(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH), morning=None)
    b._notify_cap_exhausted(b.clock.now())
    body = p.bodies[0]
    assert "8 条" in body and "下午 13:00 后还有 7 条" in body, (
        f"缺键时通知口径退回了总量：{body}")


def test_morning_notice_states_the_morning_cap(conn):
    b, p = _boss(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH))
    b._notify_cap_exhausted(b.clock.now())
    assert p.bodies, "没有发出通知"
    body = p.bodies[0]
    assert "8 条" in body, f"上午通知没提上午封顶：{body}"
    assert "15 条名额已用完" not in body, f"上午就说全天用完，是假话：{body}"
    assert "下午" in body and "7 条" in body


def test_afternoon_notice_states_the_daily_cap(conn):
    b, p = _boss(conn, datetime(2026, 12, 9, 14, 0, tzinfo=SH))
    b._notify_cap_exhausted(b.clock.now())
    assert "15 条名额已用完" in p.bodies[0]


def test_morning_and_afternoon_have_separate_keys(conn):
    """上午通知过，不挡住下午真耗尽时再通知一次。"""
    morning, _ = _boss(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH))
    morning._notify_cap_exhausted(morning.clock.now())
    afternoon, p2 = _boss(conn, datetime(2026, 12, 9, 14, 0, tzinfo=SH))
    afternoon._notify_cap_exhausted(afternoon.clock.now())
    assert p2.bodies, "上午的键把下午的通知挡掉了"


def test_failed_send_does_not_write_key(conn):
    b, p = _boss(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH))
    p.agent_note = lambda *a, **k: None
    b._notify_cap_exhausted(b.clock.now())
    assert conn.execute("SELECT 1 FROM job_state WHERE name LIKE 'agent.cap_notice.%'"
                        ).fetchone() is None


def test_reopen_notice_states_what_is_left_for_the_close(conn):
    """13:00-14:00 打满时说「14:00 后还有 4 条」，不能说「今天 15 条已用完」。"""
    b, p = _boss(conn, datetime(2026, 12, 9, 13, 30, tzinfo=SH))
    b._notify_cap_exhausted(b.clock.now())
    body = p.bodies[0]
    assert "13:00-14:00" in body, f"午后开盘的通知没说窗口：{body}"
    assert "15 条名额已用完" not in body, f"午后开盘就说全天用完，是假话：{body}"
    assert "14:00 后还有 4 条" in body, f"没明确尾盘还剩多少：{body}"


def test_reopen_notice_does_not_block_the_close_notice(conn):
    """午后开盘通知过，不挡住真正 15 条耗尽时的通知。"""
    reopen, _ = _boss(conn, datetime(2026, 12, 9, 13, 30, tzinfo=SH))
    reopen._notify_cap_exhausted(reopen.clock.now())
    close, p2 = _boss(conn, datetime(2026, 12, 9, 14, 30, tzinfo=SH))
    close._notify_cap_exhausted(close.clock.now())
    assert p2.bodies, "午后开盘的键把尾盘的通知挡掉了"
    assert "15 条名额已用完" in p2.bodies[0]
