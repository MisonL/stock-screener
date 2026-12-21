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


def test_maybe_probe_budget_clears_the_flag(conn):
    """**行为级**：记账标志在 → 调一次 → 标志真的被清掉。

    这条用例的前身是"在源码里 grep `probe_recovery()` 这个字符串"——名字写着
    "`_once()` 必须真的去探"，实际一次都没调用 `_once()`。注释掉真调用、
    包进永不执行的 lambda、给调用改名，三种"探活彻底失效"的改法全绿。
    """
    from types import SimpleNamespace

    from agent.main import AgentMain

    b = _budget(conn)
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('budget.write_failed:agent', '1')")
    b._last_probe_at = None                 # 跳过限频（生产里由 _mark_write_failed 置位）

    m = AgentMain.__new__(AgentMain)
    m.deps = SimpleNamespace(conn=conn, budget=b)

    assert m._maybe_probe_budget() is True, "记账不可用时没有去探活"
    assert conn.execute("SELECT 1 FROM job_state WHERE name='budget.write_failed:agent'"
                        ).fetchone() is None, "探过活了，标志却没被清掉"


def test_maybe_probe_budget_is_noop_when_healthy(conn):
    """没坏就不该探：每轮都写一次库等于白撞锁。"""
    from types import SimpleNamespace

    from agent.main import AgentMain

    b = _budget(conn)
    called = []
    real = b.probe_recovery
    b.probe_recovery = lambda: (called.append(1), real())[1]

    m = AgentMain.__new__(AgentMain)
    m.deps = SimpleNamespace(conn=conn, budget=b)

    assert m._maybe_probe_budget() is False
    assert called == [], "记账正常时不该探活"


def test_once_calls_the_probe_before_the_budget_gate():
    """**顺序守卫用 AST，不用字符串 index**：必须确认 `_once` 里真的有一句
    `self._maybe_probe_budget()` 的 Call 表达式，且排在 `_budget_exhausted_now()`
    之前。字符串比较在"调用被注释掉/改名"时会失效。
    """
    import ast
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    # `_once` 是 `async def`，AST 里是 AsyncFunctionDef——只认 FunctionDef 会漏
    once = next(n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name == "_once")

    def call_lines(node, attr):
        return [n.lineno for n in ast.walk(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == attr]

    probes = call_lines(once, "_maybe_probe_budget")
    gates = call_lines(once, "_budget_exhausted_now")
    assert probes, "_once() 里没有调用 _maybe_probe_budget()"
    assert min(probes) < min(gates), "探活必须在预算判定之前（否则又是死锁）"
