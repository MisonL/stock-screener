"""**送不出去的通知要补发**（v0.2.174）。

生产实测：`push_log` 里 28 条 `status='failed'` **永远不会被重试**，其中 17 条是
`disk_p1`/`disk_p2`（磁盘涨到 85% 那两天）、6 条是 `push_channel_down`。
也就是说最需要送达的那批告警，恰好一条都没到手机上。

关键分界：`suppressed`（日上限/去抖主动压制）**绝不能**补发，否则就是刷屏。
"""

from datetime import datetime, timedelta

import pytest

from core.clock import FixedClock
from core.db import connect, migrate
from notify.retry import retry_failed
from tests.helpers import SH

NOW = datetime(2026, 11, 29, 22, 0, tzinfo=SH)


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "p.db")
    migrate(c)
    return c


class _Ntfy:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def publish(self, m):
        if self.fail:
            raise RuntimeError("ntfy 挂了")
        self.sent.append((m.title, m.body))
        return "ntfy-1"


def _cfg():
    from core.config import load_config
    from pathlib import Path

    return load_config(Path("config"))


def _row(conn, *, kind="disk_p1", status="failed", ts=None, body="磁盘水位 85%", retries=0):
    with conn:
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, trade_date,"
            " status, retries) VALUES (?,?,?,?,1,?,?,?,?)",
            (ts or (NOW - timedelta(minutes=5)).isoformat(), kind, "P1",
             f"{kind}-{status}", body, 20261129, status, retries))


def test_failed_alert_is_resent(conn):
    _row(conn)
    ntfy = _Ntfy()

    out = retry_failed(conn, ntfy, _cfg(), FixedClock(NOW))

    assert out["recovered"] == 1
    assert ntfy.sent and "磁盘水位 85%" in ntfy.sent[0][1], ntfy.sent
    row = conn.execute("SELECT status, ntfy_id, retries FROM push_log").fetchone()
    assert row[0] == "accepted" and row[1] == "ntfy-1" and row[2] == 1


def test_suppressed_is_never_resent(conn):
    """**主动压制的绝不能再发**：日上限/去抖是为了防刷屏，补发就白做了。

    这里用**告警类**的 kind（`disk_p1`）：它同时在 `_ALERT_TITLE` 里，
    所以只有「状态过滤」能挡住它。若拿 `breakout` 来测，会因为 kind 不在白名单
    而被过滤——测试是绿的，但**没测到任何东西**（第一版就是这么写的）。
    """
    _row(conn, status="suppressed", kind="disk_p1", body="磁盘水位 85%")

    out = retry_failed(conn, _Ntfy(), _cfg(), FixedClock(NOW))

    assert out["tried"] == 0, "suppressed 被当成 failed 补发了"
    assert conn.execute("SELECT status FROM push_log").fetchone()[0] == "suppressed"


def test_retry_is_capped(conn):
    """对一条永远发不出去的消息不能死磕：`retries` 到顶就不再试。"""
    _row(conn, retries=3)
    out = retry_failed(conn, _Ntfy(), _cfg(), FixedClock(NOW), max_retries=3)
    assert out["tried"] == 0


def test_old_failures_are_not_resent(conn):
    """**只补最近一天**：更早的通知已经没有时效价值，半夜补发昨天的磁盘告警很怪。"""
    _row(conn, ts=(NOW - timedelta(days=3)).isoformat())
    out = retry_failed(conn, _Ntfy(), _cfg(), FixedClock(NOW), window_h=24)
    assert out["tried"] == 0


def test_publish_failure_keeps_it_retryable(conn):
    _row(conn)
    out = retry_failed(conn, _Ntfy(fail=True), _cfg(), FixedClock(NOW))

    assert out["recovered"] == 0 and out["still_failed"] == 1
    status, retries, err = conn.execute(
        "SELECT status, retries, error FROM push_log").fetchone()
    assert status == "failed", "发送失败却标成成功"
    assert retries == 1 and "ntfy 挂了" in (err or "")


def test_non_alert_kinds_are_left_alone(conn):
    """非告警类（突破/简报）没有可还原的标题，不动它们——避免发出畸形通知。"""
    _row(conn, kind="breakout", status="failed", body="某只票突破")
    out = retry_failed(conn, _Ntfy(), _cfg(), FixedClock(NOW))
    assert out["tried"] == 0


def test_bad_level_does_not_abort_the_batch(conn):
    """**单条脏数据不该让整批补发全灭**（v0.2.177）。

    `render_alert` 内部查 `_ALERT_PRIORITY = {"P0":5,"P1":4,"P2":3}`；遇到
    `P3`/空值会直接 KeyError，而这个调用原本**不在 try 里**——异常冒出
    `retry_failed`，被调度器兜住，于是同一批里本来能补发的也一起不发。
    """
    _row(conn, kind="disk_p1", body="第一条正常的")
    with conn:
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, trade_date,"
            " status, retries) VALUES (?,?,?,?,1,?,?,?,0)",
            ((NOW - timedelta(minutes=3)).isoformat(), "disk_p2", "P3",
             "bad-level", "第二条 level 是 P3", 20261129, "failed"))

    ntfy = _Ntfy()
    out = retry_failed(conn, ntfy, _cfg(), FixedClock(NOW))

    assert out["tried"] == 2, "脏 level 把整批截断了"
    assert out["recovered"] == 2, f"有能补发的没补出去：{out}"
