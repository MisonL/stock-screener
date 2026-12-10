"""上午封顶必须在推送入口收口（v0.2.226）。

v0.2.215 加的「上午只花 8 条、剩下留给下午」只写在 `_channel_b_full()` 里，
而它只被 heartbeat / alarm 调用。**事件路径**（`agent/loop.py` 的 event B）
直接调 `agent_note`，完全绕过封顶——上午恰恰是事件最密集的时候。
Codex 用临时库 + 假 ntfy 实测：10:00、cap=15、morning=8，事件 accepted 15/15。

所以判断要放进 `agent_note`：它是所有通道 B 便签的唯一入口。
"""

from datetime import datetime
from types import SimpleNamespace

from agent.push import AgentPusher
from tests.helpers import SH


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


class _Ntfy:
    def __init__(self):
        self.sent = []

    def publish(self, m):
        self.sent.append(m)
        return f"ntfy-{len(self.sent)}"


def _pusher(conn, when, cap=15, morning=8, extra=0):
    agent = SimpleNamespace(channel_b_daily_cap=cap,
                            channel_b_critical_extra=extra,
                            agent_note_min_gap_s=0)
    # `morning=None`：模拟**站点 agent.yaml 没有这个键**（生产实测就是这种）
    if morning is not None:
        agent.channel_b_morning_cap = morning
    cfg = SimpleNamespace(agent=agent,
                          notify=SimpleNamespace(daily_cap=60),
                          enabled_markets=lambda: ["cn_main"])
    return AgentPusher(conn, _Ntfy(), cfg, _Clock(when))


def _fill(conn, n):
    for i in range(n):
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, trade_date, status)"
            " VALUES (?,?,?,?,1,?,?,'accepted')",
            (f"2026-12-09T09:{i:02d}:00+08:00", "agent_note", "P2", f"s{i}", "x", 20261209))
    conn.commit()


def _note(p):
    from agent.decision import TurnDecision
    return p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="盘面转强"),
                        None, None, None)


def test_morning_cap_blocks_events_at_8(conn):
    """10:00 已经用掉 8 条，事件便签必须被挡——这正是原来漏掉的那条路径。"""
    _fill(conn, 8)
    assert _note(_pusher(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH))) is None


def test_afternoon_uses_full_cap(conn):
    """14:00 不再受 8 条限制：8 条已用、上限 15，还能发。"""
    _fill(conn, 8)
    assert _note(_pusher(conn, datetime(2026, 12, 9, 14, 0, tzinfo=SH))) is not None


def test_morning_cap_zero_disables_reserve(conn):
    """配 0 表示不要上午保留，行为和旧版一致。"""
    _fill(conn, 8)
    assert _note(_pusher(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH), morning=0)) is not None


def test_ops_note_ignores_morning_cap(conn):
    """运维性通知不受上午封顶约束（它本来就绕开日上限，每天至多一条）。"""
    _fill(conn, 15)
    p = _pusher(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH))
    from agent.decision import TurnDecision
    seq = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="额度已满"),
                       None, None, None, exempt_from_total_cap=True,
                       exempt_from_channel_b_cap=True, critical=True)
    assert seq


def test_missing_morning_cap_key_defaults_to_8(conn):
    """站点 agent.yaml 没有这个键时，默认按「一半多一点」预留（15 → 8）。

    2026-12-10 生产核实：站点配置确实没有该键，而原来的
    `getattr(..., cap)` 回落等于"完全不预留"——v0.2.215 的说明与实现相反，
    上午封顶一直没生效。
    """
    _fill(conn, 8)
    p = _pusher(conn, datetime(2026, 12, 9, 10, 0, tzinfo=SH), morning=None)
    assert _note(p) is None, "缺键时没有预留上午额度"
    # 下午回到全量：同一条便签 14:00 能发出去
    assert _note(_pusher(conn, datetime(2026, 12, 9, 14, 0, tzinfo=SH), morning=None))
