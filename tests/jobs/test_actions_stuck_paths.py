"""**游标卡死兜底路径不能炸事务**（v0.2.198，codex 评审问的点）。

`_actions` 在"整批无响应"分支里会调 `_bump_stuck()` / `_clear_stuck()` /
`with conn:` 写游标，而这三个都各自 `with conn:`。**必须真跑一遍这条路径**
才能证明不会出现 `OperationalError: cannot start a transaction within a
transaction`——这个项目刚因为同样的坑炸过一次（除权告警先 INSERT 后调
`alert()`），不同的是那次异常被吞掉、告警静默丢失。
"""

import sqlite3
from pathlib import Path

import pytest

from jobs.eod import ACTIONS_MAX_REQUESTS, _bump_stuck, _clear_stuck


def test_bump_and_clear_are_sequential_transaction_safe(conn):
    """连续调用 `_bump_stuck` → `_clear_stuck` → INSERT 不应触发事务嵌套。"""
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('refresh_actions.next', 'sh600000')")
    try:
        n = _bump_stuck(conn, "sh600000")
        assert n == 1
        _clear_stuck(conn, "sh600000")
        with conn:
            conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                         " VALUES ('refresh_actions.next', 'sh600000')")
    except sqlite3.OperationalError as exc:            # pragma: no cover
        pytest.fail(f"事务嵌套：{exc}")


def test_total_outage_branch_does_not_touch_the_cursor():
    """整批无响应时**游标一个字节都不动**（v0.2.198 评审后改）。

    原来加过"连续 10 轮无响应就绕回开头"，评审指出：能走到这里说明上游整体
    无响应，那是瞬时故障，绕回会丢掉已推进的位置，还白花约 560 次请求
    （一整圈 140 轮 × 4 请求）。真正的死锁是"答了空"那条路径，
    由 `answered` 覆盖集解决，不需要这层兜底。
    """
    body = _actions_body()
    fail = body.split("if actions is None:")[1].split("with (lock")[0]
    assert "refresh_actions.next" not in fail, "无响应时改游标 = 把没确认的票静默跳过"
    assert "return None" in fail, "无响应必须报出去（调用方按天去重告警）"


def _actions_body() -> str:
    src = Path("jobs/main.py").read_text(encoding="utf-8")
    return src.split("def _suspensions")[0].split("def _actions(lock=None, now=None):")[1]


def test_batch_size_constant_still_bounds_one_round():
    """一轮只推进 `ACTIONS_MAX_REQUESTS * 10` 只，别把窗口拖长。"""
    assert ACTIONS_MAX_REQUESTS > 0
    src = Path("jobs/main.py").read_text(encoding="utf-8")
    assert "ACTIONS_MAX_REQUESTS * 10" in src
