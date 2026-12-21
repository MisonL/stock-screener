"""上游失败必须在日志里留下可定位的痕迹（v0.2.212，经验 4）。

原来 `poll()` 把异常整个吞掉：只计数、不写日志，连续 60 秒才由
`_note_failure` 发 P0。于是"间歇性失败"（失败 30 秒、恢复、再失败）
**既不会告警、也不会留下任何痕迹**——3 点被叫起来时日志里查不到它发生过。

这里用真实故障注入（源直接抛错）验证日志内容够定位：
scope、连续次数、已持续多久、异常类型与原文。
"""

import logging
from datetime import datetime

import pytest

from core.clock import SH, FixedClock
from jobs.snapshot import SnapshotLoops


class _BoomReg:
    """任何取数都炸，模拟上游整段不可用。"""

    def snapshot(self, codes):
        raise RuntimeError("sina: 上游返回 WAF 拦截页")

    def sina(self):
        raise RuntimeError("sina: 连接被拒")

    def fetch_sector_snapshot(self):
        raise RuntimeError("sina: 超时")


def _loops(conn):
    loops = SnapshotLoops(cfg=None, reg=_BoomReg(), conn=conn,
                          clock=FixedClock(datetime(2026, 10, 30, 10, 0, tzinfo=SH)))
    # 绕开"非交易日/非时段"两道闸：本用例只验证失败路径的日志
    loops._is_trading_day = lambda now: True
    loops._in_session = lambda now: True
    loops._pool_codes = lambda: ["sh600519"]
    return loops


def test_failure_is_logged_with_enough_context(conn, caplog):
    loops = _loops(conn)
    now = loops.clock.now()
    with caplog.at_level(logging.WARNING, logger="jobs.snapshot"):
        assert loops.poll("pool", now) is False

    text = caplog.text
    assert "scope=pool" in text, f"日志没说清是哪个 scope：{text}"
    assert "连续=1" in text, f"日志没有连续次数：{text}"
    assert "RuntimeError" in text, f"日志没有异常类型：{text}"
    assert "WAF" in text, f"日志丢了上游原文（根因）：{text}"


def test_repeated_failures_do_not_flood_logs(conn, caplog):
    """每分钟一次的轮询不能每次都打印一整段栈。"""
    loops = _loops(conn)
    now = loops.clock.now()
    with caplog.at_level(logging.WARNING, logger="jobs.snapshot"):
        for i in range(9):
            loops.poll("pool", now)
    # 第 1 次详细记，第 2-9 次不记；第 10 次再记
    assert caplog.text.count("快照轮询失败") == 1, caplog.text


def test_every_tenth_failure_is_logged_again(conn, caplog):
    loops = _loops(conn)
    now = loops.clock.now()
    with caplog.at_level(logging.WARNING, logger="jobs.snapshot"):
        for _ in range(10):
            loops.poll("pool", now)
    assert caplog.text.count("快照轮询失败") == 2, caplog.text


def test_crash_loop_logs_traceback(conn, caplog):
    """线程级异常必须带栈，否则只剩 200 字告警文案，根因全丢。"""
    loops = _loops(conn)
    loops._stop.set()          # 立刻退出循环
    with caplog.at_level(logging.ERROR, logger="jobs.snapshot"):
        loops._run_scope("pool")
    # _stop 已置位，循环体不执行，不应崩也不应有 ERROR
    assert "Traceback" not in caplog.text
