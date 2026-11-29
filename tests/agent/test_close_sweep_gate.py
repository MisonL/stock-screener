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
    """2026-11-28 是周六，必须判成非交易日。"""
    b = _boss(conn)
    assert b._is_trading_day(datetime(2026, 11, 28, 16, 0, tzinfo=SH)) is False


def test_unreadable_calendar_fails_closed(conn):
    """日历读不到时，**当作不是交易日**：宁可少跑一次，也不要周末白烧。"""
    b = _boss(conn)
    b.deps.conn = None                      # 一访问就炸
    assert b._is_trading_day(datetime(2026, 11, 27, 16, 0, tzinfo=SH)) is False


def test_source_has_the_gate():
    """**结构化守卫**：`run()` 里调用 `close_sweep` 的那个 `if` 必须同时
    检查交易日。

    这里不跑 `run()`（死循环），改用 AST 精确断言条件里出现过
    `_is_trading_day`——比字符串包含可靠：把调用注释掉、改名、或者把
    `and` 换成 `or` 之外的删改都会让它红。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/main.py").read_text(encoding="utf-8"))
    run = next(n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "run")
    # `close_sweep` 在**内层** if 里，交易日闸在外层——所以要看"包含 close_sweep
    # 的那段代码"整体，而不是只看最内层的 test（第一版就是这么写错的）。
    containing = [
        n for n in ast.walk(run)
        if isinstance(n, ast.If) and "close_sweep" in ast.unparse(n)
    ]
    assert containing, "run() 里找不到 close_sweep 的分支"
    assert any("_is_trading_day" in ast.unparse(n.test) for n in containing), (
        "收盘收尾没有交易日闸：周末会白烧预算并写 agent_close.<非交易日>")
