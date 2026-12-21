"""抓取宇宙的唯一定义：哪些代码值得每天向上游要一次快照。

`stock_meta` 只增不减（唯一的写入点是 `jobs/backfill.py::_upsert_meta`，
它只会 INSERT），所以退市股会永远留在表里。EOD 与盘中市场快照原本都按
`SELECT code FROM stock_meta` 全表发请求，生产实测（2026-12-11）
`sz002731 萃华退` 最后一根 bar 停在 2026-11-12，仍每天占一个请求、
每天记一条 `snapshot_eod empty`——日积月累就是一串永远填不上的空抓。

**为什么用「最近有没有 bar」而不是名字里带「退」**：名字只有回填时才更新
（生产这行的 `updated_at` 停在 2026-11-10），会一直陈旧；而「有成交」是每天
都会重验的事实。

**为什么还要看 `fetch_log`**：只按「最近没有 bar」判，会把「上游连续抓取失败
（error）」的票也当成死票排除掉——那正好让一次数据故障变成永久丢数据。
只有上游明确答过「没有这只票的行情」（`snapshot_eod empty`）才排除；
从没抓过（新股）或抓取失败（error/stale）的一律留着。

**为什么停牌中的票必须留着**：它被排除后就再也不会有 bar，复牌那天没人抓，
等于永久丢失。停牌区间的判据是 `suspension_calendar.end_date IS NULL`，
由 `jobs/main.py::actions_refresh_job` 每 2 分钟刷新，长期停牌的票
（生产实测 sh688496 自 2026-09-11）都带着未闭合区间，因此不会被误排。
"""
from __future__ import annotations

#: 连续这么多交易日没有 bar、且不在停牌区间里 → 视为已退市/死票。
#: 生产口径（2026-12-13 实库核对）：20 个交易日只排除 `萃华退` 一只；
#: 窗口再短就要靠停牌日历兜住那些「停牌但日历还没记上」的票，风险不划算。
KEEP_TRADING_DAYS = 20

#: 保留下来的比例低于这个数，就认定是日历/数据出了问题，而不是市场真的空了。
#: 误排一只正常交易的票 = 那天的 bar 永久缺失，比多抓一只死票贵得多。
FALLBACK_RATIO = 0.9

#: 但小库（首次回填、测试）里排除 1/2 只是正常现象，不能按比例兜底。
#: 只有「一次排除超过这么多只**且**超过 10%」才算异常。
FALLBACK_MIN_DROP = 10

#: 交易日历的权威来源（spec §6.4）
_CALENDAR_CODE = "sh000300"


def _all_codes(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT code FROM stock_meta ORDER BY code")]


def _floor_day(conn, keep_days: int) -> int | None:
    """第 `keep_days` 近的交易日；日历不满那么多天时返回 `None`。"""
    row = conn.execute(
        "SELECT date FROM daily_bars WHERE code = ? ORDER BY date DESC LIMIT 1 OFFSET ?",
        (_CALENDAR_CODE, keep_days - 1)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def active_codes(conn, keep_days: int = KEEP_TRADING_DAYS) -> list[str]:
    """抓取宇宙：近期有成交、仍在停牌、或从未回填过 bar 的代码。"""
    everything = _all_codes(conn)
    if not everything:
        return []
    floor = _floor_day(conn, keep_days)
    if floor is None:
        return everything                    # 新库/回填中：没有可信的窗口基准
    rows = conn.execute(
        "SELECT sm.code FROM stock_meta sm"
        " WHERE NOT EXISTS (SELECT 1 FROM daily_bars b WHERE b.code = sm.code)"
        "    OR EXISTS (SELECT 1 FROM daily_bars b"
        "               WHERE b.code = sm.code AND b.date >= ?)"
        "    OR EXISTS (SELECT 1 FROM suspension_calendar s"
        "               WHERE s.code = sm.code AND s.end_date IS NULL)"
        "    OR NOT EXISTS (SELECT 1 FROM fetch_log f"
        "                  WHERE f.code = sm.code AND f.purpose = 'snapshot_eod'"
        "                    AND f.status = 'empty')"
        " ORDER BY sm.code", (floor,)).fetchall()
    out = [r[0] for r in rows]
    if len(everything) - len(out) > FALLBACK_MIN_DROP and len(out) < len(everything) * FALLBACK_RATIO:
        return everything
    return out
