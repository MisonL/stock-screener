"""抓取宇宙：停牌/退市股票不能永远占着每日快照配额。

生产实测（2026-12-11）：`sz002731 萃华退` 最后一根 bar 停在 2026-11-12，
没有任何停牌记录，却仍留在 `stock_meta` 里——EOD 和盘中市场快照按全表发请求，
于是每天白花一次请求、每天记一条 `snapshot_eod empty`。
"""
from core.universe import active_codes


def _bars(conn, code, days):
    conn.executemany(
        "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source)"
        " VALUES (?,?,1,1,1,1,100,0,'backfill')",
        [(code, d) for d in days],
    )


def _calendar(conn, n=30, first=20260101):
    """`sh000300` 的交易日历（日期只要单调递增即可，判据只用到第 N 近的那天）。"""
    days = list(range(first, first + n))
    _bars(conn, "sh000300", days)
    conn.commit()
    return days


def _meta(conn, *codes):
    conn.executemany(
        "INSERT OR REPLACE INTO stock_meta(code,name,market,updated_at)"
        " VALUES (?,?,'cn_main','2026-01-01')",
        [(c, c) for c in codes],
    )
    conn.commit()


def _empty_log(conn, *codes, status="empty"):
    conn.executemany(
        "INSERT OR REPLACE INTO fetch_log(code,purpose,n,status,ts)"
        " VALUES (?, 'snapshot_eod', 0, ?, '2026-01-30T15:05:00+08:00')",
        [(c, status) for c in codes],
    )
    conn.commit()


def test_a_stock_that_stopped_trading_is_dropped(conn):
    days = _calendar(conn, n=30)                      # 第 20 近的交易日 = days[10]
    _meta(conn, "sh600001", "sh600002")
    _bars(conn, "sh600002", days[-3:])                # 正常交易
    _bars(conn, "sh600001", days[:2])                 # 早就不交易了（退市/死票）
    _empty_log(conn, "sh600001")                      # 上游明确答过"没有这只票的行情"
    conn.commit()
    assert active_codes(conn) == ["sh600002"]


def test_a_code_with_fetch_errors_is_kept(conn):
    """抓取失败 ≠ 退市：把 error 也排除掉，一次上游故障就变成永久丢数据。"""
    days = _calendar(conn, n=30)
    _meta(conn, "sh600001")
    _bars(conn, "sh600001", days[:2])
    _empty_log(conn, "sh600001", status="error")
    conn.commit()
    assert active_codes(conn) == ["sh600001"]


def test_a_code_never_fetched_is_kept(conn):
    days = _calendar(conn, n=30)
    _meta(conn, "sh600001")
    _bars(conn, "sh600001", days[:2])
    conn.commit()                                     # fetch_log 里没有它
    assert active_codes(conn) == ["sh600001"]


def test_an_open_suspension_keeps_the_code(conn):
    days = _calendar(conn, n=30)
    _meta(conn, "sh600001")
    _bars(conn, "sh600001", days[:2])
    conn.execute(
        "INSERT INTO suspension_calendar(code,start_date,end_date) VALUES (?,?,NULL)",
        ("sh600001", days[1]))
    conn.commit()
    assert active_codes(conn) == ["sh600001"], "停牌中的票必须继续抓：复牌那天要靠它拿到第一根 bar"


def test_a_recently_traded_code_is_kept(conn):
    days = _calendar(conn, n=30)
    _meta(conn, "sh600001")
    _bars(conn, "sh600001", [days[-1]])
    conn.commit()
    assert active_codes(conn) == ["sh600001"]


def test_a_code_with_no_bars_yet_is_kept(conn):
    """刚进 `stock_meta`、还没回填过的新代码必须抓，不能被当成死票。"""
    _calendar(conn, n=30)
    _meta(conn, "sh600999")
    conn.commit()
    assert active_codes(conn) == ["sh600999"]


def test_short_history_falls_back_to_everything(conn):
    """日历还不满 N 天（新库/回填中）时不能按 20 天窗口判死。"""
    _calendar(conn, n=5)
    _meta(conn, "sh600001", "sh600002")
    _bars(conn, "sh600001", [20260101])
    conn.commit()
    assert active_codes(conn) == ["sh600001", "sh600002"]


def test_mass_exclusion_falls_back_to_everything(conn):
    """一次排除超过 10 只且超过 10% 只可能是日历/数据出了问题，宁可全抓。"""
    days = _calendar(conn, n=30)
    codes = [f"sh6{i:05d}" for i in range(100)]
    _meta(conn, *codes)
    for code in codes[:60]:                           # 60/100 会被排除 → 触发兜底
        _bars(conn, code, [days[0]])
    _empty_log(conn, *codes[:60])
    conn.commit()
    assert len(active_codes(conn)) == 100
