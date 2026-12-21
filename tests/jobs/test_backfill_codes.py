"""限量回填必须带上指数，否则跑完池子是空的（v0.2.243）。

`TradingCalendar` 的交易日集合来自 `sh000300` 的 bar。`--limit` / `--codes-file`
两条路径原来都不补指数：`cal.days` 为空 → `is_trading_day()` 恒 False →
`jobs/snapshot.py` 的快照循环直接 return → `stock_stats.n_bars` 全 0 →
粗筛（`n_bars >= 265`）全灭 → **网页上一只票都没有**。

演示/首次体验走的正是这条限量路径，所以这不是边角问题。
"""
from __future__ import annotations

from types import SimpleNamespace

from jobs.backfill import INDICES, _select_codes


class _Sina:
    def __init__(self, universe):
        self.universe = universe
        self.calls = 0

    def fetch_universe(self):
        self.calls += 1
        return self.universe


def _u(n):
    return [(f"sh6{i:05d}", f"公司{i}") for i in range(n)]


def test_limit_keeps_indices_for_the_calendar():
    sina = _Sina(_u(10))
    codes, names = _select_codes(SimpleNamespace(codes_file=None, limit=4), sina)

    assert codes[:4] == ["sh600000", "sh600001", "sh600002", "sh600003"]
    assert "sh000300" in codes, "没有 sh000300，交易日历为空，池子一只都出不来"
    assert set(INDICES) <= set(codes), f"指数没带全：{codes}"
    assert names and names["sh600000"] == "公司0", "名字没带下去，会写成代码本身"


def test_codes_file_also_gets_the_calendar_index(tmp_path):
    f = tmp_path / "codes.txt"
    f.write_text("sh600519\nsz000001\n")
    sina = _Sina(_u(0))
    codes, names = _select_codes(SimpleNamespace(codes_file=f, limit=None), sina)

    assert codes[:2] == ["sh600519", "sz000001"]
    assert "sh000300" in codes
    assert names is None, "codes-file 没有名字来源，不要编"


def test_no_duplicate_indices(tmp_path):
    """文件里已经写了 sh000300 时不能再加一遍（会重复请求、重复计数）。"""
    f = tmp_path / "codes.txt"
    f.write_text("sh000300\nsh600519\n")
    codes, _ = _select_codes(SimpleNamespace(codes_file=f, limit=None), _Sina([]))
    assert codes.count("sh000300") == 1


def test_no_args_means_full_market_and_does_not_call_universe():
    """不带参数时交给 `backfill()` 自己拉 universe——这里不要多打一次上游。"""
    sina = _Sina(_u(3))
    codes, names = _select_codes(SimpleNamespace(codes_file=None, limit=None), sina)
    assert codes is None and names is None
    assert sina.calls == 0