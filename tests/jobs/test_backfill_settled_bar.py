"""回填/缺口自愈**不能把"今天"这根还没定盘的 bar** 写进 `daily_bars`。

生产实测（2026-12-15 09:35）：`gap_heal` 补 `sz000972`，tencent 日线把**当天
盘中那根**一并带回来（收盘价 = 此刻价），`jobs/backfill.py::_write` 原样写入，
`daily_bars` 多了一行 `date=20261215`。

这行不只是脏数据：

1. 15:00 收盘补答的守门是 `SELECT 1 FROM daily_bars WHERE date = ? LIMIT 1`
   ——被这一行满足，补答在 EOD（15:05）之前就发车，正文里一只票都没有；
2. `jobs/eod.py` 的缺口补拉早就按 `b.date < today` 滤过（注释里写着
   「kline_daily 会带今天盘中那根」），`backfill` 漏了这层。

今天那根 bar 的**唯一权威来源是 EOD 的收盘快照**（`jobs/eod.py` 的
`snapshot_eod`），回填不碰。
"""
import jobs.backfill as backfill_mod
from jobs.backfill import backfill


def test_backfill_drops_the_unsettled_today_bar(tmp_env, monkeypatch):
    """假上游的最后一根 bar 就是"今天"（20261030）——它不能进 `daily_bars`。"""
    monkeypatch.setattr(backfill_mod, "_today_ymd", lambda: 20261030)

    rep = backfill(tmp_env.cfg, tmp_env.http, tmp_env.conn, codes=["sh600519"], count=10)

    assert tmp_env.conn.execute(
        "SELECT count(*) FROM daily_bars WHERE date = 20261030").fetchone()[0] == 0, \
        "把今天这根未定盘的 bar 写进了 daily_bars"
    assert tmp_env.conn.execute(
        "SELECT count(*) FROM daily_bars WHERE date < 20261030").fetchone()[0] == 9, \
        "历史 bar 少写了"
    assert rep.bars_written == 9


def test_backfill_keeps_history_when_today_is_not_in_the_payload(tmp_env, monkeypatch):
    """上游没带今天那根时，历史一根都不能少（别把过滤写过头）。"""
    monkeypatch.setattr(backfill_mod, "_today_ymd", lambda: 20991231)

    rep = backfill(tmp_env.cfg, tmp_env.http, tmp_env.conn, codes=["sh600519"], count=10)

    assert tmp_env.conn.execute("SELECT count(*) FROM daily_bars").fetchone()[0] == 10
    assert rep.bars_written == 10
