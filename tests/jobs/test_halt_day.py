"""**上游根本没有那天的 bar 时，不该无限重试**（v0.2.183，生产实测）。

生产 3 条 `gap_pending` 全都补不出来，实测上游 K 线里根本没有那一天：
- `sz002122` 缺 20261120
- `sz002872` 缺 20261123
- `sh603595` 缺 20261125

前后交易日都有 bar，独独差一天 —— 单日停牌。`backfill` 原来把它算成
"没补上"，于是 `gap_pending` 永远清不掉、每天白拉一次上游、
`gap_backlog` 每天报"最老 N 天"，运维去跑 backfill 又补不动。
"""

from types import SimpleNamespace

from jobs.backfill import _is_halt_day


def _bars(*dates):
    return [SimpleNamespace(date=d) for d in dates]


def test_single_missing_day_with_neighbors_is_a_halt():
    """前后都有 bar、中间独缺一天 → 停牌日。"""
    assert _is_halt_day(_bars(20261119, 20261123, 20261124), 20261120) is True


def test_present_day_is_not_a_halt():
    """那天有 bar → 不是停牌，走正常补成路径。"""
    assert _is_halt_day(_bars(20261119, 20261120, 20261123), 20261120) is False


def test_only_older_bars_is_not_a_halt():
    """**上游只回了更早的历史**（残缺/提前截断）→ 不能判成停牌。

    这是最危险的误判：整段未来日期都会被当成"停牌"写进
    `suspension_calendar`，策略会永久把这只票当停牌处理。
    """
    assert _is_halt_day(_bars(20261001, 20261002, 20261003), 20261120) is False


def test_only_newer_bars_is_not_a_halt():
    assert _is_halt_day(_bars(20261125, 20261126), 20261120) is False


def test_empty_bars_is_not_a_halt():
    assert _is_halt_day([], 20261120) is False


def test_unparsable_bars_fail_closed():
    """判不了就当"不是停牌"：宁可多留一次标记，也不许伪造停牌区间。"""
    assert _is_halt_day([SimpleNamespace(date="bad")], 20261120) is False
