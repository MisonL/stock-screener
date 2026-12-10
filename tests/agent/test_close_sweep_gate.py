"""**非交易日不许跑收盘收尾**（v0.2.180，生产审查）。

判据原来只有 `now.hour >= 15`，于是周六周日也在跑 `close_sweep()` 并写下
`agent_close.<日>`——生产里 20261121/22/28/29 四个周末日全有标记。
`eod` 那边自己是按交易日跳过的，这里漏了。周末白烧预算，而且一旦模型
真的开口就会往非交易日推分析。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from agent.main import AgentMain
from tests.helpers import SH


def _boss(conn):
    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(conn=conn)
    return b


def test_weekend_is_not_a_trading_day(conn):
    """2026-11-27（周五）必须判成交易日，2026-11-28（周六）判成非交易日。

    ⚠️ v0.2.227 评审：原来只断言周六是 False，而空库下 `TradingCalendar`
    恒 False——把 `_is_trading_day` 改成 `return False` 也照样绿。必须先 seed
    一个真交易日，让正例把"恒 False"挡在门外。
    """
    with conn:
        conn.execute(
            "INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
            " VALUES ('sh000300', 20261127, 3000, 3000, 3000, 3000, 0, 0, 't')")
    b = _boss(conn)
    assert b._is_trading_day(datetime(2026, 11, 27, 16, 0, tzinfo=SH)) is True, \
        "真交易日被判成休市：收盘清扫永远不跑"
    assert b._is_trading_day(datetime(2026, 11, 28, 16, 0, tzinfo=SH)) is False, \
        "周六被判成交易日：周末白烧预算并写 agent_close.<非交易日>"


def test_unreadable_calendar_fails_closed(conn):
    """日历读不到时，**当作不是交易日**：宁可少跑一次，也不要周末白烧。"""
    b = _boss(conn)
    b.deps.conn = None                      # 一访问就炸
    assert b._is_trading_day(datetime(2026, 11, 27, 16, 0, tzinfo=SH)) is False


def test_source_has_the_gate():
    """**结构化守卫**：调用 `close_sweep` 的那个 `if` 必须同时检查交易日。

    v0.2.222 起这段从 `run()` 挪进了 `_maybe_close_sweep()`（通道 B 满时
    主循环一直"醒着"，睡着的分支永远轮不到）。守卫跟着挪，判据不变：
    这些分支的条件里必须出现过 `_is_trading_day`。

    这里不跑死循环，改用 AST 精确断言——比字符串包含可靠：把调用注释掉、
    改名都会让它红。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/main.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              and n.name == "_maybe_close_sweep")
    body = ast.unparse(fn)
    assert "close_sweep" in body, "_maybe_close_sweep() 没有调用 close_sweep"
    # 交易日闸现在写成**前置 return**（`if ... _is_trading_day ... return`），
    # 不再是包裹 close_sweep 的外层 if，所以按"函数里有没有这个判据"来看。
    guards = [n for n in ast.walk(fn)
              if isinstance(n, ast.If) and "_is_trading_day" in ast.unparse(n.test)]
    assert guards, (
        "收盘收尾没有交易日闸：周末会白烧预算并写 agent_close.<非交易日>")

    # 而且这两条路径都要真的调到它（否则守卫存在但没人经过）
    for name in ("run", "_once"):
        caller = next(n for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
        assert "_maybe_close_sweep" in ast.unparse(caller), f"{name}() 没有调用收盘清扫"
