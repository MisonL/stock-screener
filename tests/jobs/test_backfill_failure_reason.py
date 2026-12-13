"""补拉失败必须留下原因。

生产实测近 14 天有 4 条 `gap_backfill error`（sz300366 / sz000698 / sh600180 /
bj920023），但 `fetch_log` 只有 `(code,purpose,n,status,ts)` 五列、没有原因列，
而 `jobs/backfill.py::_fetch` 把异常吞掉直接 `return None` —— 日志里也查不出
到底是超时、403 还是主机被禁。第二天它们自己补上了，说明是可恢复故障，
可当时没人能判断该不该管。
"""
import logging

import pytest

from core.http import ForbiddenHost, UpstreamBlocked, UpstreamTimeout
from jobs.backfill import _fetch


class _Source:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def fetch_kline_daily(self, code, count=None, scope=None):
        self.calls += 1
        raise self.exc


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("jobs.backfill.time.sleep", lambda *_: None)


def _warnings(caplog):
    return " | ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)


def test_recoverable_failure_logs_code_and_exception(caplog):
    src = _Source(UpstreamTimeout("读超时"))
    with caplog.at_level(logging.WARNING, logger="backfill"):
        assert _fetch(src, "sz300366", 30) is None
    text = _warnings(caplog)
    assert "sz300366" in text, f"日志里没有代码，排障时对不上号：{text!r}"
    assert "UpstreamTimeout" in text, f"日志里没有异常类型：{text!r}"


def test_permanent_failure_logs_why_retries_were_skipped(caplog):
    """403/禁主机这类「不重试」的放弃更要说清原因，否则看起来像没跑。"""
    src = _Source(UpstreamBlocked("403"))
    with caplog.at_level(logging.WARNING, logger="backfill"):
        assert _fetch(src, "bj920023", 30) is None
    assert src.calls == 1
    text = _warnings(caplog)
    assert "bj920023" in text and "UpstreamBlocked" in text


def test_config_error_is_distinguishable_from_upstream(caplog):
    src = _Source(ForbiddenHost("主机不在白名单"))
    with caplog.at_level(logging.WARNING, logger="backfill"):
        assert _fetch(src, "sh600180", 30) is None
    assert "ForbiddenHost" in _warnings(caplog)
