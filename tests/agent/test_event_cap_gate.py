"""**事件回合也要过通道 B 额度闸门**（2026-12-17 生产实测）。

心跳/闹钟都有 `_channel_b_full()` 前置闸门（v0.2.190），唯独事件路径没有——
`_once()` 的事件循环直接 `await self._run(...)` 调模型，`agent_note` 在
**生成完文本之后**才检查额度。额度已满时，这些回合每一次都是
"花钱生成、立刻丢掉"。

2026-12-17 生产归因（`agent_turn` 抑制行按 ts 归属其后的回合，因为 `_audit_cap`
写在回合行落库之前）：

- 45 个事件回合被「通道 B 日上限」丢弃，浪费 1,181,900 输入 token，
  占当天真实输入用量（5,414,977）的 21.8%；
- 45 条全部非 critical（显著度 < 0.90，41 条 watch_rule + 4 条 sector_move），
  0 条通道 A（breakout/breakdown）；
- 按小时分布：09 点 24 个、10 点 14 个、11 点 6 个、13 点 1 个——
  上午封顶 8 条打满后（09:16 就满），闸门就再也不关。

安全性（不能压掉的）：

- critical 事件（显著度 >= `salience_critical`=0.90）可突破日上限
  （`channel_b_critical_extra=3`），闸门必须放行；
- 通道 A 事件走 `second_segment`，不占通道 B 额度，闸门必须放行；
- 被拦事件不能留在 `escalated`（半截状态）：要么放行跑回合，
  要么显式落 `suppressed`——与推送层丢弃同一语义（确实没送达），
  且不会被 `_new_events` 再取出、不会重复回合。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from agent.main import AgentMain
from tests.helpers import SH

from tests.agent.test_main import T0, FakeLlm, FakePusher, _cfg, _seed_calendar  # noqa: F401


def _note(conn, seq, status="accepted", segment=1, day=20261030):
    with conn:
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, status, trade_date)"
            " VALUES ('2026-10-30T09:30:00+08:00','agent_note','P2',?,?,?,?,?)",
            (seq, segment, "x", status, day))


def _fill_channel_b(conn, n=15):
    for i in range(n):
        _note(conn, f"fill{i}")


def _new_event(env, eid, *, kind="watch_rule", salience=0.585, target="sz000001"):
    """播一条 `new` 事件（poll 只取 `new`/`pending_retry`，这里取 `new`）。"""
    with env.conn:
        env.conn.execute(
            "INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target, payload,"
            " salience, agent_status, escalated, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,0,?)",
            (eid, env.clock.now().isoformat(), 20261030, "cn_main", kind, "stock", target,
             json.dumps({"code": target}), salience, "new", f"evg{eid}"))


def _occupy_open_turn(env):
    """占掉开盘回合（10:00 已过 09:26），否则第一轮 `_once()` 先排 open 回合。"""
    with env.conn:
        env.conn.execute(
            "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, fallback,"
            " market) VALUES (?,?,?,?,?,?,?)",
            (env.clock.now().isoformat(), "open", "d", 1, "silent", 0, "cn_main"))


@pytest.fixture
def env(tmp_path):
    conn = __import__("core.db", fromlist=["connect"]).connect(tmp_path / "m.db")
    __import__("core.db", fromlist=["migrate"]).migrate(conn)
    _seed_calendar(conn)
    clock = __import__("core.clock", fromlist=["FixedClock"]).FixedClock(T0)
    llm = FakeLlm()
    pusher = FakePusher()
    from agent.loop import Deps

    from llm.budget import Budget
    from llm.tools import ToolRegistry

    cfg = _cfg(shadow=False)
    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=llm,
                budget=Budget(conn, "agent", cfg.llm.budget.agent, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: __import__("agent.context",
                                            fromlist=["Rendered"]).Rendered("…", 1, False, {}),
                pusher=pusher, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None
    main = AgentMain(deps, clock)
    return __import__("types").SimpleNamespace(
        conn=conn, clock=clock, llm=llm, pusher=pusher, deps=deps, main=main, cfg=cfg)


async def test_full_cap_skips_noncritical_event_turn(env):
    """额度已满 + 非 critical 事件：不调模型，事件落 suppressed，不留 escalated。"""
    _occupy_open_turn(env)
    env.main.next_heartbeat_at = env.clock.now() + timedelta(hours=1)
    _fill_channel_b(env.conn)
    _new_event(env, eid=1, kind="watch_rule", salience=0.585)
    env.llm.script = []
    await env.main._once()
    assert env.llm.sent == [], "额度已满还调模型，生成必被丢弃，纯浪费"
    row = env.conn.execute(
        "SELECT agent_status FROM event_log WHERE id = 1").fetchone()
    assert row[0] == "suppressed", (
        f"被拦事件留在 {row[0]}，是『已升级但没人跑』的半截状态；"
        "要么跑、要么显式 suppressed")
    turn = env.conn.execute(
        "SELECT decision, context_digest FROM agent_turn WHERE wake_kind = 'suppressed'"
        " ORDER BY id DESC LIMIT 1").fetchone()
    assert turn is not None and turn[0] == "suppressed", "被拦事件必须有留痕行"
    assert "事件组=" in (turn[1] or ""), (
        "留痕行必须能看出是「事件组被额度拦下」，否则和推送层丢弃分不开")


async def test_full_cap_still_runs_critical_event(env):
    """极端行情（显著度 >= 0.90）必须放行：它拿得到 critical_extra 额度。"""
    _occupy_open_turn(env)
    env.main.next_heartbeat_at = env.clock.now() + timedelta(hours=1)
    _fill_channel_b(env.conn)
    _new_event(env, eid=1, kind="index_move", salience=0.95)
    env.llm.script = [
        __import__("tests.agent.test_loop", fromlist=["Step", "ToolCall"]).Step(
            __import__("tests.agent.test_loop", fromlist=["ToolCall"]).ToolCall(
                "emit_decision", {"speak": False, "body": "", "why_silent": "静默"})),
    ]
    await env.main._once()
    assert len(env.llm.sent) == 1, "critical 事件被闸门压掉：极端行情一条不落地重演"


async def test_full_cap_still_runs_channel_a_event(env):
    """通道 A（breakout/breakdown）走 second_segment，不占 B 额度，必须放行。"""
    _occupy_open_turn(env)
    env.main.next_heartbeat_at = env.clock.now() + timedelta(hours=1)
    _fill_channel_b(env.conn)
    _new_event(env, eid=1, kind="breakout", salience=0.4)
    env.llm.script = [
        __import__("tests.agent.test_loop", fromlist=["Step", "ToolCall"]).Step(
            __import__("tests.agent.test_loop", fromlist=["ToolCall"]).ToolCall(
                "emit_decision", {"speak": False, "body": "", "why_silent": "静默"})),
    ]
    await env.main._once()
    assert len(env.llm.sent) == 1, "通道 A 事件被 B 额度闸门误伤"


async def test_partial_cap_runs_event_turn(env):
    """额度没满：事件照常跑，闸门不能提前关。"""
    _occupy_open_turn(env)
    env.main.next_heartbeat_at = env.clock.now() + timedelta(hours=1)
    _fill_channel_b(env.conn, n=7)   # 上午窗口 8 条，还剩 1 条
    _new_event(env, eid=1, kind="watch_rule", salience=0.585)
    env.llm.script = [
        __import__("tests.agent.test_loop", fromlist=["Step", "ToolCall"]).Step(
            __import__("tests.agent.test_loop", fromlist=["ToolCall"]).ToolCall(
                "emit_decision", {"speak": False, "body": "", "why_silent": "静默"})),
    ]
    await env.main._once()
    assert len(env.llm.sent) == 1, "额度未满就把事件拦了，把盯盘关掉"


async def test_gate_uses_window_cap_not_daily_cap(env):
    """闸门必须与推送侧同口径（channel_b_window_cap）：上午 8 条就关，
    不能等 15 条——否则『上午封顶』对事件路径依旧无效。"""
    _occupy_open_turn(env)
    env.main.next_heartbeat_at = env.clock.now() + timedelta(hours=1)
    _fill_channel_b(env.conn, n=8)   # 上午 10:00，窗口上限是 8
    _new_event(env, eid=1, kind="watch_rule", salience=0.585)
    env.llm.script = []
    await env.main._once()
    assert env.llm.sent == [], "上午 8 条已满却还调模型：窗口口径没有接到事件路径"


async def test_skip_leaves_a_counter(env):
    """跳过必须落计数（job_state），否则『今天事件回合怎么变少』无从解释。"""
    _occupy_open_turn(env)
    env.main.next_heartbeat_at = env.clock.now() + timedelta(hours=1)
    _fill_channel_b(env.conn)
    _new_event(env, eid=1, kind="watch_rule", salience=0.585)
    env.llm.script = []
    await env.main._once()
    row = env.conn.execute(
        "SELECT value FROM job_state WHERE name LIKE 'agent.cap_skip.event.%'"
    ).fetchone()
    assert row is not None and int(row[0]) >= 1, "被拦事件回合没有计数落库"


def test_event_gate_is_before_the_model_call():
    """结构化守卫：闸门必须在 `_run(self._trigger("event"` **之前**。

    放在后面等于没接——`_run` 已经把模型调完，`agent_note` 才会在推送侧丢弃。
    """
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    gate = src.index("self._record_event_cap_skip, now, group")
    run = src.index('await self._run(self._trigger("event"')
    assert gate < run, "事件回合的额度闸门放在了调模型之后"


def test_blocked_group_is_not_left_escalated():
    """结构化守卫：拦下事件组的路径**必须**写 `agent_status='suppressed'`。

    只跳过 `_run` 不碰状态，事件会卡在 `escalated`，30 分钟后被
    `heartbeat_housekeeping` 回收成 `pending_retry`、交给心跳再跑一遍——
    浪费原封不动地回来。
    """
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    i = src.index("def _record_event_cap_skip")
    j = src.index("def _morning_cap")
    body = src[i:j]
    assert "agent_status = 'suppressed'" in body
    assert "agent.cap_skip.event" in body, "省下的回合数要有自己的键"

