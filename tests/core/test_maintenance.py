"""维护模式必须有 TTL（v0.2.209）。

原来的 `maintenance.flag == '1'` 没有失效时间：置位后 jobs 与 watchdog 的
所有告警一律静默，忘清就是无限期 P0 失明。这里锁死四条行为。
"""

from datetime import datetime, timedelta, timezone

import pytest

import core.maintenance as m


class _Clock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now

    def today(self):
        return int(self._now.strftime("%Y%m%d"))

    def advance(self, **kw):
        self._now = self._now + timedelta(**kw)


NOW = datetime(2026, 12, 7, 10, 0, tzinfo=timezone(timedelta(hours=8)))


def test_flag_alone_gets_a_ttl(tmp_db):
    """老标记（没有 until）第一次被读到时补 6 小时 TTL，而不是无限期生效。"""
    tmp_db.execute("INSERT INTO job_state(name,value) VALUES('maintenance.flag','1')")
    tmp_db.commit()
    clock = _Clock(NOW)
    assert m.is_on(tmp_db, clock) is True
    row = tmp_db.execute(
        "SELECT value FROM job_state WHERE name='maintenance.until'").fetchone()
    assert row is not None, "没有补 TTL，等于仍然无限期静默"
    assert m._parse(row[0]) == NOW + timedelta(hours=m.DEFAULT_HOURS)


def test_expires_and_restores_alerts(tmp_db):
    """到点之后必须自动恢复，不能等人工清。"""
    clock = _Clock(NOW)
    m.set_on(tmp_db, clock, hours=1)
    assert m.is_on(tmp_db, clock) is True
    clock.advance(hours=1, minutes=1)
    assert m.is_on(tmp_db, clock) is False, "过期了还在静默"
    # 留痕：能回答"告警是什么时候恢复的"
    row = tmp_db.execute(
        "SELECT value FROM job_state WHERE name='maintenance.expired_at'").fetchone()
    assert row is not None


def test_clear_removes_until(tmp_db):
    clock = _Clock(NOW)
    m.set_on(tmp_db, clock, hours=3)
    m.clear(tmp_db, clock)
    assert m.is_on(tmp_db, clock) is False
    assert tmp_db.execute(
        "SELECT 1 FROM job_state WHERE name='maintenance.until'").fetchone() is None


def test_corrupt_until_does_not_mute_forever(tmp_db):
    """`until` 写坏了当"没有"，走兜底 TTL，**不能**因为解析失败就一直静默。"""
    tmp_db.execute("INSERT INTO job_state(name,value) VALUES('maintenance.flag','1')")
    tmp_db.execute("INSERT INTO job_state(name,value) VALUES('maintenance.until','不是时间')")
    tmp_db.commit()
    clock = _Clock(NOW)
    assert m.is_on(tmp_db, clock) is True
    clock.advance(hours=m.DEFAULT_HOURS + 1)
    assert m.is_on(tmp_db, clock) is False, "坏值让维护模式永久生效了"


def test_remaining_hours_reported(tmp_db):
    clock = _Clock(NOW)
    m.set_on(tmp_db, clock, hours=2)
    assert 1.9 < m.remaining_hours(tmp_db, clock) <= 2.0
    assert m.remaining_hours(tmp_db, _Clock(NOW - timedelta(days=1))) is not None
