"""节假日表可以外置到 `config/holidays.yaml`（v0.2.243）。

内置表只到 2027-10-07，而新一年的安排要等国务院办公厅公布。原来"补表"= 改代码 +
发版，运维没有一条不必发版的路径。现在合并读配置，重启即可生效。

为什么不做「开盘首轮快照为空 ⇒ 记休市」的自动探测（独立评审否决）：09:15-09:25
集合竞价本来就没有成交价，按空快照判休市有把真交易日整天停掉的风险。
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime

import pytest

from core import clock as clock_mod
from core.clock import TradingCalendar, calendar_stale_reason, holidays_all


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE daily_bars(code TEXT, date INTEGER)")
    c.execute("INSERT INTO daily_bars VALUES ('sh000300', 20261214)")
    c.commit()
    return c


@pytest.fixture
def holiday_file(tmp_path, monkeypatch):
    """把 `HOLIDAYS_FILE` 指到临时目录，并清掉 lru_cache。"""
    p = tmp_path / "holidays.yaml"

    def _use(text: str | None):
        if text is None:
            if p.exists():
                p.unlink()
        else:
            p.write_text(text, encoding="utf-8")
        clock_mod.extra_holidays.cache_clear()
        monkeypatch.setattr(clock_mod, "HOLIDAYS_FILE", p)

    _use(None)
    yield _use
    clock_mod.extra_holidays.cache_clear()


def _cal(conn):
    return TradingCalendar(conn, session=("09:30", "14:57"))


def test_extra_holiday_makes_a_late_weekday_closed(conn, holiday_file):
    """2028-01-03 是周一、超出末根 bar：没有配置时按交易日，配了之后按休市。"""
    assert _cal(conn).is_trading_day(20280103) is True

    holiday_file("holidays:\n  - 20280103\n")
    assert _cal(conn).is_trading_day(20280103) is False


def test_missing_file_falls_back_to_builtin(conn, holiday_file):
    assert holidays_all() == clock_mod.builtin_holidays
    assert _cal(conn).is_trading_day(20280103) is True


def test_broken_file_warns_and_falls_back(conn, holiday_file, caplog):
    holiday_file("holidays: [20280103\n")          # 未闭合
    with caplog.at_level("WARNING"):
        got = clock_mod.extra_holidays()
    assert got == frozenset()
    assert any("补充节假日按空处理" in r.getMessage() for r in caplog.records)
    assert _cal(conn).is_trading_day(20280103) is True


def test_non_date_entries_are_skipped(holiday_file):
    holiday_file("holidays:\n  - 20280103\n  - abc\n")
    assert clock_mod.extra_holidays() == frozenset({20280103})


def test_weekends_stay_closed_without_any_entry(conn, holiday_file):
    """2028-01-08 是周六：本来就不是交易日，配置里没写也一样。"""
    assert _cal(conn).is_trading_day(20280108) is False


def test_stale_reason_uses_the_merged_max(holiday_file):
    """配了 2028 的假之后，2028-01-03 不该再喊"表过期"。"""
    holiday_file("holidays:\n  - 20281229\n")
    assert calendar_stale_reason(datetime(2028, 1, 3, 9, 0)) is None

    holiday_file(None)
    reason = calendar_stale_reason(datetime(2028, 1, 3, 9, 0))
    assert reason is not None and "holidays.yaml" in reason, (
        "过期的提示要指向配置文件的修法，而不是让人等发版")


def test_warn_window_still_fires_near_the_edge(holiday_file):
    """2027-07-01 起进入提醒窗口，直到配上 2028 的日期。"""
    clock_mod.extra_holidays.cache_clear()
    reason = calendar_stale_reason(date(2027, 7, 2))
    assert reason is not None
    holiday_file("holidays:\n  - 20281229\n")
    assert calendar_stale_reason(date(2027, 7, 2)) is None