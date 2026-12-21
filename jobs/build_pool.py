"""手工出池：不依赖 15:05 的 EOD 闸，也不推送。给 demo、截图、排障用。

为什么需要它：生产出池只由两条路径触发——15:05 的 `eod` 之后，或进程重启时的
`startup_recovery`，两者都受「今天是交易日」+「当日 bar 已定盘」双重门禁。
于是**周末或节假日跑完限量回填，`pool` 表永远是空的**：网页能开，池子 0 只，
拿它做演示/截图/验收都会卡在这里。

用法：

    python -m jobs.build_pool                 # 用库内最新交易日
    python -m jobs.build_pool --date 20261212 # 指定某一天

**只写本地库、不发推送、不打日志外的东西**。生产环境请走自动流程：手工出池会
和 `jobs` 抢写锁，只在明确知道自己在做什么时用（例如停掉 jobs 之后排障）。
"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from core.clock import SH
from core.config import load_config
from core.db import connect, migrate


class _FixedClock:
    """把 `as_of` 当成「今天」——`after_close.run` 只读 `clock.today()`。"""

    def __init__(self, ymd: int):
        self._d = datetime.strptime(str(ymd), "%Y%m%d").replace(tzinfo=SH)

    def today(self) -> int:
        return int(self._d.strftime("%Y%m%d"))

    def now(self):
        return self._d


def main(argv: list[str] | None = None) -> int:
    from jobs.after_close import run

    ap = argparse.ArgumentParser(prog="python -m jobs.build_pool")
    ap.add_argument("--date", type=int,
                    help="出池基准日 YYYYMMDD；默认取 daily_bars 里最新的交易日")
    args = ap.parse_args(argv)

    cfg = load_config(Path("config"))
    conn = connect()
    migrate(conn)

    as_of = args.date
    if as_of is None:
        row = conn.execute("SELECT max(date) FROM daily_bars").fetchone()
        as_of = row[0] if row else None
    if not as_of:
        print("库内没有 daily_bars：先跑 python -m jobs.backfill", flush=True)
        return 2

    reports = run(cfg, conn, _FixedClock(as_of), eod_report=None, dispatcher=None)
    if not reports:
        print(f"as_of={as_of} 没有出池（enabled_markets 为空？）", flush=True)
        return 0
    for r in reports:
        print(f"{r.market} as_of={as_of} candidates={r.candidates} size={r.size} "
              f"alerts={r.alerts or '-'}", flush=True)
        if r.size == 0:
            # 空池最常见的两个原因：回填没带指数（交易日历为空），或者 bar 不够 265 根
            print("  WARN 池子为空：确认回填带上了 sh000300，且每只票至少有 265 根日线",
                  flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())