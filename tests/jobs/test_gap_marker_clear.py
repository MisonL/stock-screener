"""**缺口标记补上之后必须被清掉**（v0.2.182，盘中实测）。

生产现场：`sz002122` / `sz002872` / `sh603595` 的 `daily_bars` 都已经补到
20261127，`gap_pending` 里的标记却躺了 7 天、`attempts` 恒为 0。

根因：`_clear_gap` 只挂在 `if gapped:`（本遍**刚**补上 T-1）里面。标记一旦
建立，只有"下次恰好又缺 T-1"才可能被清——而那时 `_defer_gap` 走 UPDATE
分支返回 False，`gapped` 仍为 False。所以 marker **只增不减**。

后果不只是脏数据：今天 16:00 的 cleanup 会以"最老 7 天"推一条假
`gap_backlog`，让运维去跑一次根本没必要的 backfill。
"""

from core.db import connect, migrate


def _conn(tmp_path):
    c = connect(tmp_path / "c.db")
    migrate(c)
    return c


def _bar(c, code, date):
    c.execute("INSERT OR REPLACE INTO daily_bars(code, date, open, high, low, close,"
              " volume, amount, source) VALUES (?,?,1,1,1,1,1,1,'test')", (code, date))


def test_gap_repaired_when_bar_exists_on_missing_through(tmp_path):
    from jobs.eod import _gap_repaired

    c = _conn(tmp_path)
    with c:
        c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                  " VALUES ('sh600519', 20261120, '2026-11-23T15:05:00+08:00', 0)")
        _bar(c, "sh600519", 20261120)
    assert _gap_repaired(c, "sh600519") is True


def test_gap_not_repaired_when_bar_still_missing(tmp_path):
    """真缺口：不许清，还要继续留着让 backfill 补。"""
    from jobs.eod import _gap_repaired

    c = _conn(tmp_path)
    with c:
        c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                  " VALUES ('sh600519', 20261120, '2026-11-23T15:05:00+08:00', 0)")
    assert _gap_repaired(c, "sh600519") is False


def test_no_marker_is_not_repaired(tmp_path):
    from jobs.eod import _gap_repaired

    c = _conn(tmp_path)
    assert _gap_repaired(c, "sh600519") is False


def test_suspended_day_counts_as_repaired(tmp_path):
    """停牌日本来就不该有 bar —— 与 `_clear_gap` 的判据保持一致。"""
    from jobs.eod import _gap_repaired

    c = _conn(tmp_path)
    with c:
        c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                  " VALUES ('sh600519', 20261120, '2026-11-23T15:05:00+08:00', 0)")
        c.execute("INSERT INTO suspension_calendar(code, start_date, end_date)"
                  " VALUES ('sh600519', 20261115, 20261125)")
    assert _gap_repaired(c, "sh600519") is True


def test_source_calls_the_sweep_inside_eod_loop():
    """**结构化守卫**：`run_eod` 里必须真的调用 `_gap_repaired`。

    只测 `_gap_repaired` 本身不够——这个 bug 的形态正是"函数写得对、
    但没人按对的方式调用它"。用 AST 确认调用点存在且在 `run_eod` 内。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("jobs/eod.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_eod")
    called = {ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)}
    assert "_gap_repaired" in called, (
        "run_eod 没有调用 _gap_repaired：补好的缺口标记会永远留着，"
        "最终触发假的 gap_backlog 告警")
