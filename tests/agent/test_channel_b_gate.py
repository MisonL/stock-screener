"""**通道 B 满了就不该再调模型**（v0.2.190，生产实测的浪费）。

`agent_note` 的日上限（`channel_b_daily_cap`=15）是在**生成完文本之后**才检查的。
而心跳/闹钟回合的便签永远 `critical=False`（`_finalize` 没有事件时
`_is_critical(None)` 恒为 False），所以额度一满，它们每一次都是
"花钱生成、立刻丢掉"。

2026-12-01 生产实测：174 个开口回合只有 16 条落地；第 16 条发出后仍有
**93 个**开口回合（45 心跳 + 40 闹钟 + 8 事件）在空转，
每次约 14.4k 输入 + 312 输出 token。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from tests.helpers import SH


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


def _boss(conn, cap=15, when=None):
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(
        conn=conn,
        cfg=SimpleNamespace(agent=SimpleNamespace(channel_b_daily_cap=cap)))
    b.clock = _Clock(when or datetime(2026, 12, 1, 14, 0, tzinfo=SH))
    return b


def _note(conn, seq, status="accepted", segment=1, day=20261201):
    with conn:
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, status, trade_date)"
            " VALUES ('2026-12-01T10:00:00+08:00','agent_note','P2',?,?,?,?,?)",
            (seq, segment, "x", status, day))


def test_gate_opens_only_after_cap(conn):
    b = _boss(conn, cap=15)
    for i in range(14):
        _note(conn, f"s{i}")
    assert b._channel_b_full() is False, "还没满就拦，会把正常盯盘关掉"
    _note(conn, "s15")
    assert b._channel_b_full() is True, "满 15 条后没有拦住，会继续白烧 token"


def test_suppressed_rows_do_not_count(conn):
    """被压/失败的行不算已推：否则"越压越压"，额度被自己的审计行吃掉。"""
    b = _boss(conn, cap=3)
    _note(conn, "a")
    for i in range(10):
        _note(conn, f"x{i}", status="suppressed")
    assert b._channel_b_full() is False


def test_segment_2_does_not_count(conn):
    """第二段是同一 seq 的更新，不占额度。"""
    b = _boss(conn, cap=2)
    _note(conn, "a")
    for i in range(5):
        _note(conn, "a", segment=2)
    assert b._channel_b_full() is False


def test_gate_fails_open_on_broken_config(conn):
    """读不到配置就**不拦**：宁可多花，也不能因为读配置失败把盯盘关掉。"""
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(conn=conn, cfg=SimpleNamespace(agent=SimpleNamespace()))
    b.clock = _Clock(datetime(2026, 12, 1, 14, 0, tzinfo=SH))
    assert b._channel_b_full() is False


def test_cap_skip_is_recorded_as_a_turn(conn):
    """跳过必须落 `agent_turn`：`api/watchdog` 的 `agent_stalled` 看的是
    "有没有新回合行"，不落库会误报 P1。"""
    b = _boss(conn, cap=1)
    _note(conn, "a")
    b._record_cap_skip(b.clock.now(), wake_kind="heartbeat")
    row = conn.execute(
        "SELECT wake_kind, decision, why FROM agent_turn ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == "heartbeat" and row[1] == "silent"
    assert "通道 B 日上限已满" in row[2]
    n = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.heartbeat.20261201'").fetchone()
    assert n is not None and int(n[0]) == 1


def test_heartbeat_and_alarm_both_gated():
    """结构化守卫：心跳与闹钟两条路径必须在**调模型之前**判断。"""
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    assert src.count("self._channel_b_full()") >= 2, "只接了一条路径"
    # 心跳：cap 判断必须在 `_run(self._trigger("heartbeat"` 之前
    hb = src.index('_cap_skip(now, wake_kind="heartbeat")')
    run_hb = src.index('await self._run(self._trigger("heartbeat"')
    assert hb < run_hb, "心跳的闸门放在了调模型之后，等于没接"


def test_alarm_skip_must_not_flood_agent_turn(conn):
    """**闹钟跳过不能写明细行**（v0.2.190，codex 评审发现）。

    闹钟是 2 秒轮询的，额度满时 `due_alarms()` 一直返回同一批。若每次写一行
    `agent_turn`，一小时 1800 行，会越过 `api/watchdog.py` 的
    `AGENT_TURN_CHURN_PER_HOUR = 1000`，**直接误报 P1 agent_churn**。
    """
    b = _boss(conn, cap=1)
    _note(conn, "a")
    for _ in range(50):          # 模拟 100 秒的轮询
        b._record_cap_skip(b.clock.now(), wake_kind="alarm", count_only=True)
    n = conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
    assert n == 0, f"闹钟跳过写了 {n} 行明细，会触发 agent_churn 误报"
    # 但计数必须有
    # **计数键必须与心跳区分**：闹钟是轮询次数，不是省下的模型调用次数。
    got = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.alarm_ticks.20261201'").fetchone()
    assert got is not None and int(got[0]) == 50
    hb = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.heartbeat.20261201'").fetchone()
    assert hb is None, '闹钟轮询不该计进心跳的省下调用计数'


def test_heartbeat_skip_still_leaves_a_trace(conn):
    """心跳是分钟级，写明细是对的——否则"回合变少"无从解释。"""
    b = _boss(conn, cap=1)
    _note(conn, "a")
    b._record_cap_skip(b.clock.now(), wake_kind="heartbeat")
    assert conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0] == 1


def test_alarm_skip_uses_count_only_in_source():
    """结构化守卫：闹钟那处必须传 count_only=True。"""
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    i = src.index('wake_kind="alarm", count_only=True')
    j = src.index("_channel_b_full()")
    assert i > j, "闹钟的 cap_skip 调用点不在闸门之后"
