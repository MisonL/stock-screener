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
