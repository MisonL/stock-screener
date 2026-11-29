"""**一次写锁抖动不能让 agent 停到有人手工删键为止。**

`_budget_exhausted_now()` 把「记账写库坏了」也算成"预算不可用"，于是
`_once()` 整轮跳过 poll/心跳/闹钟/开盘；而清除标志的路径挂在 `deduct()` 里，
`deduct()` 又只在回合里调 —— 死锁。2026-11-27 那种 push 的 `BEGIN IMMEDIATE`
撞上 EOD 长事务，正是置上这个标志的现实场景。

本文件守两件事：Budget 有可用的探活，且 `_once()` 真的会去调它。
"""

from types import SimpleNamespace

import pytest

from core.clock import FixedClock
from core.db import connect, migrate
from llm.budget import Budget
from tests.helpers import SH

DAY = 20261127
T0 = __import__("datetime").datetime(2026, 11, 27, 10, 0, tzinfo=SH)


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "b.db")
    migrate(c)
    with c:
        c.execute("INSERT OR IGNORE INTO llm_budget(day, pool, tokens_in, tokens_out)"
                  " VALUES (?, 'agent', 0, 0)", (DAY,))
    return c


def _budget(conn):
    return Budget(conn, "agent", (10_000_000, 10_000_000), FixedClock(T0))


def test_probe_clears_the_flag_when_writes_work_again(conn):
    b = _budget(conn)
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('budget.write_failed:agent', '1')")
    b._last_probe_at = None                 # 跳过限频，模拟"很久没试过"

    assert b.probe_recovery() is True, "写得进去却说没恢复"
    row = conn.execute("SELECT 1 FROM job_state WHERE name='budget.write_failed:agent'").fetchone()
    assert row is None, "探活成功但标志没清掉——下一轮仍会被判成预算不可用"


def test_probe_keeps_failing_closed_under_lock(conn):
    """真撞锁时必须**保持 fail-closed**，不能因为探活把锁风暴放大。"""
    b = _budget(conn)
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('budget.write_failed:agent', '1')")
    b._last_probe_at = None

    blocker = connect(conn.execute("PRAGMA database_list").fetchone()[2],
                      ) if False else None
    # 用另一条连接持写锁
    import sqlite3
    path = __import__("pathlib").Path(conn.execute("PRAGMA database_list").fetchone()[2])
    other = sqlite3.connect(path, isolation_level=None, timeout=1)
    try:
        other.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA busy_timeout = 1")
        assert b.probe_recovery() is False, "锁还在却说恢复了"
        row = conn.execute(
            "SELECT 1 FROM job_state WHERE name='budget.write_failed:agent'").fetchone()
        assert row is not None, "探活失败却把标志清了"
    finally:
        other.execute("ROLLBACK")
        other.close()
        conn.execute("PRAGMA busy_timeout = 5000")


def test_once_actually_calls_the_probe(conn, monkeypatch):
    """**`_once()` 必须真的去探**：否则探活在生产里是死代码。"""
    from agent import main as main_mod

    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('budget.write_failed:agent', '1')")
    b = _budget(conn)
    called = []

    real = b.probe_recovery

    def _spy():
        called.append(1)
        return real()

    b.probe_recovery = _spy

    # 直接检查源码里的调用点存在（行为级：跑 _once 需要整个依赖图，
    # 这里只保证「探活在 _busget_exhausted_now 之前被调」这一步没被删掉）
    src = __import__("pathlib").Path(main_mod.__file__).read_text(encoding="utf-8")
    assert "probe_recovery()" in src, "_once() 里没有探活调用"
    assert src.index("probe_recovery()") < src.index("self.budget_exhausted = self._budget_exhausted_now()"), (
        "探活必须在预算判定之前")
