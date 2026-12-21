"""**交易日历过期不会报错，只会静默跑错**（v0.2.170）。

`is_trading_day()` 的判据是「周一至周五 且 不在 `builtin_holidays` 里」，
而内置表只填到 2027 年（依据国办发明电〔2025〕7号 / 〔2026〕10号）。
2028 年起，元旦/春节这些**落在工作日里的假**会被当成正常交易日：
开盘扫描、EOD、agent 回合照跑，推出来的是空转，日志里一个字都不提。

本文件守两件事：边界提醒真的会响；没到期时**不能**乱响（否则又变成噪音，
运维会把 warning 忽略掉）。
"""

from datetime import datetime

from core.clock import CALENDAR_LAST_HOLIDAY, calendar_stale_reason
from tests.helpers import SH


def _d(y, m, d):
    return datetime(y, m, d, 10, 0, tzinfo=SH)


def test_calendar_last_holiday_is_2027():
    assert CALENDAR_LAST_HOLIDAY == 20271007, (
        f"内置表覆盖到 {CALENDAR_LAST_HOLIDAY}，新增年度后记得同步本条断言")


def test_no_warning_when_calendar_is_fresh():
    assert calendar_stale_reason(_d(2026, 11, 29)) is None, "2026 年不该报过期"


def test_warning_starts_in_2027_h2():
    reason = calendar_stale_reason(_d(2027, 8, 2))
    assert reason and "2027" in reason, f"临近边界该提醒，实际：{reason}"


def test_expired_calendar_says_holidays_will_be_mistaken():
    reason = calendar_stale_reason(_d(2028, 1, 3))
    assert reason, "已经过期却什么都没说"
    assert "2028" in reason or "超出" in reason, f"没讲清楚哪天开始错：{reason}"
    assert "交易日" in reason, f"没说清后果：{reason}"
