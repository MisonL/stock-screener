"""**EOD 撞写锁要自动重试**（v0.2.192，生产事故）。

2026-12-01 15:05：调度器的 EOD 抛 `database is locked`，整轮回滚，
当天没有 bar、没有 pool、没有选股池，告警发了却要人工重启容器补跑。

两道防线：独立连接（60s 超时）+ 退避重试（3 次）。
"""

import logging
import sqlite3

import pytest


class _Clock:
    def today(self):
        return 20261201


def _call(run_eod, cfg, reg, conn, clock, log):
    from jobs.main import _run_eod_with_retry

    return _run_eod_with_retry(run_eod, cfg, reg, conn, clock, log)


def test_success_on_first_try(conn, monkeypatch):
    monkeypatch.setattr("jobs.main.time.sleep", lambda _n: None)
    calls = []

    def ok(cfg, reg, c, clock):
        calls.append(c)
        return "report"

    report, failed = _call(ok, None, None, conn, _Clock(), logging.getLogger())
    assert report == "report" and failed is None
    assert len(calls) == 1
    # 必须用独立连接（busy_timeout 更大），不能直接用共享连接
    assert calls[0] is not conn, "又把共享连接传给 EOD 了"


def test_lock_conflict_is_retried(conn, monkeypatch):
    monkeypatch.setattr("jobs.main.time.sleep", lambda _n: None)
    attempts = []

    def flaky(cfg, reg, c, clock):
        attempts.append(1)
        if len(attempts) < 3:
            raise sqlite3.OperationalError("database is locked")
        return "report"

    report, failed = _call(flaky, None, None, conn, _Clock(), logging.getLogger())
    assert report == "report" and failed is None
    assert len(attempts) == 3


def test_non_lock_error_is_not_retried(conn, monkeypatch):
    monkeypatch.setattr("jobs.main.time.sleep", lambda _n: None)
    attempts = []

    def broken(cfg, reg, c, clock):
        attempts.append(1)
        raise ValueError("上游返回格式变了")

    report, failed = _call(broken, None, None, conn, _Clock(), logging.getLogger())
    assert report is None and isinstance(failed, ValueError)
    assert len(attempts) == 1, "逻辑错误不该重试"


def test_exhausted_retries_return_the_error(conn, monkeypatch):
    monkeypatch.setattr("jobs.main.time.sleep", lambda _n: None)
    attempts = []

    def always_locked(cfg, reg, c, clock):
        attempts.append(1)
        raise sqlite3.OperationalError("database is locked")

    report, failed = _call(always_locked, None, None, conn, _Clock(), logging.getLogger())
    assert report is None and failed is not None
    assert "locked" in str(failed)
    assert len(attempts) == 4         # 首次 + 3 次重试


def test_own_connection_has_longer_timeout(conn):
    """独立连接必须比共享连接的 5 秒长得多。"""
    from jobs.main import _own_connection

    own = _own_connection(conn)
    assert own.execute("PRAGMA busy_timeout").fetchone()[0] >= 60000
    own.close()


def test_eod_job_uses_the_retry_helper():
    """结构化守卫：调度路径必须走重试，不能裸调 run_eod。"""
    import pathlib

    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    assert "_run_eod_with_retry(run_eod, cfg, reg, conn, clock, log)" in src
