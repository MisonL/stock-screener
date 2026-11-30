"""**上游修正了价格，`daily_bars_adj` 必须跟着重写**（v0.2.186，审查发现）。

原实现：`targets = [d for d in dates if d not in existing]`——只要 adj 里有这一行
就跳过。于是"日期集合没变、但某天收盘价被上游修正"永远不重写；更糟的是紧接着
指纹被 upsert 成新值，下一次**连重建都不会触发**，永久锁死。

生产实测这种不一致有 300 行（`abs(adj.close - raw.close*factor) > 0.005`），
最差一条差 17.49，且出现 `factor=1.0` 却 `adj != raw` 的自相矛盾。
"""

from core.adjust import rebuild_adj
from core.db import connect, migrate


def _conn(tmp_path):
    c = connect(tmp_path / "c.db")
    migrate(c)
    return c


def _bar(c, code, date, close, volume=1000):
    c.execute(
        "INSERT OR REPLACE INTO daily_bars(code, date, open, high, low, close, volume,"
        " amount, source) VALUES (?,?,?,?,?,?,?,?,'test')",
        (code, date, close, close, close, close, volume, close * volume))


def test_corrected_close_is_rewritten(tmp_path):
    c = _conn(tmp_path)
    with c:
        _bar(c, "sh600000", 20261125, 10.0)
        _bar(c, "sh600000", 20261126, 10.5)
    rebuild_adj(c, "sh600000")
    before = c.execute("SELECT close FROM daily_bars_adj WHERE code='sh600000' AND date=20261125").fetchone()[0]
    assert before == 10.0

    # 上游把 11-25 的收盘价修正为 12.0（日期集合完全不变）
    with c:
        _bar(c, "sh600000", 20261125, 12.0)
    changed = rebuild_adj(c, "sh600000")
    after = c.execute("SELECT close FROM daily_bars_adj WHERE code='sh600000' AND date=20261125").fetchone()[0]
    assert after == 12.0, "价格被修正后 adj 没有重写——缺口补拉/回填修正会永久失效"
    assert changed == 1, f"只该重写被修正的那一行，实际重写 {changed} 行"


def test_unchanged_data_rewrites_nothing(tmp_path):
    """数据没变时必须零写入：否则每天全量重写 8 百万行。"""
    c = _conn(tmp_path)
    with c:
        _bar(c, "sh600000", 20261125, 10.0)
        _bar(c, "sh600000", 20261126, 10.5)
    rebuild_adj(c, "sh600000")
    assert rebuild_adj(c, "sh600000") == 0


def test_missing_row_is_added(tmp_path):
    """缺行仍要补（原有的增量语义不能丢）。"""
    c = _conn(tmp_path)
    with c:
        _bar(c, "sh600000", 20261125, 10.0)
        _bar(c, "sh600000", 20261126, 10.5)
    rebuild_adj(c, "sh600000")
    with c:
        c.execute("DELETE FROM daily_bars_adj WHERE code='sh600000' AND date=20261126")
    assert rebuild_adj(c, "sh600000") == 1
    assert c.execute(
        "SELECT count(*) FROM daily_bars_adj WHERE code='sh600000'").fetchone()[0] == 2


def test_corrected_volume_is_rewritten(tmp_path):
    """成交量同样要被修正（缩量/补量会改写量比指标）。"""
    c = _conn(tmp_path)
    with c:
        _bar(c, "sh600000", 20261125, 10.0, volume=1000)
    rebuild_adj(c, "sh600000")
    with c:
        _bar(c, "sh600000", 20261125, 10.0, volume=9999)
    assert rebuild_adj(c, "sh600000") == 1
