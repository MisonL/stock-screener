"""运维性通知必须能穿透通道 B 上限（v0.2.223）。

2026-12-07 生产现场：15 条通道 B + 3 条 critical 额外额度白天用光后——

- 收盘清扫那条「N 条回访没跑成」的豁免通知被 `used_b >= cap + extra` 挡下，
  `agent_note` 返回 None，清扫永远 "wait"，`agent_close` 标记写不下来；
- 同一天新加的「额度已用满」提示走同一道闸，**最需要它的时候正好发不出去**。

`exempt_from_total_cap` 只豁免推送总上限，不豁免通道 B——这是两个不同的额度。
"""

import pytest

from agent.push import AgentPusher
from agent.decision import TurnDecision
from tests.helpers import SH
from datetime import datetime


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


def _pusher(conn, cap=15, extra=0, notify_cap=60):
    from core.config import load_config
    from pathlib import Path

    cfg = load_config(Path("config"))
    # FrozenDict 不能改：用 SimpleNamespace 覆盖要用的两个字段
    from types import SimpleNamespace
    cfg = SimpleNamespace(
        agent=SimpleNamespace(channel_b_daily_cap=cap,
                              channel_b_critical_extra=extra,
                              agent_note_min_gap_s=0),
        notify=SimpleNamespace(daily_cap=notify_cap),
        enabled_markets=lambda: ["cn_main"],
    )

    class _Ntfy:
        def publish(self, m):
            return "ntfy-1"

    return AgentPusher(conn, _Ntfy(), cfg, _Clock(datetime(2026, 12, 7, 17, 50, tzinfo=SH)))


def _fill(conn, n):
    for i in range(n):
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, trade_date, status)"
            " VALUES (?,?,?,?,1,?,?,'accepted')",
            (f"2026-12-07T09:{i:02d}:00+08:00", "agent_note", "P2", f"s{i}", "x", 20261207))
    conn.commit()


def test_ops_note_is_blocked_without_the_new_flag(conn):
    """先钉住老行为：不带新豁免时，通道 B 满就是发不出去。"""
    _fill(conn, 15)
    p = _pusher(conn, cap=15, extra=0)
    seq = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="x"),
                       None, None, None, exempt_from_total_cap=True, critical=True)
    assert seq is None, "通道 B 满却发出去了，说明额度判定被削弱了"


def test_ops_note_passes_when_explicitly_exempt(conn):
    """运维性通知显式豁免后必须发得出去——否则故障只能静默。"""
    _fill(conn, 15)
    p = _pusher(conn, cap=15, extra=0)
    seq = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="x"),
                       None, None, None, exempt_from_total_cap=True,
                       exempt_from_channel_b_cap=True, critical=True)
    assert seq, "运维性通知仍被通道 B 上限挡住，收盘清扫会永远 wait"
