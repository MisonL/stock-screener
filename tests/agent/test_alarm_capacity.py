"""排期不能超过产能（v0.2.224）。

2026-12-07/08 实测：

| 日期 | 计划回访 | 真正跑到 | 兑现率 |
|------|---------|---------|--------|
| 12-07 | 74 | 18 | 24% |
| 12-08 | 81 | 30 | 37% |

通道 B 每天只有 15 个名额，排 80 条注定 60 多条跑不到，次日静默作废，
收盘还得 confess 一次「51 条没跑成」。计划要落在产能里，取舍留给排期那一刻。
"""

from datetime import datetime, timedelta

from agent.main import AgentMain
from tests.helpers import SH


def _boss(conn, cap=15, when=None):
    from types import SimpleNamespace
    from core.config import load_config
    from pathlib import Path

    cfg = load_config(Path("config"))
    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(
        conn=conn,
        cfg=SimpleNamespace(agent=SimpleNamespace(channel_b_daily_cap=cap)),
    )
    b.clock = _Clock(when or datetime(2026, 12, 8, 10, 0, tzinfo=SH))
    return b


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


def _queue(conn, n, day="2026-12-08"):
    for i in range(n):
        conn.execute(
            "INSERT INTO agent_schedule(created_at, due_at, market, note, status)"
            " VALUES (?,?,?,?,'pending')",
            (f"{day}T09:00:00+08:00", f"{day}T10:{i:02d}:00+08:00", "cn_main", "回访"))
    conn.commit()


def test_alarm_room_refused_at_cap(conn):
    """排队已经等于日上限时，不再排新的。"""
    _queue(conn, 15)
    b = _boss(conn, cap=15)
    assert b._alarm_room(datetime(2026, 12, 8, 10, 30, tzinfo=SH)) is False


def test_alarm_room_allows_below_cap(conn):
    _queue(conn, 14)
    b = _boss(conn, cap=15)
    assert b._alarm_room(datetime(2026, 12, 8, 10, 30, tzinfo=SH)) is True


def test_alarm_room_counts_per_day(conn):
    """今天的队列满了，不该挡住明天要排的回访。"""
    _queue(conn, 15, day="2026-12-08")
    b = _boss(conn, cap=15)
    assert b._alarm_room(datetime(2026, 12, 9, 9, 30, tzinfo=SH)) is True


def test_refusal_is_recorded(conn):
    """排不下要留痕，否则"回访怎么变少了"没有任何依据。"""
    _queue(conn, 15)
    b = _boss(conn)
    b._note_schedule_refused()
    b._note_schedule_refused()
    row = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.schedule.refused.20261208'").fetchone()
    assert int(row[0]) == 2


# ---- 接线：`_run` 必须真的走「排不下就拒绝」这条分支（v0.2.227，评审）---------
#
# 原来只测 `_alarm_room` 这个 helper，把 `main.py` 里 `if self._alarm_room(due)`
# 的接线删掉仍全绿——而用户真正依赖的正是那条接线（模型承诺的回访要么排上、
# 要么留下被拒的痕迹）。


def _stub_turn(monkeypatch, decision):
    from types import SimpleNamespace

    async def _fake_run(trigger, deps):
        return SimpleNamespace(decision=decision,
                               grounded=SimpleNamespace(text=decision.body or ""), why="")

    monkeypatch.setattr("agent.main.run_with_deadline", _fake_run)
    monkeypatch.setattr("agent.main.journal_record", lambda *a, **k: 1)


def _decision():
    from agent.decision import TurnDecision

    return TurnDecision(kind="speak", speak=True, level="P2", body="稍后回访",
                        schedule_next=30, schedule_note="回访")


async def test_run_refuses_schedule_when_queue_is_full(conn, monkeypatch):
    """队列满时跑一轮带 schedule_next 的回合：不写 agent_schedule，refused+1。"""
    _queue(conn, 15)
    b = _boss(conn, cap=15)
    b.deps.pusher = None
    b.deps.cfg.enabled_markets = lambda: ["cn_main"]
    _stub_turn(monkeypatch, _decision())

    await b._run(b._trigger("alarm", rounds=1, deadline=10))

    assert conn.execute("SELECT count(*) FROM agent_schedule").fetchone()[0] == 15, \
        "队列已满仍排了新回访——排期又超过产能"
    row = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.schedule.refused.20261208'").fetchone()
    assert row is not None and int(row[0]) == 1, "排期被拒却没有留痕"


async def test_run_schedules_when_there_is_room(conn, monkeypatch):
    """对照：队列有空位时正常排上，且不写被拒计数。"""
    _queue(conn, 1)
    b = _boss(conn, cap=15)
    b.deps.pusher = None
    b.deps.cfg.enabled_markets = lambda: ["cn_main"]
    _stub_turn(monkeypatch, _decision())

    await b._run(b._trigger("alarm", rounds=1, deadline=10))

    assert conn.execute("SELECT count(*) FROM agent_schedule").fetchone()[0] == 2, \
        "队列有空位却没排上回访"
    assert conn.execute(
        "SELECT 1 FROM job_state WHERE name='agent.schedule.refused.20261208'").fetchone() is None
