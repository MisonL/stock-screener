"""上游额度耗尽的 429 不能被本地额度关键词洗白。

生产实测 2026-12-18：09:20:05–09:47:27 共 23 个回合全是

    LLM 重试耗尽：重试 3 次仍失败: Error code: 429 - {'error': {
      'message': 'Daily usage limit exceeded: ... 已达额度上限 ...'}}

整整 27 分钟没有一次成功（期间 7 条开盘板块异动事件 gave_up），
但手机一条 `llm_down` P0 都没收到。原因：`api/watchdog.py::_NON_LLM_WHY`
用模糊子串 `"额度"` 屏蔽本地预算失败，把上游 429 的 "已达额度上限"
也一起屏蔽了。

这两件事的处理完全不同：本地额度用完是预期停止（watchdog 本来就会
因 `budget_exhausted` 静音）；上游额度耗尽是真 P0 故障，必须报。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from api.watchdog import _llm_down
from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from tests.helpers import SH

CFG = load_config(Path("config"))
T0 = datetime(2026, 10, 30, 10, 30, tzinfo=SH)

#: 12-18 09:20–09:47 生产 `agent_turn.why` 的原文形状
_REQ_429 = ("LLM 重试耗尽：重试 3 次仍失败: Error code: 429 - {'error': "
            "{'message': 'Daily usage limit exceeded: at most 1 pt per day "
            "(Beijing time) for this key. 已达额度上限：每天（北京时间）最多 1 积分。'}}")


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "w.db")
    migrate(conn)
    for i in range(60):
        conn.execute("INSERT OR IGNORE INTO daily_bars VALUES"
                     " ('sh000300', ?, 3000,3000,3000,3000,0,0,'x')", (20261001 + i,))
    for svc in ("agent", "jobs"):
        conn.execute(
            "INSERT OR REPLACE INTO service_heartbeat(service, last_beat_at, detail)"
            " VALUES (?,?,?)", (svc, T0.isoformat(), "{}"))
    conn.commit()
    return type("E", (), dict(conn=conn, clock=FixedClock(T0), cfg=CFG))


def _turn(conn, *, decision="silent", ts=None, why=None):
    conn.execute(
        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, fallback, market, why)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ((ts or T0).isoformat(), "heartbeat", "d", 1, decision, 0, "cn_main", why))
    conn.commit()


def test_upstream_429_quota_is_an_llm_outage(env):
    """上游「额度上限」必须算 LLM 故障，连续到达阈值就报 P0。"""
    for i in range(int(CFG.agent.llm_down.consecutive)):
        _turn(env.conn, decision="timeout", why=_REQ_429,
              ts=T0 - timedelta(minutes=5 - i))
    assert _llm_down(env.conn, env.cfg, T0) is True, (
        "上游 429 被本地额度关键词洗白：23 个失败回合、27 分钟全停，却一条 P0 都不报")


def test_local_budget_whys_are_still_excluded(env):
    """修完不能把本地预算失败误报成 LLM 故障。"""
    for i in range(int(CFG.agent.llm_down.consecutive)):
        _turn(env.conn, decision="error", why="本次请求超出剩余额度",
              ts=T0 - timedelta(minutes=5 - i))
    assert _llm_down(env.conn, env.cfg, T0) is False


def test_rounds_exhausted_whys_are_still_excluded(env):
    for i in range(int(CFG.agent.llm_down.consecutive)):
        _turn(env.conn, decision="timeout", why="轮数用尽",
              ts=T0 - timedelta(minutes=5 - i))
    assert _llm_down(env.conn, env.cfg, T0) is False
