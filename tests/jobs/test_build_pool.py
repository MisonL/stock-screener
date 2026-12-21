"""手工出池入口 `python -m jobs.build_pool`（v0.2.243）。

周末/节假日跑完限量回填后，`pool` 表永远是空的——生产出池只由 15:05 的 eod 与
进程重启两条路径触发，都受交易日门禁。没有手工入口，演示/截图/验收都卡在这里。
"""
from __future__ import annotations

import pytest

from core.db import connect, migrate
from jobs import build_pool


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "m.db"
    monkeypatch.setenv("SS_DB_PATH", str(path))
    conn = connect()
    migrate(conn)
    return conn


def test_empty_db_tells_you_to_backfill_first(db):
    assert build_pool.main([]) == 2


def test_defaults_to_the_latest_bar_date(db, monkeypatch):
    with db:
        db.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                   " VALUES ('sh600519', 20261211, 1,1,1,1,1,1, 'x'),"
                   "        ('sh600519', 20261214, 1,1,1,1,1,1, 'x')")

    seen = {}

    def fake_run(cfg, conn, clock, eod_report=None, dispatcher=None):
        seen["today"] = clock.today()
        return []

    monkeypatch.setattr("jobs.after_close.run", fake_run)
    assert build_pool.main([]) == 0
    assert seen["today"] == 20261214, "没取最新交易日"


def test_explicit_date_is_honoured(db, monkeypatch):
    with db:
        db.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                   " VALUES ('sh600519', 20261214, 1,1,1,1,1,1, 'x')")

    seen = {}

    def fake_run(cfg, conn, clock, eod_report=None, dispatcher=None):
        seen["today"] = clock.today()
        return []

    monkeypatch.setattr("jobs.after_close.run", fake_run)
    assert build_pool.main(["--date", "20261211"]) == 0
    assert seen["today"] == 20261211


def test_empty_pool_points_at_the_two_real_causes(db, monkeypatch, capsys):
    """池子为空时要说清为什么，而不是只打一行 0。"""
    from types import SimpleNamespace

    with db:
        db.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                   " VALUES ('sh600519', 20261214, 1,1,1,1,1,1, 'x')")

    monkeypatch.setattr("jobs.after_close.run", lambda *a, **k: [
        SimpleNamespace(market="cn_main", candidates=0, size=0, alerts=None)])
    assert build_pool.main([]) == 0
    out = capsys.readouterr().out
    assert "sh000300" in out and "265" in out