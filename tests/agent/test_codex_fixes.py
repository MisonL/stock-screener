"""Codex 复核 P1/P2 的回归钉（每条都对着一个「单测全绿、生产必挂」的失败模式）。"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm.client import LlmResult

#: **仓库默认的日预算上限现在是 `[0, 0]` = 不限**（v0.2.256，2026-12-19 运维决定）。
#: 本模块的用例测的是"额度用尽之后会怎样"，前提必须是**有限**上限：
#: 继续读 `cfg.llm.budget.agent` 只会得到 (0, 0)——`deduct()` 扣得动但
#: `remaining()` 是 inf、`_budget_exhausted_now()` 恒 False，这些用例
#: 要么红得莫名其妙，要么退化成在测"不限"而根本没走到耗尽路径。
#: 数值沿用改默认前的仓库出厂配置，让"剩余 5283"这类按生产事故换算的数字继续成立。
FINITE_AGENT_BUDGET = (10_500_000, 1_100_000)


def _exhaust_budget(conn, clock, *, out_left: int | None = None) -> None:
    """**把 `llm_budget` 真的写到用完**（走库，不手设内存变量）。

    v0.2.100 起 `budget_exhausted` 完全由库推导，所以测试也必须从库出发。
    手设 `main.budget_exhausted = True` 正是第 7 次假绿的形状：
    它绕过 `_budget_exhausted_now()`，真实的重启场景根本不会成立。

    上限用 `FINITE_AGENT_BUDGET`（不是仓库默认值，默认值已是不限）。
    """
    from llm.budget import Budget
    b = Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock)
    used_out = 0 if out_left is None else max(0, b.limit_out - out_left)
    conn.execute(
        "INSERT OR REPLACE INTO llm_budget(day, pool, tokens_in, tokens_out)"
        " VALUES (?, 'agent', ?, ?)", (b.day, b.limit_in, used_out))
    conn.commit()


# ---- P1-2：真实 SDK 返回的是 message，调用方读 result.content ----


def test_llm_result_exposes_content_and_tool_calls():
    """真实 `LlmResult.message` 是 pydantic 模型；没有这两个视图属性，
    生产路径每一次正常回复都会 AttributeError（假对象自带 content，永远发现不了）。"""
    msg = SimpleNamespace(content=" 你好 ", tool_calls=[{"id": "c1"}])
    r = LlmResult(message=msg, usage=None, attempts=1, latency_ms=10)
    assert r.content == " 你好 "
    assert r.tool_calls == [{"id": "c1"}]
    r2 = LlmResult(message=SimpleNamespace(content=None), usage=None, attempts=1, latency_ms=1)
    assert r2.content is None and r2.tool_calls == []


def test_tool_call_id_works_on_sdk_objects():
    """SDK 的工具调用对象没有 `.get()`：`c.get("id")` 在生产路径会 AttributeError。"""
    from agent.loop import _call_id

    class SdkCall:
        id = "call_abc"

    assert _call_id(SdkCall()) == "call_abc"
    assert _call_id({"id": "call_x"}) == "call_x"
    assert _call_id(SimpleNamespace()) is None


# ---- P1-1 / P1-3：agent 进程入口 ----


def test_agent_main_entry_awaits_run_and_starts_heartbeat():
    """compose 跑 `python -m agent.main`。

    两条都是「容器秒退、单测全绿」的类型：
    - `AgentMain(...).run()` 是协程，不 `asyncio.run` 就只是建了个协程对象；
    - 没有 Heartbeat 线程，watchdog 120 秒后判 agent_down。
    """
    src = Path("agent/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    main_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    text = ast.get_source_segment(src, main_fn) or ""
    assert "asyncio.run(" in text, "入口没 await 主循环"
    assert "Heartbeat(" in text, "入口没启动心跳线程"
    # v0.2.250：detail 的算法搬进了 `AgentMain.beat_detail()`（心跳线程要用自己的
    # 连接，不能读主循环共享连接）；行为断言见 test_heartbeat_detail_conn.py。
    assert "detail_provider=boss.beat_detail" in text, "心跳没挂 detail_provider"
    beat = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "beat_detail")
    beat_text = ast.get_source_segment(src, beat) or ""
    assert "budget_exhausted" in beat_text, "心跳没带 budget_exhausted（规则 3 抑制读不到）"


# ---- P1-4：通道 B 的开口必须走 agent_note ----


def test_loop_routes_channel_b_to_agent_note():
    """通道 B 事件由 jobs 模板发第一段，agent 没有第一段可追加。

    一律走 second_segment 的话，B 事件的开口决定会被静默丢弃。
    """
    src = Path("agent/loop.py").read_text(encoding="utf-8")
    assert 'trigger.channel == "A"' in src
    # B 分支必须存在，且不是二段
    idx = src.index('trigger.wake_kind == "event" and trigger.channel == "A"')
    tail = src[idx:]
    assert "agent_note" in tail[:1200]


# ---- P1-5：标题跟着方向走 ----


def test_push_title_follows_direction_not_model_title():
    from agent.decision import TurnDecision
    from agent.push import _title

    d = TurnDecision(kind="speak", speak=True, level="P1", direction="breakdown",
                     title="贵州茅台 放量突破")
    assert "跌破" in _title(d, "600519")
    assert "突破" not in _title(d, "600519"), "标题与正文方向矛盾"


# ---- P1-7：推送是同步阻塞，必须放线程 ----


def test_pushes_happen_off_the_event_loop():
    """ntfy 一次可阻塞 10 秒、westock 15 秒；在 wait_for 里同步调，取消就失效。"""
    src = Path("agent/loop.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    threaded = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "to_thread"):
            continue
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Attribute):
            threaded.add(first.attr)
    for name in ("second_segment", "agent_note", "open_second_segment"):
        assert name in threaded, f"{name} 是同步阻塞调用，没放 asyncio.to_thread"


# ---- P1-8：失败尝试也要记账 ----


def test_failed_attempt_usage_is_charged():
    """失败的尝试也不能白花额度。

    普通扣减模型下"记账"发生在发请求**之前**（`deduct` 不可退），所以失败
    路径的正确断言是「扣过」而不是「事后补记一次」。
    """
    src = Path("agent/loop.py").read_text(encoding="utf-8")
    # 断言「接了扣减回调」用前缀匹配：签名后面可能带 state（轮数统计要用）
    assert "deduct=_deduct(deps" in src, "主回合没有接扣减回调"
    assert "_charge_usage" not in src, "旧的事后补记 helper 不该留着"


# ---- P2-4：回合级工具返回 ----


def test_grounding_uses_per_turn_returns_not_cumulative():
    """`ToolRegistry._returns` 跨回合累计：上一回合查过报价、本回合没查却引用同一个
    旧数字时，用累计值校验会「恰好通过」——正是出处校验要防的事。"""
    src = Path("agent/loop.py").read_text(encoding="utf-8")
    assert "tool_returns: dict[str, list[dict]] = {}" in src
    assert "returns_this_turn" not in src


# ---- P2-5：闹钟带回标的 ----


def test_alarm_wakeup_carries_target():
    src = Path("agent/main.py").read_text(encoding="utf-8")
    assert 'target=alarm.get("target")' in src
    assert "_first_target(trigger)" in src


# ---- P2-1：每轮都要查预算 ----


def test_budget_checked_every_round_not_just_once():
    """见 `tests/agent/test_token_accounting.py::test_budget_exhausted_stops_further_llm_calls`。

    这里原来是源码字符串断言（`"deps.budget.allow(" in loop_body`）：把条件改成
    `and False`（行为已失效）它仍然绿，而且新模型里 `budget.allow` 根本不在回合
    循环里——这条测试只是在「看起来有测试」。已换成真跑 `run_turn` 的行为测试。
    """
    pytest.skip("已由 test_budget_exhausted_stops_further_llm_calls 行为级覆盖")


# ---- P2-2 / P2-3：注意力层 ----


def test_merge_does_not_duplicate_single_events(tmp_path):
    """锚点重新起窗时不能把同一事件 append 两次（会多跑回合、日志里出现重复 id）。"""
    import json as _json
    from datetime import datetime as _dt, timedelta as _td

    from agent.attention import AttentionLayer
    from core.clock import FixedClock as _FC
    from core.db import connect as _connect, migrate as _migrate
    from tests.helpers import SH as _SH

    conn = _connect(tmp_path / "a.db")
    _migrate(conn)
    t0 = _dt(2026, 10, 30, 10, 30, tzinfo=_SH)
    cfg = SimpleNamespace(notify=SimpleNamespace(
        sector_merge=SimpleNamespace(window_s=300), dedupe_min=30, daily_cap=60),
        agent=SimpleNamespace(attention=SimpleNamespace(shadow_mode=False), channel_b_daily_cap=15,
                              fatigue=SimpleNamespace(free=10, step=10, **{"raise": 0.1})),
        strategy=SimpleNamespace(attention=SimpleNamespace(salience_min=0.1, base=0.5)))
    # 同行业 2 只（不足 3 只）→ 不进合并组，也不该被重复收进 singles
    for i in range(2):
        conn.execute(
            "INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target, payload,"
            " salience, escalated, agent_status, dedupe_key) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?)",
            (i + 1, (t0 + _td(seconds=i * 10)).isoformat(), 20261030, "cn_main", "near_breakout",
             "stock", f"sh60000{i}",
             _json.dumps({"code": f"sh60000{i}", "industry": "半导体"}), 0.6, 0, "new", f"k{i}"))
    conn.commit()
    groups = AttentionLayer(conn, cfg, _FC(t0)).poll()
    ids = [e.id for g in groups for e in g.events]
    assert sorted(ids) == [1, 2], f"事件被重复收进组：{ids}"


def test_merged_group_members_are_deduped(tmp_path):
    """合并组成员也要过 30 分钟去重，且去重后不足 3 只就不再是「板块级」。

    原来的做法只对 singles 去重：组里某只 20 分钟前刚说过，仍会被合并条带一遍
    ——同一只票一天说两遍，还占一次通道 B 额度。
    """
    from datetime import datetime as _dt

    from agent.attention import AttentionLayer
    from core.clock import FixedClock as _FC
    from core.db import connect as _connect, migrate as _migrate
    from core.config import load_config as _lc
    from pathlib import Path as _P
    from tests.helpers import SH as _SH

    CFG = _lc(_P("config"))
    conn = _connect(tmp_path / "b.db")
    _migrate(conn)
    t0 = _dt(2026, 10, 30, 10, 30, tzinfo=_SH)
    cfg = SimpleNamespace(notify=SimpleNamespace(
        sector_merge=SimpleNamespace(window_s=300), dedupe_min=30, daily_cap=60),
        agent=SimpleNamespace(attention=SimpleNamespace(shadow_mode=False), channel_b_daily_cap=15,
                              fatigue=SimpleNamespace(free=10, step=10, **{"raise": 0.1})),
        # 显著性来自真配置：手搓 SimpleNamespace 会一路漏字段（base/breadth/focus…）
        strategy=CFG.strategy)

    def ev(eid, code, ts, status="new"):
        conn.execute(
            "INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target, payload,"
            " salience, escalated, agent_status, dedupe_key) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, ts.isoformat(), 20261030, "cn_main", "breakdown", "stock", code,
             '{"industry": "半导体"}', 0.6, 1 if status != "new" else 0, status, f"k{eid}"))
        conn.commit()

    # 三只同行业：**同一批都是 new**，但 A 在 20 分钟前（另一批）已经说过。
    # 1 只留一个 done 行（同 code 同 kind 的「已说过」记录）+ 本批的 new 行。
    ev(1, "sh600001", t0.replace(minute=10), status="done")
    for eid, code in ((11, "sh600001"), (12, "sh600002"), (13, "sh600003")):
        ev(eid, code, t0)
    groups = AttentionLayer(conn, cfg, _FC(t0)).poll()
    ids = [e.id for g in groups for e in g.events]
    assert ids == [12, 13], f"去重后应只剩 12、13（各自成组），实际 {ids}"
    assert all(g.kind == "event" for g in groups), "不足 3 只不该再产出合并条"
    row = conn.execute("SELECT count(*) FROM agent_turn WHERE decision='deduped'").fetchone()[0]
    assert row == 1, "被去重的成员要有留痕"


# ---- 第四轮：记账参数类型（漏账根因）--------------------------------------


def test_auditor_records_usage_for_logs():
    """真实用量要进 `state["usage"]`（日志页 tokens 读它），且写进审计表。

    第四轮的教训：记账 helper 取错字段 → 用量静默漏记、日志 tokens 恒 NULL。
    这里用真实回放验证「记进去了」。
    """
    from agent.loop import _make_auditor

    class _Budget:
        def __init__(self):
            self.seen = []

        def audit(self, usage, **kw):
            self.seen.append(usage)

    budget = _Budget()
    state: dict = {"usage": None}
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150)
    _make_auditor(SimpleNamespace(budget=budget), state)(1, usage, False, 100, 200)
    assert len(budget.seen) == 1, "用量没进审计"
    assert state["usage"] is usage


def test_main_round_charges_real_usage():
    """主回合三条出口（成功/失败/取消）各自记账一次，且都在构造结果之前。

    行为验证在 `tests/agent/test_token_accounting.py`；这里只钉住「不再用 finally」
    这件事——用 finally 时 except 分支先构造结果、后补账，导致日志 tokens 恒为 NULL。
    """
    src = Path("agent/loop.py").read_text(encoding="utf-8")
    # **不要钉具体的 max_tokens 表达式**（v0.2.105 把它换成了 `_max_out(deps)`，
    # 那是配置接线，跟这条测试要守护的"记账时机"无关）。
    # 用 `result = await deps.llm.chat(msgs, tools` 做锚点即可。
    start = src.index("result = await deps.llm.chat(msgs, tools")
    end = src.index('usage = state.get("usage") or usage')
    chat_block = src[start:end]
    # 额度在 chat 内部按 attempt 扣；审计在 on_attempt 回调里做
    assert "deduct=_deduct(deps" in chat_block, "主回合没接扣减回调"
    assert "on_attempt=" in chat_block, "没有审计回调"
    assert "finally" not in chat_block, "记账不能放在 finally 里（结果先构造、账后补）"
    assert "except (asyncio.CancelledError, GeneratorExit)" in chat_block, "取消路径没接"
    assert "def _charge(deps" not in src, "旧的 result 版 helper 不能留（会被误用）"




def test_alarm_context_reaches_the_model_messages():
    """闹钟的标的与备注必须**真的进到模型请求**里。

    原来的守卫只检查 `agent/main.py` 里有没有 `trig.target = ...` 这几行源码，
    绿着也证明不了模型收到了字段——实测 Trigger 上有 `sh601318` 和唯一备注，
    渲染出的 messages 里两者都不存在，不同闹钟产生完全相同的请求。
    """
    from agent.loop import Trigger, _messages
    from agent.loop import render_trigger  # noqa: F401  （确保能 import）

    t = Trigger(wake_kind="alarm", alarm_id=7, target="sh601318",
                note="AUDIT_ALARM_NOTE_77")
    msgs = _messages(t, type("R", (), {"text": "基准段落"})())

    joined = "\n".join(m["content"] for m in msgs)
    assert "sh601318" in joined, f"闹钟标的没进请求：{joined!r}"
    assert "AUDIT_ALARM_NOTE_77" in joined, "闹钟备注没进请求"

    # 另一个闹钟必须产生**不同**的请求
    other = _messages(Trigger(wake_kind="alarm", alarm_id=8, target="sz000001",
                              note="OTHER_NOTE"), type("R", (), {"text": "基准段落"})())
    assert "\n".join(m["content"] for m in other) != joined, "两个不同闹钟的请求完全一样"


def test_budget_exhaustion_mid_turn_is_recorded_as_error_not_timeout():
    """轮次**中途**预算耗尽要记 `error`，不能记 `timeout`。

    实测某天上午 11 条 timeout 里有 10 条其实是预算耗尽（耗时 0–5 秒，
    根本没等），真实超时率被虚报成 51%（实际约 5%）。
    入口层的预检一直记 error，这里必须一致。

    真跑 `run_turn`：让预算在首轮之后耗尽（allow 第一次 True、之后 False），
    断言产出的 decision 是 error 而不是 timeout。
    """
    import asyncio
    from types import SimpleNamespace as NS

    from agent.context import Rendered
    from agent.decision import TurnDecision
    from agent.loop import Deps, Trigger, run_turn
    from tests.helpers import SH
    from datetime import datetime

    t0 = datetime(2026, 10, 30, 10, 30, tzinfo=SH)

    class _Budget:
        """首轮放行、之后一律拒绝——模拟"轮次中途额度用完"。"""

        def __init__(self):
            self.calls = 0

        def allow(self, est_in=0, est_out=0):
            self.calls += 1
            return self.calls == 1

        def deduct(self, est_in=0, est_out=0):
            return True

        def audit(self, *a, **k):
            return None

    class _Llm:
        async def chat(self, messages, tools=None, **kw):
            return NS(tool_calls=[NS(id="c1", name="get_quote", arguments='{"code":"sh600519"}')],
                      content="", usage=NS(prompt_tokens=10, completion_tokens=5))

    class _Tools:
        def schema(self, scope):
            return []

        def run(self, *a, **k):
            return {"ok": True, "data": {"price": 10.0}}, []

    deps = Deps(conn=None, cfg=NS(llm=NS(timeouts=NS(agent_call_s=20),
                                        budget=NS(agent=1))),
                clock=NS(now=lambda: t0, today=lambda: 20261030),
                llm=_Llm(), budget=_Budget(), tools=_Tools(),
                render=lambda t: Rendered("x", 1, False, {}), pusher=None)
    trig = Trigger(wake_kind="heartbeat", rounds_budget=3, deadline_s=30)

    result = asyncio.run(run_turn(trig, deps, Rendered("x", 1, False, {}), {"rounds": 0}))
    assert result.decision.kind == "error", (
        f"预算中途耗尽被记成了 {result.decision.kind!r}：会把超时率统计搞脏")
    assert result.why == "agent 日预算已用完"


def test_agent_push_failures_flip_the_channel_flag(tmp_path):
    """**agent 侧推送失败也要被 `notify_ok` 看见**。

    `api/routes.py` 只认 `kind='push_channel_down'` 这一种行，而它原来只有
    `Dispatcher._channel_down()` 会写。agent 走的是 `AgentPusher` 这条独立路径
    （通道 B 便签、事件第二段、确认卡），失败时只把行标 `failed`——
    于是 agent 整天发不出去，首页仍显示"推送正常"。
    """
    from agent.push import AgentPusher
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from pathlib import Path
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "p.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))

    class _BoomNtfy:
        def publish(self, msg):
            raise RuntimeError("通道挂了")

    pusher = AgentPusher(conn, _BoomNtfy(), cfg, clock)
    for i in range(3):
        pusher._fail_streak = i          # 模拟已连续失败 i 次
        try:
            pusher._send(row_id=None, msg=SimpleNamespace(seq_id=f"x{i}", body="b"))
        except Exception:                                  # noqa: BLE001
            pass

    n = conn.execute(
        "SELECT count(*) FROM push_log WHERE kind='push_channel_down'").fetchone()[0]
    assert n >= 1, (
        "agent 连续 3 次发送失败后没有写 push_channel_down："
        "首页会一直显示推送正常，用户只能靠手机没响自己猜")


def test_confirmed_action_is_rendered_so_the_model_stops_reproposing(tmp_path):
    """**用户点过确认之后，模型下一轮必须知道"这件事已经办了"**。

    原来确认链路是断的：hook 把 `pending_status` 置 `confirmed`、写一条
    `confirm_result` 审计行就结束，agent 侧没有任何读取方，也不再产生可唤醒事件。
    于是模型会再提一次同样的 `pending_action`——用户被反复追问同一件事。
    """
    from agent.context import render_heartbeat
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from pathlib import Path
    from tests.helpers import SH
    from datetime import datetime
    import json as _json

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))

    conn.execute(
        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, fallback,"
        " pending_action, pending_status, market) VALUES (?,?,?,?,?,?,?,?,?)",
        (clock.now().isoformat(), "event", "x", 1, "speak", 0,
         _json.dumps({"tool": "mcp_add_watch", "args": {"code": "sh600519"}}),
         "confirmed", "cn_main"))
    conn.commit()

    rendered = render_heartbeat(clock.now(), conn, clock, cfg)
    assert "已确认执行" in rendered.text, (
        f"确认结果没有回流到上下文：模型会重复提议同一件事。实际渲染：{rendered.text!r}")
    assert "mcp_add_watch" in rendered.text


async def test_failed_alarm_turn_is_released_for_retry(tmp_path):
    """**闹钟回合失败必须把闹钟放回 `pending`**，否则"我 30 分钟后回来看"静默作废。

    `after_alarm` 在跑回合**之前**就把状态改成 `fired`（防重复回合），
    而 `_run` 失败时原来没有任何回滚逻辑；清理任务只处理 3 天前的 pending，
    不会补跑。
    """
    from agent.schedule import (ALARM_MAX_ATTEMPTS, ALARM_RETRY_BACKOFF_S, due_alarms,
                                release_alarm, schedule_alarm)
    from core.clock import FixedClock
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    conn = connect(tmp_path / "a.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))

    schedule_alarm(conn, turn_id=1, due_at=clock.now().isoformat(), market="cn_main",
                   target="sh600519", note="回访")
    alarm = due_alarms(conn, clock.now())[0]

    # 认领（模拟 after_alarm）
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()
    assert due_alarms(conn, clock.now()) == [], "前提不成立：认领后不该再取到"

    # 回合失败 → 退回（**但要退避**：立刻退回会变成每 2 秒重跑一次的死循环）
    assert release_alarm(conn, alarm["id"], now=clock.now()) is True
    assert due_alarms(conn, clock.now()) == [], "退回后立刻又到期 = 生产事故那个死循环"
    later = clock.now() + timedelta(seconds=ALARM_RETRY_BACKOFF_S + 1)
    again = due_alarms(conn, later)
    assert [a["id"] for a in again] == [alarm["id"]], (
        "闹钟回合失败后没有放回 pending：这次回访被永久丢弃了")

    # **不能无限退回**：失败原因当天不恢复时（如日预算耗尽），
    # 退回 N 次后必须转 cancelled，否则会把整天耗在同一条闹钟上。
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()
    for i in range(2, ALARM_MAX_ATTEMPTS):
        assert release_alarm(conn, alarm["id"], now=later) is True, f"第 {i} 次不该放弃"
        conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
        conn.commit()
    assert release_alarm(conn, alarm["id"], now=later) is False, "超过上限仍可重试"
    status = conn.execute("SELECT status FROM agent_schedule WHERE id=?",
                          (alarm["id"],)).fetchone()[0]
    assert status == "cancelled", f"超过重试上限后应当取消，实际是 {status}"


def test_scheduled_alarm_uses_the_injected_clock(tmp_path):
    """闹钟的 `created_at` 必须来自注入的时钟，不能用系统时间。

    `due_at` 一直取 `clock.now()`，而 `created_at` 原来是 `datetime.now(SH)`——
    生产用 `SystemClock` 无碍，但 `FixedClock`（测试/回放）下两个字段会差出真实
    日期，`get_own_history` 按 `created_at` 筛当日就查不到刚排的闹钟。
    """
    from agent.main import AgentMain
    from agent.schedule import schedule_alarm
    from core.clock import FixedClock
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))
    conn = connect(tmp_path / "s.db")
    migrate(conn)

    schedule_alarm(conn, turn_id=1, due_at=clock.now().isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=clock.now())
    created = conn.execute("SELECT created_at FROM agent_schedule").fetchone()[0]
    assert created.startswith("2026-10-30"), (
        f"created_at={created} 不是注入时钟的日期：模型按当日查不到这条闹钟")


def test_undelivered_confirm_card_does_not_leave_a_pending_action(tmp_path):
    """确认卡**没发出去**时不能留着 `pending`。

    `api/routes.py` 的确认入口只校验 `confirm-{turn_id}` 这行存在，不看它的
    status——留着一个用户根本没看到的 pending，24 小时内仍可被执行，
    而且一直占着"待确认"，模型会以为自己在等一个不会来的答复。
    """
    from agent.push import AgentPusher
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from pathlib import Path
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "cc.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))

    class _BoomNtfy:
        def publish(self, msg):
            raise RuntimeError("通道挂了")

    conn.execute(
        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, fallback,"
        " market) VALUES (?,?,?,?,?,?,?)",
        (clock.now().isoformat(), "event", "x", 1, "speak", 0, "cn_main"))
    conn.commit()
    turn_id = conn.execute("SELECT max(id) FROM agent_turn").fetchone()[0]

    pusher = AgentPusher(conn, _BoomNtfy(), cfg, clock)
    out = pusher.confirm_card(turn_id, {"tool": "mcp_add_watch", "args": {"code": "sh600519"}})
    assert out is None, "前提不成立：发送应当失败"

    status = conn.execute("SELECT pending_status FROM agent_turn WHERE id=?",
                          (turn_id,)).fetchone()[0]
    assert status != "pending", (
        "确认卡没发出去，却把回合标成 pending：用户看不到这张卡，24 小时内它仍可被执行")


def test_silent_turn_confirm_card_explains_why(tmp_path):
    """**沉默回合的确认卡必须带上理由**。

    `speak=false` 时不推正文，确认卡就是用户唯一看到的东西。原来卡上只有一行
    "加入自选 sh600519"，没有任何理由——用户不知道该不该点，只能无脑"忽略"。
    """
    from agent.push import action_desc

    desc = action_desc({"tool": "mcp_add_watch", "args": {"code": "sh600519"}},
                       "这只票连续三天贴顶尖但一直没进池")
    assert "理由" in desc, f"确认卡没有带理由：{desc!r}"
    assert "连续三天贴顶尖" in desc
    # 没有理由时不能凭空造一个"理由："
    assert "理由" not in action_desc({"tool": "mcp_add_watch",
                                      "args": {"code": "sh600519"}}, "")


def test_turn_deadline_allows_at_least_two_llm_calls():
    """**回合 deadline 必须够两次 LLM 调用**，否则每个回合都注定超时。

    一个回合至少调用两次模型：第一次决定查什么、拿到工具结果后再出决策。
    deadline 只够一次调用时，每轮都在"还没等回来就到点"上被掐断。

    这个不变式原来根本不成立：`EVENT_DEADLINE_S=25` 而单次上限 20 秒，
    25 < 20×2。中转站排队一超过 20 秒，**整个交易日 100% 回合超时**
    （实测单次最少 23 秒，连只回 1 个 token 的请求也是）。
    """
    from agent import main as m
    from core.config import load_config
    from pathlib import Path

    call_s = load_config(Path("config")).llm.timeouts.agent_call_s
    assert m.EVENT_DEADLINE_S >= call_s * 2, (
        f"事件回合 deadline {m.EVENT_DEADLINE_S}s < 单次调用 {call_s}s × 2："
        "回合根本没有机会跑完两轮")
    assert m.OTHER_DEADLINE_S >= call_s * 2, (
        f"心跳回合 deadline {m.OTHER_DEADLINE_S}s < 单次调用 {call_s}s × 2")
    assert m.OTHER_DEADLINE_S >= m.EVENT_DEADLINE_S, (
        "心跳/闹钟回合的 deadline 不该比事件回合更紧")


def test_no_deadline_still_terminates_by_rounds():
    """**不设 deadline 也不能无限跑**：轮数是真正的界。

    deadline 默认 0（不设上限）来自一次生产故障——上游网关排队时每轮要
    23–31 秒，任何固定 deadline 迟早被正常回合超过去，然后整天回合报废。
    安全性靠 `rounds_budget`：每一轮都会消耗掉一格，跑完必然退出。

    这里断言「三层约束」的取值语义，而不是某个具体秒数。
    """
    from agent.loop import _call_timeout
    import time

    from agent.loop import SAFETY_DEADLINE_S

    started = time.monotonic() - 1000          # 假装回合已经跑了 1000 秒
    # 都不设业务上限 → 落回兜底硬上限（**不是 None**：None 会永久挂住）
    assert _call_timeout(0, 0, started) == SAFETY_DEADLINE_S
    assert _call_timeout(0, None, started) == SAFETY_DEADLINE_S
    assert _call_timeout(None, None, started) == SAFETY_DEADLINE_S
    assert SAFETY_DEADLINE_S >= 600, "兜底上限太小，会误杀慢但正常的回合"
    # 只设单次上限
    assert _call_timeout(40, 0, started) == 40
    # 只设回合 deadline：用剩余时间，且不会算成负数
    assert 990 <= _call_timeout(0, 2000, started) <= 1000, "应当用剩余时间"
    assert _call_timeout(0, 500, started) == 1.0, "到点后至少给 1 秒，不能是 0/负数"
    # 两者都设，取小的
    assert _call_timeout(40, 2000, started) == 40
    assert _call_timeout(300, 2000, started) == 300


def test_safety_deadline_is_shorter_than_watchdog_stale():
    """兜底 deadline 必须**明显小于** watchdog 的判死阈值。

    两者都设 30 分钟时有个隐蔽问题：watchdog 的 `agent_stalled` 会先触发
    （15 分钟无新回合 → P1 告警），而回合自己还没收尾——用户收到"调度卡死"，
    实际只是上游慢。让回合先在 10 分钟时自己结束并记一行 `timeout`，
    证据更准确，也不会误报"进程卡死"。

    另一头也不能太小：那等于变相恢复固定超时，又回到"慢但正常被判死"的坑。
    实测上游最慢 31 秒，兜底必须是它的若干倍。
    """
    from agent.loop import SAFETY_DEADLINE_S
    from api.watchdog import AGENT_TURN_STALE_S
    from llm.client import SAFETY_TIMEOUT_S
    from chat.session import SAFETY_TIMEOUT_S as CHAT_SAFETY

    assert SAFETY_DEADLINE_S < AGENT_TURN_STALE_S, (
        f"兜底 deadline {SAFETY_DEADLINE_S}s 不小于 watchdog 判死阈值 "
        f"{AGENT_TURN_STALE_S}s：watchdog 会先报「卡死」")
    assert SAFETY_TIMEOUT_S == CHAT_SAFETY, "盯盘与对话的单次兜底应当一致"
    # 兜底要显著大于实测最慢（31 秒），否则会误杀正常调用
    assert SAFETY_TIMEOUT_S >= 31 * 5, "单次兜底太小，会误杀慢但正常的调用"
    # 但不该大到失去意义（最坏 = 单次兜底 × 轮数，不能超过太久）
    assert SAFETY_TIMEOUT_S <= 900, "单次兜底过大，卡住时恢复太慢"


def test_turn_budget_comes_from_config(tmp_path):
    """**回合预算必须真的从 YAML 读**——不能是死配置。

    这两段以前是死配置：真正的值写死在 `agent/main.py` 的常量里，运维改
    `config/agent.yaml` 完全不会有任何效果。而故障排查时第一反应恰恰是查 YAML，
    于是拿到的是假信息。用户明确要求"改成可配置参数"，这里把线接上。

    断言的是**端到端**：改配置 → 构造 AgentMain → 实例上的预算变了。
    """
    from agent.main import AgentMain
    from core.config import load_config
    from core.clock import FixedClock
    from core.db import connect, migrate
    from pathlib import Path
    from tests.helpers import SH
    from datetime import datetime
    import shutil

    src = Path("config")
    dst = tmp_path / "cfg"
    shutil.copytree(src, dst)
    yaml_path = dst / "agent.yaml"
    text = yaml_path.read_text(encoding="utf-8")
    # 改成一组**不同于兜底默认**的值，确保读到的确实来自配置
    text = text.replace("""event:
  rounds: 3
  deadline_s: 0""", """event:
  rounds: 2
  deadline_s: 77""")
    text = text.replace("""heartbeat_turn:
  rounds: 6
  deadline_s: 0""", """heartbeat_turn:
  rounds: 5
  deadline_s: 88""")
    yaml_path.write_text(text, encoding="utf-8")

    cfg = load_config(dst)
    conn = connect(tmp_path / "b.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None
            self.llm = None
            self.budget = None

    m = AgentMain(_Deps(), clock)
    assert (m.event_rounds, m.event_deadline) == (2, 77.0), (
        f"事件回合预算没从配置读：拿到的是 {(m.event_rounds, m.event_deadline)}")
    assert (m.other_rounds, m.other_deadline) == (5, 88.0), (
        f"心跳回合预算没从配置读：拿到的是 {(m.other_rounds, m.other_deadline)}")


async def test_budget_exhausted_does_not_rerun_alarms(tmp_path):
    """**预算耗尽后不能再空转跑闹钟**——这是一次真实事故。

    现场：`release_alarm()` 把失败闹钟退回 `pending`，`due_alarms()` 返回所有
    `due_at <= now` 的行，而 `_once()` 每 2 秒轮询一次。于是一条已过期的闹钟
    陷入「到期 → 认领 → 失败 → 退回 → 2 秒后又到期」的死循环。
    失败原因是「日预算已用完」——当天不可能恢复，循环一直转到收盘。

    结果：一个交易日内写了 **17885 行** `agent_turn`，全是
    `rounds=0, latency_ms=0` 的空转记录（根本没调模型），
    把日志页和 `agent_turn` 表彻底冲垮，真正的告警淹没在里面。

    修复：预算耗尽时 `_once()` 直接跳过闹钟循环。
    """
    from agent.main import AgentMain
    from agent.schedule import schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "bud.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 10, 30, 10, 30, tzinfo=SH))
    # 一条已到期的闹钟
    schedule_alarm(conn, turn_id=1, due_at=clock.now().isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=clock.now())

    # **必须用真实的 Deps**（第四轮评审）：原来手写的 `_Deps` 没有 `render`/`llm`，
    # 变异后 `_run` 一进去就 `deps.render` → `AttributeError`，断言根本没执行——
    # 红的理由不对，等于另一种假绿（同 S-a 的形状：手设状态绕过生产路径）。
    # 现在给全依赖，让「门坏了」时 `_run` 真的跑起来并写出 alarm 行，红在断言本身上。
    from agent.context import Rendered
    from agent.loop import Deps
    from llm.budget import Budget
    from llm.tools import ToolRegistry

    class _SilentLlm:
        async def chat(self, *a, **k):
            from types import SimpleNamespace
            return SimpleNamespace(content="", tool_calls=[
                {"id": "c1", "function": {"name": "emit_decision", "arguments":
                 '{"speak": false, "body": "", "why_silent": "无事"}'}}],
                attempts=1, usage=None)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_SilentLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    # **从库把额度写到用完**（v0.2.100 的生产路径）。
    # 手设 `main.budget_exhausted = True` 会被 `_once()` 开头的
    # `_budget_exhausted_now()` 覆盖 —— 那正是第 7 次假绿的形状。
    _exhaust_budget(conn, clock)
    main._last_day = clock.today()
    main.next_heartbeat_at = clock.now() + timedelta(hours=1)   # 避开心跳路径
    # 开盘回合先占掉：本测试只关心闹钟，不该被 09:26 之后的开盘回合干扰
    conn.execute("INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
                 " fallback, market) VALUES (?,?,?,?,?,?,?)",
                 (clock.now().isoformat(), "open", "占位", 1, "silent", 0, "cn_main"))
    conn.commit()

    # 只看闹钟回合的增量：占位行与别的心跳行不该混进断言
    def alarm_turns():
        return conn.execute(
            "SELECT count(*) FROM agent_turn WHERE wake_kind = 'alarm'").fetchone()[0]

    before = alarm_turns()
    await main._once()
    after = alarm_turns()

    assert after == before, (
        f"预算耗尽后仍然跑了 {(after - before)} 个空转闹钟回合："
        "这正是生产事故里一天 17885 行的来源")


async def test_stale_alarms_from_previous_day_are_cancelled(tmp_path):
    """**跨交易日的 pending 闹钟必须作废**，不能隔天补跑。

    闹钟的语义是"过 N 分钟回来看看这个价位"——价位语境当天有效。隔天补跑
    昨天没跑成的回访，看到的是新一天的行情、回答的是昨天的问题。

    更糟的是它们会**一次性全部到期**：agent 停摆半天后，积累的十几条闹钟会在
    同一秒被 `due_alarms()` 全部取出，连跑十几个回合烧光预算，再推一串过时判断
    给用户。`jobs/cleanup.py` 只处理 3 天前的，救不了"昨天积压、今天开盘"这个
    最常见的情形。

    现场数据：2026-11-19 收盘时 16 条 pending 闹钟全部过期 2–3 小时，
    最早那条还是 11-18 排的——次日开盘会同时到期。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "stale.db")
    migrate(conn)
    today = datetime(2026, 11, 19, 9, 20, tzinfo=SH)
    clock = FixedClock(today)

    # 昨天排的、今天已过期的一条；今天刚排的一条有效闹钟
    yesterday = (today - timedelta(days=1)).replace(hour=14, minute=1)
    schedule_alarm(conn, turn_id=1, due_at=yesterday.isoformat(), market="cn_main",
                   target="sh600519", note="昨天的回访", now=yesterday)
    fresh_due = today + timedelta(minutes=30)
    schedule_alarm(conn, turn_id=2, due_at=fresh_due.isoformat(), market="cn_main",
                   target="sh600161", note="今天的回访", now=today)

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None
            self.llm = None
            self.budget = None
            self.alert = lambda *a, **k: None
            self.conn_factory = lambda: conn

    main = AgentMain(_Deps(), clock)
    # 作废不再挂在 `heartbeat_housekeeping()` 上：那个方法只在心跳到期时跑，
    # 进程启动头一两分钟不会执行，昨天的闹钟会先开跑（已用真实路径复现）。
    main.sweep_stale_alarms(clock.now())

    rows = dict(conn.execute("SELECT note, status FROM agent_schedule").fetchall())
    assert rows["昨天的回访"] == "cancelled", "跨交易日的闹钟没有作废，明天开盘会补跑昨天的判断"
    assert rows["今天的回访"] == "pending", "今天的闹钟被误杀了"
    assert [a["note"] for a in due_alarms(conn, today)] == [], "过期闹钟仍会被取出"


async def test_stale_alarms_are_cancelled_before_the_alarm_loop(tmp_path):
    """**顺序很关键**：跨日作废必须发生在闹钟循环之前。

    `heartbeat_housekeeping()` 在心跳分支里跑，而闹钟循环在它之后——这个顺序是
    "昨天积压的十几条不会在开盘第一秒全部开跑"的唯一保证。把作废挪到闹钟循环
    之后，两条独立测试（作废测试 + 预算跳过测试）各自都还是绿的，只有这条会红。

    **必须让心跳回合真的成功**（用真实 `Budget` + 假 LLM）：心跳若因预算不足
    提前返回，会顺手把 `budget_exhausted` 置真，于是闹钟循环本来就被跳过——
    那样无论顺序对不对都看不到差异，测试就成了假绿。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from agent.schedule import schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.agent.test_loop import FakeLlm
    from tests.agent.test_shadow_and_drill import FakeNtfy, _silent
    from agent.push import AgentPusher
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "order.db")
    migrate(conn)
    open_day = datetime(2026, 11, 20, 9, 15, tzinfo=SH)   # 次日开盘前第一次心跳
    clock = FixedClock(open_day)

    # 昨天积累的两条过期闹钟
    for i, note in enumerate(("昨 1", "昨 2")):
        due = (open_day - timedelta(days=1)).replace(hour=14, minute=i)
        schedule_alarm(conn, turn_id=1, due_at=due.isoformat(), market="cn_main",
                       target="sh600519", note=note, now=due)

    llm = FakeLlm([_silent("盘前无变化"), _silent("回访完成")])
    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=llm,
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=AgentPusher(conn, FakeNtfy(), cfg, clock),
                westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    # **不要手动设 `next_heartbeat_at`**：真实初始化留的是 None，`_once()` 会把它
    # 设成 `next_heartbeat(now)`——09:15 时给的是 09:17，于是这一轮心跳**不到期**。
    # 早期版本这条测试手动设成 `open_day` 让心跳立刻到期，反而掩盖了真实缺陷：
    # 把作废逻辑放进 `heartbeat_housekeeping()` 时测试照样绿，而生产会在启动后
    # 的头 2 分钟里让昨天的闹钟开跑（已用真实路径复现）。
    main._last_day = clock.today()

    await main._once()

    assert main.budget_exhausted is False, "前提不成立：心跳因预算不足提前返回了"
    assert conn.execute(
        "SELECT count(*) FROM agent_turn WHERE wake_kind = 'alarm'").fetchone()[0] == 0, (
        "昨天的闹钟在开盘第一时间就跑起来了：作废与闹钟循环的顺序不对")
    statuses = [r[0] for r in conn.execute("SELECT status FROM agent_schedule")]
    assert statuses == ["cancelled", "cancelled"], f"过期闹钟没有作废：{statuses}"


async def test_sweep_keeps_todays_alarms_even_if_late(tmp_path):
    """**作废判据是日期，不是"迟了多久"**（v0.2.90 修的 M3）。

    上一版用 `now - 1 小时` 当阈值，会误杀两类**最该跑**的闹钟（评审实测）：

    · 昨天排的、今天 09:20 的回访 —— 进程 10:30 才拉起（重启/盘后补拉）
    · 09:30 的正常回访 —— 盘中短暂重启，10:40 才恢复

    这两条的日期都是今天、语境完全有效，只是执行晚了。真正该杀的只有
    "日期属于更早交易日"的陈货：隔天回答的是昨天的问题。

    顺带钉住另一个坑：原来 `max(当天零点, now-1h)` 里零点分支是死代码
    （盘中 `now-1h` 恒晚于零点），写着两条判据实际只有一条在跑。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "sweep.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 40, tzinfo=SH)      # 盘中重启，10:40 才恢复

    cases = {
        "昨天的陈货": datetime(2026, 11, 18, 14, 1, tzinfo=SH),
        "今天迟到 70 分钟（昨排今开）": datetime(2026, 11, 19, 9, 30, tzinfo=SH),
        "今天迟到 10 分钟（正常）": datetime(2026, 11, 19, 10, 30, tzinfo=SH),
        "今天稍后到期": datetime(2026, 11, 19, 11, 0, tzinfo=SH),
    }
    for note, due in cases.items():
        schedule_alarm(conn, turn_id=1, due_at=due.isoformat(), market="cn_main",
                       target="sh600519", note=note, now=due)

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = FixedClock(now)

    cancelled = AgentMain(_Deps(), FixedClock(now)).sweep_stale_alarms(now)

    rows = dict(conn.execute("SELECT note, status FROM agent_schedule").fetchall())
    assert rows["昨天的陈货"] == "cancelled", "跨日的陈货没作废，明天开盘会补跑昨天的判断"
    assert cancelled == 1, f"只该作废 1 条，实际 {cancelled}"
    for note in ("今天迟到 70 分钟（昨排今开）", "今天迟到 10 分钟（正常）",
                 "今天稍后到期"):
        assert rows[note] == "pending", f"今天的闹钟被误杀了：{note}"

    # **作废必须留下原因**（2026-12-11）：生产库 7 天内 103 条 `cancelled` 全是
    # NULL —— 能看出"没跑"，看不出"为什么没跑"。这条崩溃排查时最想知道的恰恰
    # 是后者，而 sweep 与 cleanup 都把原因留空了。
    reason = conn.execute("SELECT cancelled_reason FROM agent_schedule WHERE note = ?",
                          ("昨天的陈货",)).fetchone()[0]
    assert reason and "跨交易日" in reason, \
        f"作废没写原因（{reason!r}）—— 事后无法回答「为什么没跑」"


def test_release_alarm_exhausted_records_why(tmp_path):
    """重试次数用尽转 `cancelled` 时**必须写下原因**。

    这条路径是静默的：没有通知、没有日志，只有 `attempts` 变到 3。
    生产上 attempts>0 的 cancelled 暂时为 0，但代码里它同样把
    `cancelled_reason` 留空——第一次真发生时就又是一条没法解释的记录。
    """
    from agent.schedule import ALARM_MAX_ATTEMPTS, release_alarm, schedule_alarm
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    conn = connect(tmp_path / "r.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 0, tzinfo=SH)
    alarm_id = schedule_alarm(conn, turn_id=1, due_at=now.isoformat(),
                              market="cn_main", target="sh600519",
                              note="回访", now=now)

    for _ in range(ALARM_MAX_ATTEMPTS):
        conn.execute("UPDATE agent_schedule SET status = 'fired' WHERE id = ?",
                     (alarm_id,))
        conn.commit()
        release_alarm(conn, alarm_id, now=now, backoff_s=1)

    status, reason = conn.execute(
        "SELECT status, cancelled_reason FROM agent_schedule WHERE id = ?",
        (alarm_id,)).fetchone()
    assert status == "cancelled", "重试用尽后没转 cancelled"
    assert reason and "重试" in reason, (
        f"重试用尽转 cancelled 却没写原因（{reason!r}）—— "
        f"这条路径没有任何通知，原因字段是唯一的线索")


async def test_housekeeping_actually_persists(tmp_path):
    """**`heartbeat_housekeeping()` 的两条 UPDATE 必须真的落库**。

    抽 `sweep_stale_alarms()` 时，把原来函数末尾的 `conn.commit()` 一起搬走了——
    两条 UPDATE 于是在事务里悬着，连接关闭时被隐式回滚，**没有任何报错**：
    escalated 事件永不回收、确认卡永不过期。

    这类"忘了 commit"用普通断言抓不到（同一连接里查得到未提交的数据），
    必须另开一个连接去查。
    """
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    db = tmp_path / "hk.db"
    conn = connect(db)
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)

    # 一条早就该回收的 escalated 事件
    old_ts = (now - timedelta(minutes=90)).isoformat()
    conn.execute(
        "INSERT INTO event_log(ts, trade_date, market, kind, scope, target, payload,"
        " salience, escalated, agent_status, escalated_at, dedupe_key)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (old_ts, "20261119", "cn_main", "price", "target", "sh600519", "{}",
         1.0, 1, "escalated", old_ts, "k1"))
    # 一张早就该过期的确认卡（确认卡的有效期是 24 小时，比事件回收的 30 分钟长得多）
    card_ts = (now - timedelta(hours=30)).isoformat()
    conn.execute(
        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
        " fallback, market, pending_status) VALUES (?,?,?,?,?,?,?,?)",
        (card_ts, "heartbeat", "卡", 1, "silent", 0, "cn_main", "pending"))
    conn.commit()

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.conn_factory = lambda: db

    AgentMain(_Deps(), clock).heartbeat_housekeeping()

    # **另开连接查**：同连接能看到未提交的改动，测不出漏 commit
    fresh = connect(db)
    status = fresh.execute("SELECT agent_status FROM event_log").fetchone()[0]
    pending = fresh.execute("SELECT pending_status FROM agent_turn").fetchone()[0]
    assert status == "pending_retry", f"escalated 事件没被回收（状态 {status}）：housekeeping 少了 commit"
    assert pending == "expired", f"确认卡没被标记过期（状态 {pending}）：housekeeping 少了 commit"


async def test_event_retry_terminates_via_gave_up(tmp_path):
    """**事件重试路径的死循环防线是 `gave_up` 两振出局，不是心跳节奏。**

    闹钟死循环的根因是「失败→退回→立刻又到期」没有任何终止条件。
    事件路径不一样：`journal.record` 记住第一次失败（`new → pending_retry`），
    第二次再失败就转 `gave_up`，从此不再被取出。

    这条测试钉住的是**那个终止条件**。第一版把它写成"事件重试只在心跳分支里跑"，
    结果把 `_pending_retry()` 挪到心跳分支外，测试照样绿——因为真正拦住循环的是
    `gave_up`，迁移心跳位置并不会让循环失控。测错了防线就是假绿。

    所以这里直接断言：不管跑多少轮，事件最终都落到 `gave_up`，且回合总数有上界。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "ev.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)
    for i in range(10):
        conn.execute(
            "INSERT INTO event_log(ts, trade_date, market, kind, scope, target, payload,"
            " salience, escalated, agent_status, dedupe_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (now.isoformat(), "20261119", "cn_main", "price", "target", "sh600519",
             '{"kind":"price"}', 3.0, 0, "new", f"k{i}"))
    conn.commit()

    class _BoomLlm:
        async def chat(self, *a, **k):
            raise RuntimeError("LLM 挂了")

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_BoomLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    # 这条测的是"积压逐轮消化"，**不是**预算耗尽路径：不写满额度。
    # 原来它手设 `budget_exhausted=True`，v0.2.100 之后那会被库推导覆盖——
    # 也说明它当初设那个变量是为了别的目的，不是本意。

    # 逼着心跳每轮都到期，让事件重试路径**每轮都真的跑一次**
    counts = []
    for _ in range(8):
        before = conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
        main.next_heartbeat_at = main.clock.now()      # 心跳立即到期
        await main._once()
        after = conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
        counts.append(after - before)

    statuses = dict(conn.execute(
        "SELECT agent_status, count(*) FROM event_log GROUP BY agent_status"))
    assert statuses == {"gave_up": 10}, (
        f"事件没有收敛到 gave_up（{statuses}）："
        "两振出局的终止条件失效了，这就是闹钟死循环的同一形状")

    # **必须有上界**：10 条事件最多 2 振 = 20 个回合，不能随轮数线性增长。
    # 每轮那个固定的 +1 是心跳自己的回合（`trigger_id IS NULL`），不是事件重试。
    assert sum(counts) <= 30, (
        f"8 轮共写了 {sum(counts)} 个回合，事件重试没有终止：{counts}")
    # 最后一轮只该有心跳回合，不该再有带事件的重试回合
    last = conn.execute(
        "SELECT trigger_id FROM agent_turn ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert last is None, (
        f"最后一轮仍有事件重试回合（trigger_id={last}）：循环没有收敛，counts={counts}")


async def test_budget_exhausted_alarm_is_cancelled_not_requeued(tmp_path):
    """**预算耗尽取消闹钟的路径必须有断言级测试**（评审 M1）。

    原来的 `test_budget_exhausted_does_not_rerun_alarms` 只覆盖"跳过闹钟循环"，
    而 `_run()` 里"预算耗尽 → cancelled 而不是 release_alarm"这一条**没有任何测试**：
    把 `exhausted` 改回 `False`（恢复事故形态）跑全量仍然全绿。

    这里走真实 `_run()`：预算耗尽的结果 → 闹钟必须 `cancelled`，
    且**不能**退回 `pending`（那正是每 2 秒重跑一次的源头）。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from agent.context import Rendered
    from agent.loop import Deps
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "bx.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)
    schedule_alarm(conn, turn_id=1, due_at=now.isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=now)
    alarm = due_alarms(conn, now)[0]
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()

    class _BoomLlm:
        async def chat(self, *a, **k):
            raise RuntimeError("不该被调用")

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_BoomLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    # **额度写满**（从库推导，v0.2.100 起的生产路径）。
    # 上限必须是**有限**值：`(0, 0)` 现在是"不限"（v0.2.256），不是"已用尽"。
    _exhaust_budget(conn, clock)

    main = AgentMain(deps, clock)
    await main._run(main._trigger("alarm", rounds=3, deadline=0,
                                  alarm_id=alarm["id"], target="sh600519",
                                  note="回访"))

    status, fired_turn = conn.execute(
        "SELECT status, fired_turn FROM agent_schedule WHERE id = ?",
        (alarm["id"],)).fetchone()
    assert status == "cancelled", (
        f"预算耗尽后闹钟状态是 {status!r}：退回 pending 就是每 2 秒重跑一次的死循环")
    assert fired_turn is None
    assert due_alarms(conn, now) == [], "预算耗尽的闹钟又被排回队列了"


async def test_heartbeat_advances_even_when_a_post_journal_step_raises(
        tmp_path, monkeypatch):
    """**心跳的下一跳必须在跑回合之前推进**（评审 S2，最严重的一条新发现）。

    `_run` 的顺序是「跑回合 → 记日志 → 推送/确认卡/排闹钟」。任何一步抛异常都会
    被 `run()` 吞掉（只发个 alert 继续循环）。原来 `self.next_heartbeat_at = nxt`
    写在 `await self._run(...)` **之后**，于是只要**日志写成功之后**炸一次，
    下一跳就永远不推进 —— `now >= next_heartbeat_at` 恒成立，**每 2 秒跑一次
    心跳回合**。这与 11-19 那 17998 行是完全相同的形状，只是触发器不同。

    **必须让日志写成功之后再炸**：LLM 自己抛异常会被 `run_with_deadline` 转成
    `error` 结果、`journal_record` 照常写库、`_run` 正常返回——那种情况下
    测试根本看不到差异（我第一版就是这么写的，改回旧实现照样绿）。
    这里用 `schedule_next` 回合 + 打桩 `schedule_alarm` 制造"记账后抛异常"。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.agent.test_loop import Step, ToolCall
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "hb.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)

    class _ScheduleLlm:
        """返回一个排了闹钟的回合 —— 记账之后才会执行 `schedule_alarm`。"""

        async def chat(self, messages, tools=None, max_tokens=None, timeout_s=None,
                       deduct=None, est_in=0, on_attempt=None):
            from types import SimpleNamespace

            step = Step(tool_calls=[ToolCall("emit_decision", {
                "speak": False, "body": "", "why_silent": "等下次",
                "schedule_next": 30, "schedule_note": "回访"})])
            return SimpleNamespace(content=step.content, tool_calls=step.tool_calls,
                                   attempts=1, usage=step.usage)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_ScheduleLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now            # 心跳立即到期

    def _boom(*a, **k):
        raise RuntimeError("排闹钟阶段炸了（记账已经成功）")

    monkeypatch.setattr("agent.main.schedule_alarm", _boom)

    before = main.next_heartbeat_at
    try:
        await main._once()
    except Exception:                       # noqa: BLE001 —— `run()` 会在外层吞掉
        pass

    # 前提：这一轮确实记账了（否则测的就不是"记账后抛异常"）
    assert conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0] == 1, \
        "前提不成立：日志没写成功，测的不是 post-journal 阶段"
    assert main.next_heartbeat_at > before, (
        f"记账之后炸了一次，下一跳就没推进（仍是 {before}）："
        "`now >= next_heartbeat_at` 恒成立，会每 2 秒重跑一次——"
        "这就是 11-19 那 17998 行的同一形状")

    # 再跑一轮：不该又触发心跳（否则就是循环）
    nxt = main.next_heartbeat_at
    try:
        await main._once()
    except Exception:                       # noqa: BLE001
        pass
    assert main.next_heartbeat_at == nxt, "第二跳又触发了：心跳在异常后仍然每轮重跑"


async def test_open_turn_has_attempt_cap(tmp_path, monkeypatch):
    """**开盘回合也要有次数上限**（评审 S2 的同源问题）。

    `_open_turn_done()` 判断"当天有没有 open 行"。回合若在 `journal_record`
    **之前**就失败（磁盘满、写锁超时、连接被关），那一行永远写不出来 ——
    `now >= OPEN_TURN_AT` 恒成立，于是每 2 秒重跑一次开盘回合。
    心跳可以靠"推进下一跳"解决，开盘回合没有下一跳，只能用当日尝试次数兜住。

    **必须让记账本身失败**：LLM 抛异常会被 `run_with_deadline` 转成 `error` 结果、
    日志照常落库、`_open_turn_done()` 随即为真——那种情况下有没有次数上限都一样，
    测试看不到差异（我第一版就是这么写的，去掉上限照样绿）。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import OPEN_TURN_MAX_ATTEMPTS, AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "open.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 9, 40, tzinfo=SH)      # 过了 09:26
    clock = FixedClock(now)

    class _SilentLlm:
        async def chat(self, *a, **k):
            from types import SimpleNamespace

            return SimpleNamespace(content="", tool_calls=[
                {"id": "c1", "function": {"name": "emit_decision", "arguments":
                 '{"speak": false, "body": "", "why_silent": "无事"}'}}],
                attempts=1, usage=None)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_SilentLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now + timedelta(hours=1)   # 心跳不在窗口内

    attempts = {"n": 0}

    def _boom(*a, **k):
        attempts["n"] += 1
        raise RuntimeError("记账失败（磁盘满/写锁超时）")

    monkeypatch.setattr("agent.main.journal_record", _boom)

    for _ in range(10):                     # 模拟 20 秒的轮询
        try:
            await main._once()
        except Exception:                   # noqa: BLE001
            pass

    assert attempts["n"] <= OPEN_TURN_MAX_ATTEMPTS, (
        f"开盘回合试了 {attempts['n']} 次（上限 {OPEN_TURN_MAX_ATTEMPTS}）："
        "记账失败时会每 2 秒重跑一次，直到收盘")
    assert main._open_attempts == OPEN_TURN_MAX_ATTEMPTS


async def test_timeout_turn_releases_the_alarm(tmp_path):
    """**超时回合也要把闹钟退回去**（评审 L2）。

    原来只有 `error`/`invalid` 会退，超时回合把闹钟永久留在 `fired`：
    模型说的"我 30 分钟后回来看"就静默作废，与最初那个"失败即永久丢失"
    是同一个毛病。`release_alarm` 的 docstring 本来就写明了
    "LLM 挂掉/预算耗尽/**超时**"，实现只覆盖了前两种。

    现在它有 60 秒退避与 3 次上限，退回不会成环。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "to.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)
    schedule_alarm(conn, turn_id=1, due_at=now.isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=now)
    alarm = due_alarms(conn, now)[0]
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()

    from types import SimpleNamespace

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None

    main = AgentMain(_Deps(), clock)

    from agent.decision import TurnDecision
    from agent.loop import TurnResult

    async def _fake_run_with_deadline(*a, **k):
        return TurnResult(decision=TurnDecision.timeout("回合超时"),
                          rounds=1, tool_calls=[], rendered=None,
                          usage=None, fallback=0, latency_ms=30000,
                          why="回合超时")

    import agent.main as m_mod
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _fake_run_with_deadline)
        await main._run(main._trigger("alarm", rounds=3, deadline=0,
                                      alarm_id=alarm["id"], target="sh600519",
                                      note="回访"))

    status, attempts = conn.execute(
        "SELECT status, attempts FROM agent_schedule WHERE id = ?",
        (alarm["id"],)).fetchone()
    assert status == "pending", (
        f"超时之后闹钟停在 {status!r}：这次回访被永久丢弃了（L2）")
    assert attempts == 1
    later = now + timedelta(seconds=61)
    assert [a["id"] for a in due_alarms(conn, later)] == [alarm["id"]]


async def test_next_day_alarm_survives_the_sweep(tmp_path):
    """**盘后排的"次日回访"不能被作废**——它是最常见的一种合法闹钟。

    15:10 收盘后模型说"明天开盘再看"，`due_at` 是**次日**。按日期判据
    `substr(due_at,1,10) < 今天` 而今天还是"排闹钟那天"，所以次日回访
    自然保留。这条测试把那层保护钉住：如果有人把判据改成
    `due_at < 今天零点` 之外的东西（比如"只留今天到期的"），立刻会红。

    生产核查：库里 `due_at` 全部是 ISO 文本（`typeof='text'`，长度 ≥ 25，
    格式异常 0 条），`substr(due_at,1,10)` 稳定取到日期。
    """
    from agent.main import AgentMain
    from agent.schedule import schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "next.db")
    migrate(conn)
    after_close = datetime(2026, 11, 19, 15, 10, tzinfo=SH)

    tomorrow_0900 = datetime(2026, 11, 20, 9, 20, tzinfo=SH)
    schedule_alarm(conn, turn_id=1, due_at=tomorrow_0900.isoformat(), market="cn_main",
                   target="sh600519", note="明天开盘看", now=after_close)
    # 一条真正该走的陈货做对照
    old = datetime(2026, 11, 18, 14, 1, tzinfo=SH)
    schedule_alarm(conn, turn_id=2, due_at=old.isoformat(), market="cn_main",
                   target="sh600161", note="前天的陈货", now=old)

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = FixedClock(after_close)

    cancelled = AgentMain(_Deps(), FixedClock(after_close)).sweep_stale_alarms(after_close)
    rows = dict(conn.execute("SELECT note, status FROM agent_schedule").fetchall())
    assert rows["明天开盘看"] == "pending", "次日回访被误杀了——这是最常见的合法闹钟"
    assert rows["前天的陈货"] == "cancelled"
    assert cancelled == 1


async def test_housekeeping_failure_does_not_stall_the_scheduler(tmp_path, monkeypatch):
    """**家务失败不能让整个调度停摆**（评审 M-a）。

    `heartbeat_housekeeping()` 要写两张表并 commit，正是"磁盘满/写锁超时"会炸的地方。
    上一版把下一跳推进放在它**之后**：它一炸，`_once()` 整体抛给 `run()` 吞掉，
    心跳、闹钟、开盘回合**全部**停摆——不写垃圾行，但比写了更糟（什么都不发生，
    只有 15 分钟后 `agent_stalled` 会报）。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "hk2.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)

    class _SilentLlm:
        async def chat(self, *a, **k):
            from types import SimpleNamespace

            return SimpleNamespace(content="", tool_calls=[
                {"id": "c1", "function": {"name": "emit_decision", "arguments":
                 '{"speak": false, "body": "", "why_silent": "无事"}'}}],
                attempts=1, usage=None)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_SilentLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now

    def _boom():
        raise RuntimeError("磁盘满 / 写锁超时")

    monkeypatch.setattr(main, "heartbeat_housekeeping", _boom)

    before = main.next_heartbeat_at
    await main._once()                   # **不该抛**

    assert main.next_heartbeat_at > before, (
        "家务炸了，下一跳没推进：整个调度（心跳/闹钟/开盘）都会停摆到它能写库为止")


async def test_long_turn_does_not_cause_back_to_back_heartbeats(tmp_path, monkeypatch):
    """**回合比心跳间隔长时，不能让心跳背靠背**（评审 M-b）。

    下一跳必须"先推进"（S2），但 `nxt` 是用 `_once()` **开头**的 `now` 算的。
    回合跑几分钟后墙钟已经过去，`nxt` 往往已经过期，于是下一轮 `_once()`
    立刻又是一次心跳。评审实测同一段墙钟（09:15–11:15）心跳回合数：

        回合 60s → 37 次（旧顺序 27）    回合 130s → 34 次（旧 21）

    +37%~62%，全是白花的 token，还吃掉 `AGENT_TURN_CHURN_PER_HOUR` 的余量。
    修法是回合结束后按**墙钟**再补正一次（`next_heartbeat` 是纯函数，不会抛，
    所以不会重新引入 S2）。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "hb3.db")
    migrate(conn)
    start = datetime(2026, 11, 19, 10, 30, tzinfo=SH)

    class _SlowClock(FixedClock):
        """每次 `now()` 都往前走，模拟长回合消耗的真实墙钟。"""

        def __init__(self, t):
            super().__init__(t)
            self._t = t

        def now(self):
            self._t = self._t + timedelta(seconds=2)
            return self._t

        def advance(self, seconds):
            self._t = self._t + timedelta(seconds=seconds)

    clock = _SlowClock(start)

    class _SilentLlm:
        async def chat(self, *a, **k):
            from types import SimpleNamespace
            # 一个回合吃掉 180 秒（上游慢时的常态）
            clock.advance(180)
            return SimpleNamespace(content="", tool_calls=[
                {"id": "c1", "function": {"name": "emit_decision", "arguments":
                 '{"speak": false, "body": "", "why_silent": "无事"}'}}],
                attempts=1, usage=None)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_SilentLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = start

    await main._once()

    # 回合结束时刻 ≈ start + 180s（外加若干次 now() 的 2 秒步进）
    end = clock.now()
    assert main.next_heartbeat_at >= end, (
        f"回合跑完后下一跳（{main.next_heartbeat_at}）早于当前时刻（{end}）："
        "下一轮 _once() 会立刻再跑一次心跳，长回合下心跳背靠背")


async def test_heartbeat_reanchor_never_shortens_the_planned_gap(tmp_path):
    """**回合后的墙钟补正不能用 `next_heartbeat(now)` 直接覆盖**（第四轮自查）。

    `next_heartbeat` 的分档**不是单调的**：13:29 属 `_LOOSE`(600s) 档，
    `next_heartbeat(13:29)` = 13:39；回合一跑跨进 13:30 之后的 `_NORMAL`(300s) 档，
    `next_heartbeat(13:32)` = 13:37 —— **比原计划还早**。

    所以补正必须取 `max(已有, next_heartbeat(now))`。直接覆盖会把原本 10 分钟的
    间隔压缩成 8 分钟，长回合密集时就会叠出多余的心跳。

    上一版测试固定在 10:30（单档内，回合 180s < 间隔 300s），既跨不到分档，
    也造不出"变短"，所以**删掉 `max()` 它照样绿**——第四轮评审实测指出的。
    这里把时钟钉在**分档边界**上。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from agent.schedule import next_heartbeat
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "hb_bound.db")
    migrate(conn)
    # 13:29 在 _LOOSE(600s) 档；回合 180 秒后落进 13:32 的 _NORMAL(300s) 档
    start = datetime(2026, 11, 19, 13, 29, tzinfo=SH)
    planned = next_heartbeat(start)
    assert planned == datetime(2026, 11, 19, 13, 39, tzinfo=SH), (
        f"前提不成立：13:29 的下一跳应是 13:39，实际 {planned}")

    class _Clock(FixedClock):
        def __init__(self, t):
            super().__init__(t)
            self._t = t

        def now(self):
            self._t = self._t + timedelta(seconds=2)
            return self._t

        def advance(self, seconds):
            self._t = self._t + timedelta(seconds=seconds)

    clock = _Clock(start)

    class _SlowLlm:
        async def chat(self, *a, **k):
            from types import SimpleNamespace
            clock.advance(180)
            return SimpleNamespace(content="", tool_calls=[
                {"id": "c1", "function": {"name": "emit_decision", "arguments":
                 '{"speak": false, "body": "", "why_silent": "无事"}'}}],
                attempts=1, usage=None)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_SlowLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = start

    await main._once()

    assert main.next_heartbeat_at >= planned, (
        f"回合后的补正把下一跳从计划的 {planned} 提前到了 "
        f"{main.next_heartbeat_at}：跨分档时 `next_heartbeat` 会变短，"
        "必须用 max() 兜住，否则长回合下心跳被叠密")


async def test_rounds_exhausted_alarm_is_cancelled_not_retried(tmp_path):
    """**"轮数用尽"不该退回重试**（评审 M-c）。

    它与"回合超时"是两种完全不同的失败：

    · 回合超时 = 外部慢，隔 60 秒重试有意义；
    · 轮数用尽 = **模型自己在 6 轮内没有收敛**，再跑一遍必然同样用尽。

    评审实测退回重试的代价：3 次重试 ≈ **18 轮 LLM 调用**全烧在同一条没有收敛的
    闹钟上，最后一次转 `cancelled` 且**无任何通知**——用户以为"30 分钟后回来看"，
    实际静默丢了。现在直接 cancelled，明确记为放弃。

    原来的 `test_timeout_turn_releases_the_alarm` 只覆盖了「回合超时」，
    "轮数用尽也退回"这个决定没有任何测试表达。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "re.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)
    schedule_alarm(conn, turn_id=1, due_at=now.isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=now)
    alarm = due_alarms(conn, now)[0]
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()

    from types import SimpleNamespace

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None

    main = AgentMain(_Deps(), clock)

    from agent.decision import TurnDecision
    from agent.loop import ROUNDS_EXHAUSTED_WHY, TurnResult

    async def _fake(*a, **k):
        return TurnResult(decision=TurnDecision.timeout(ROUNDS_EXHAUSTED_WHY),
                          rounds=6, tool_calls=[], rendered=None, usage=None,
                          fallback=0, latency_ms=90000, why=ROUNDS_EXHAUSTED_WHY)

    import agent.main as m_mod
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _fake)
        await main._run(main._trigger("alarm", rounds=6, deadline=0,
                                      alarm_id=alarm["id"], target="sh600519",
                                      note="回访"))

    status = conn.execute("SELECT status FROM agent_schedule WHERE id = ?",
                          (alarm["id"],)).fetchone()[0]
    assert status == "cancelled", (
        f"轮数用尽后闹钟仍是 {status!r}：会再烧 2 次 × 6 轮 LLM，最后还是静默丢失")


async def test_backlog_of_alarms_is_drained_gradually(tmp_path):
    """**积压的同日闹钟不能在一轮里全部跑掉**（评审 M-d）。

    按日期作废保住了"同日迟到"的闹钟（对：语境有效），但也失去了原来
    "同日过期 1 小时"顺手提供的泄压。宕机到 13:00 恢复时，上午积压的十几条
    **同一轮全部到期**，`due_alarms()` 的 `LIMIT 10` 会一口取出 10 条；
    单条闹钟回合上限 6 轮、墙钟上限 600 秒——串行 10 条最坏 **100 分钟**连续回合，
    而这正是 `sweep_stale_alarms` docstring 里列为"要防的事故"那种形状。

    这里放 10 条同时到期的闹钟，断言单轮只跑 2 条（积压照样能被下一轮消化）。

    **v0.2.255 把积压时间挪进新鲜窗口**（12:20 排、13:00 恢复 = 迟到 40 分钟）：
    原来用「上午 9:30 排的、13:00 恢复」当场景，而那条线现在正好是**不再补跑**的
    一类（迟到超过 `ALARM_MAX_LATE_MIN` 的闹钟留给收盘补答，见
    `test_stale_alarm_not_fired.py`）。本测试要钉的是**每轮限量**，与新鲜度无关，
    所以只把场景改到窗口内，不改断言。
    """
    from agent.main import ALARM_MAX_PER_ONCE, AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "backlog.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 13, 0, tzinfo=SH)      # 午间短暂停摆，13:00 才恢复
    clock = FixedClock(now)
    for i in range(10):
        due = now.replace(hour=12, minute=20 + i)
        schedule_alarm(conn, turn_id=i + 1, due_at=due.isoformat(), market="cn_main",
                       target="sh600519", note=f"午间的回访{i}", now=due)
    assert len(due_alarms(conn, now)) == 10, "前提不成立：应当有 10 条同时到期"

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None
            # **必须给 budget**：`_budget_exhausted_now()` 读不到余额时
            # fail-closed 返回 True，会把闹钟全跳过——测试就测不到积压消化了。
            from llm.budget import Budget
            self.budget = Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock)

    main = AgentMain(_Deps(), clock)
    claimed = {"n": 0}

    async def _fake_run(trigger):
        # 只数闹钟回合：13:00 已过 09:26，开盘回合也会跑一次，别混进来
        if trigger.wake_kind == "alarm":
            claimed["n"] += 1

    main._run = _fake_run

    await main._once()
    assert claimed["n"] <= ALARM_MAX_PER_ONCE, (
        f"一轮跑了 {claimed['n']} 条闹钟回合（上限 {ALARM_MAX_PER_ONCE}）："
        "积压十几条时会连续烧掉上百轮 LLM")

    # 积压不会丢：下一轮还能继续消化
    main._alarm_swept_at = None
    await main._once()
    assert claimed["n"] > ALARM_MAX_PER_ONCE, "第二轮没有继续消化积压"


async def test_cross_day_new_events_are_marked_expired(tmp_path):
    """**跨日沉底的 `new` 事件要被显式收尾**。

    `poll()` 只查 `trade_date = 今天`，前一天剩下的 `new` 事件**永远不会再被取出**：
    既不 `done` 也不 `suppressed`，就停在"待处理"上。`cleanup` 要 30 天后才删，
    期间任何按 `agent_status` 做的统计都会读到一批永远不会动的僵尸行。

    生产实测（142 条）：全部集中在 shadow 观测期 11-10~11-17，因为
    `poll()` 的 shadow 分支**只写 shadow 回合、不改事件状态**；11-18 关掉
    shadow 之后残留归零，但先前那 142 条已经沉底。

    标 `expired` 而不是 `done`：它们**确实没被处理**，记成 done 会让处理率说谎。
    """
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "exp.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)

    def _seed(trade_date: int, n: int, status: str = "new"):
        for i in range(n):
            conn.execute(
                "INSERT INTO event_log(ts, trade_date, market, kind, scope, target,"
                " payload, salience, escalated, agent_status, dedupe_key)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (now.isoformat(), trade_date, "cn_main", "breakout", "target",
                 f"sh{600000+i}", "{}", 0.4, 0, status,
                 f"{trade_date}-{status}-{i}"))

    _seed(20261118, 5)                    # 昨天沉底的
    _seed(20261117, 3)                    # 前天沉底的
    _seed(20261119, 4)                    # 今天的，必须留着
    _seed(20261118, 2, status="expired")  # 已经收尾的，不该被重复计入
    conn.commit()

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock

    AgentMain(_Deps(), clock).heartbeat_housekeeping()

    rows = conn.execute(
        "SELECT trade_date, agent_status, count(*) FROM event_log"
        " GROUP BY trade_date, agent_status ORDER BY trade_date, agent_status").fetchall()
    got = {(r[0], r[1]): r[2] for r in rows}
    assert got.get((20261118, "expired")) == 7, f"昨天的沉底事件没收尾：{got}"
    assert got.get((20261117, "expired")) == 3, f"前天的沉底事件没收尾：{got}"
    assert got.get((20261119, "new")) == 4, (
        f"今天的事件被误收尾了：{got}——今天还要处理它们")
    assert (20261119, "expired") not in got


async def test_budget_exhausted_flag_follows_the_db_flag(tmp_path):
    """**`budget_exhausted` 必须是数据库标志的镜像，不能是当天不清的 latch**
    （v0.2.95 修的 S1，第 5 次假绿）。

    `llm/budget.py` 的探测自愈修好之后，评审发现还有第二层：

    · `_run()` 里只做 `if 标志存在: True`，**从没有 `else: False`**；
    · 它只在跨日复位（`_once()` 开头）。

    于是记一次写锁抖动把它置上，即使探测已经自愈、库里的标志已经被删掉，
    这里仍然恒为 True，**当天剩下的时间所有闹钟都被跳过**（回访一条都不跑）。

    评审实测的完整链条：标志已清 → `deduct()` 返回 True → `_once()` 再跑一轮
    → `budget_exhausted` 仍是 True → 闹钟仍 `pending`。

    上一版的 `test_failed_flag_self_heals_through_the_production_entry` 只测到
    `Budget` 内部（库标志清了），没测到这个 latch——所以它是**第 5 次假绿**：
    标题写"self heals"，实际覆盖范围不含"当天所有回访"。
    """
    from agent.context import Rendered
    from agent.loop import BUDGET_EXHAUSTED_WHY, Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "latch.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)

    class _ExhaustedLlm:
        """记录每次调用，用来断言"确实跑了回合"。"""

        calls_seen: list[int] = []

        async def chat(self, *a, **k):
            from types import SimpleNamespace
            _ExhaustedLlm.calls_seen.append(len(_ExhaustedLlm.calls_seen))
            return SimpleNamespace(content="", tool_calls=[
                {"id": "c1", "function": {"name": "emit_decision", "arguments":
                 '{"speak": false, "body": "", "why_silent": "无事"}'}}],
                attempts=1, usage=None)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_ExhaustedLlm(),
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now + timedelta(hours=1)

    # **必须让第二次 `_once()` 真的跑一次 `_run()`**（第四轮评审指出的第 6 次假绿）：
    # 原来第二次 `_once()` 一个回合都没跑（心跳未到期、无闹钟、无事件、open 已 done），
    # 于是断言只验到 `_once()` 开头那行重算，`_run()` 里的镜像**零覆盖**——
    # 把 `_run` 恢复成"只有 True 分支"的旧写法，这条测试**照样绿**。
    # 这里放一条到期的闹钟，第二次 `_once()` 必然会 `_run()` 一次心跳/闹钟回合。
    def _seed_alarm(day_iso):
        conn.execute(
            "INSERT INTO agent_schedule(created_at, due_at, market, target, note, status)"
            " VALUES (?,?,?,?,?,?)",
            (day_iso, day_iso, "cn_main", "sh600519", "回访", "pending"))

    # **用真实路径置标志**（模拟一次写锁抖动）：`_mark_write_failed()` 除了写
    # 库标志，还会记下探测起点。只写库的话 `_last_probe_at` 是 None，
    # `_once()` 开头的探活会立刻判定"能写"并把标志清掉——那不是写锁抖动的样子。
    deps.budget._mark_write_failed()
    await main._once()
    assert main.budget_exhausted is True, "前提不成立：应当进入预算不可用"

    # 探测已自愈、库标志被删掉（`llm/budget.py::_try_deduct` 成功时就这么做）
    conn.execute("DELETE FROM job_state WHERE name = 'budget.write_failed:agent'")
    conn.commit()
    _seed_alarm(clock.now().isoformat())        # 保证第二次 _once() 有回合可跑
    conn.commit()

    runs_before = len(_ExhaustedLlm.calls_seen)
    await main._once()
    assert len(_ExhaustedLlm.calls_seen) > runs_before, (
        "第二次 `_once()` 一次 `_run()` 都没跑，这条测试只验到 `_once()` 的重算，"
        "`_run()` 的镜像零覆盖（第 6 次假绿的形状）")
    assert main.budget_exhausted is False, (
        "库里的标志已经清掉，main.budget_exhausted 仍是 True："
        "当天剩下的时间所有闹钟都会被跳过（回访一条都不跑）")


async def test_poll_failure_does_not_stall_the_scheduler(tmp_path, monkeypatch):
    """**`attention.poll()` 失败不能让整个调度停摆**（评审 M2）。

    它排在心跳推进与闹钟循环**之前**，而且内部 `if not events: return []` 会提前
    返回。一旦它抛异常（写锁超时/磁盘满，正是它要写 `suppressed`/`escalated` 的
    时候），`_once()` 整体抛出、被 `run()` 吞掉 → 心跳、闹钟、开盘回合**全部停摆**。

    这与 v0.2.93 修的 `heartbeat_housekeeping` 是同一类错误，只是位置更早、
    后果更重。`test_housekeeping_failure_does_not_stall_the_scheduler` 覆盖不到这里。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "poll.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=None,
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now

    def _boom():
        raise RuntimeError("database or disk is full")

    monkeypatch.setattr(main.attention, "poll", _boom)

    before = main.next_heartbeat_at
    await main._once()                   # **不该抛**

    assert main.next_heartbeat_at > before, (
        "poll() 炸了，下一跳没推进：心跳、闹钟、开盘回合会全部停摆")


def test_failing_alarm_does_not_starve_the_backlog(tmp_path):
    """**一直失败的闹钟不能把后面的积压饿死**（评审 M3 的不变量）。

    评审怀疑：`ALARM_MAX_PER_ONCE` 取的是"最早 2 条"，失败的 `release_alarm`
    把 `due_at` 往后推 60 秒，如果退避后它们仍是最早的，就会一轮轮反复跑它们，
    后面的永远轮不到。

    实测**不成立**，原因是退避把 `due_at` 推到了 `now+60`，而未退避的积压
    到期时间都 `<= now`，按 `ORDER BY due_at` 一定排在它们前面。
    但这是个**不明显的安全性质**，靠"碰巧"成立不安全——万一有人把
    `ALARM_RETRY_BACKOFF_S` 调成 0，或者改成"退避不推 due_at"，
    就会立刻退化成饿死。这里把不变量钉住。

    注意：这条测试刻意用**真实默认退避**，不传 `backoff_s=0`——
    传 0 就是人为构造出饿死，测的不是生产行为。
    """
    from agent.schedule import after_alarm, due_alarms, release_alarm, schedule_alarm
    from core.clock import FixedClock
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    conn = connect(tmp_path / "starve.db")
    migrate(conn)
    t0 = datetime(2026, 11, 19, 10, 0, tzinfo=SH)
    for i in range(10):
        schedule_alarm(conn, turn_id=0, due_at=t0.isoformat(), market="cn_main",
                       target=f"sh60000{i}", note=f"a{i}", now=t0)

    ran: list[str] = []
    for rnd in range(5):
        now = t0 + timedelta(seconds=rnd * 2)
        for a in due_alarms(conn, now)[:2]:
            ran.append(a["note"])
            after_alarm(conn, a["id"])
            release_alarm(conn, a["id"], now=now)      # 一律失败，走默认退避

    # 5 轮 × 2 条 = 10 次机会。若不饿死，10 条应各被跑一次。
    assert len(set(ran)) == 10, (
        f"只跑到 {sorted(set(ran))}，有闹钟一次都没轮到："
        f"失败的闹钟（{sorted({x for x in ran if ran.count(x) > 1})}）"
        "在退避后仍排在积压前面，把后面的饿死了")


async def test_restart_with_exhausted_quota_does_not_churn(tmp_path):
    """**重启后额度仍用完，不能写任何空转行**（第 7 次假绿的正身）。

    第五轮评审实测：`budget_exhausted` 原来是**纯内存**状态，进程重启就清零，
    而**每次盘中部署都会重启**。于是重启后第一轮 `_once()` 照常 poll 出 8 个
    事件组、每组跑一个回合、各写一行 `rounds=0, latency_ms=0, decision=error`
    ——正是 11-20 14:16–14:20 那 8 行。v0.2.99 的 poll 门控因此形同虚设。

    修法：判定完全由库推导（`_budget_exhausted_now()` 读 `llm_budget.remaining()`），
    重启后第一次调用就是真相，不需要谁记得置位。

    这条测试**必须用一个新实例**（模拟重启），且**从库出发**——
    手设 `main.budget_exhausted = True` 就是假绿的形状。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "restart2.db")
    migrate(conn)
    now = datetime(2026, 11, 20, 14, 20, tzinfo=SH)
    clock = FixedClock(now)

    # 库里的额度真的用完了
    _exhaust_budget(conn, clock)
    # 8 条待处理事件（复刻那 8 行）
    for i in range(8):
        conn.execute(
            "INSERT INTO event_log(ts, trade_date, market, kind, scope, target,"
            " payload, salience, escalated, agent_status, dedupe_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (now.isoformat(), 20261120, "cn_main", "breakdown", "target",
             f"sh60001{i}", "{}", 0.45, 0, "new", f"ev-{i}"))
    conn.commit()

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.llm = None
            self.budget = Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock)
            self.tools = ToolRegistry(conn, cfg, clock, mcp=None)
            self.render = lambda t: Rendered("…", 1, False, {})
            self.pusher = None
            self.memory = None
            self.westock = None

    deps = _Deps()
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    # **全新实例 = 重启**：没有任何内存 latch 可继承
    fresh = AgentMain(deps, clock)
    fresh.next_heartbeat_at = now      # 心跳也立即到期，把这条路径一起覆盖

    await fresh._once()

    rows = conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
    assert rows == 0, (
        f"重启后第一轮写了 {rows} 行回合（额度已经用完）："
        "这正是每次盘中部署都会复现的 8 行空转")

    st = dict(conn.execute("SELECT agent_status, count(*) FROM event_log GROUP BY agent_status"))
    assert st == {"new": 8}, f"事件被标成中间态却没跑：{st}"


async def test_budget_tail_stops_without_writing_rows(tmp_path):
    """**额度尾巴（剩余不够最小回合）应该一行都不写**（第五轮评审 M1+M2）。

    实测：11-20 额度剩 9056 / 5.5M，而真实最小回合（心跳：`tools` 6793 字符 +
    `SYSTEM_PROMPT` 603 字符）的 `_est_in` = **8911**。原来 `MIN_TURN_EST_IN`
    拍成 2000，于是判定说"还能跑"，实际每个回合都要失败——尾巴上每 5 分钟一行。

    现在 `MIN_TURN_EST_IN = 12000`（实测 8911 再留 35% 余量），
    并且这个值与判定**自洽**：剩余 >= 12000 时最小回合一定能跑，
    所以不会出现"门控说能跑、实际全失败"的尾巴。
    """
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.budget import Budget
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "tail2.db")
    migrate(conn)
    now = datetime(2026, 11, 20, 13, 52, tzinfo=SH)
    clock = FixedClock(now)

    # 剩余输入 **5283**：这是生产实测 9056 按系数**同口径换算**后的值
    # （9056 × 0.7 / 1.2）。系数从 1.2 改成 0.7 后，同一个真实剩余额度在预扣里
    # 变小了，所以测试数字也要跟着换算——否则测的就不再是那个事故场景。
    # 5283 仍低于 MIN_TURN_EST_IN(7000)，所以应当判成"跑不动"。
    from llm.budget import Budget as _B
    b = _B(conn, "agent", FINITE_AGENT_BUDGET, clock=clock)
    conn.execute("INSERT OR REPLACE INTO llm_budget(day, pool, tokens_in, tokens_out)"
                 " VALUES (?, 'agent', ?, 0)", (b.day, b.limit_in - 5283))
    conn.commit()

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.llm = None
            self.budget = b
            self.tools = ToolRegistry(conn, cfg, clock, mcp=None)
            self.render = lambda t: Rendered("…", 1, False, {})
            self.pusher = None
            self.memory = None
            self.westock = None

    deps = _Deps()
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now       # 心跳立即到期

    await main._once()
    assert main.budget_exhausted is True, "剩余 5283 却判成还能跑"
    rows = conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
    assert rows == 0, f"额度尾巴上写了 {rows} 行空转"


async def test_min_turn_estimate_matches_the_real_heartbeat_request(tmp_path):
    """**`MIN_TURN_EST_IN` 必须覆盖真实最小回合的估算**（第五轮评审 M1）。

    评审实测：真实 `ToolRegistry` 下最小的心跳回合 `_est_in` = 8911。
    原来这个常量拍的是 2000，差 4.5 倍——判定说"最小请求放得下"，
    实际每个回合都要失败，于是尾巴上每 5 分钟写一行。

    这条测试把常量和真实估算**绑在一起**：将来系统提示或工具 schema 变胖，
    常量跟不上就立刻转红，而不是等生产上又出现空转尾巴。
    """
    from agent.loop import (_est_in, _messages, EMIT_DECISION_TOOL, MAX_TOKENS,
                            MIN_TURN_EST_IN, Trigger, _call_timeout)
    from agent.context import Rendered
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from llm.tools import ToolRegistry
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "minest.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 11, 20, 10, 0, tzinfo=SH))
    tools = ToolRegistry(conn, cfg, clock, mcp=None)

    trig = Trigger(wake_kind="heartbeat")
    rendered = Rendered("…", 1, False, {})
    msgs = _messages(trig, rendered)
    schema = list(tools.schema(trig.wake_kind)) + [EMIT_DECISION_TOOL]
    real = _est_in(msgs, schema)

    assert real <= MIN_TURN_EST_IN, (
        f"最小心跳回合实际要 {real} 输入 token，而 MIN_TURN_EST_IN = {MIN_TURN_EST_IN}："
        "判定的下限比真实需求还低，额度尾巴上会不停写空转")
    assert real >= MIN_TURN_EST_IN * 0.6, (
        f"MIN_TURN_EST_IN = {MIN_TURN_EST_IN} 远大于实测 {real}："
        "会把还有额度的正常日误判成用完")


async def test_rounds_exhausted_push_notification_reaches_user(tmp_path):
    """**轮数用尽必须真的通知用户，而不是只在 `agent_turn` 里留痕**（v0.2.96）。

    闹钟是用户看得见的承诺（"我 30 分钟后回来看"）。轮数用尽静默转 `cancelled`
    时，只有 `agent_turn` 里一行 `decision=timeout, why=轮数用尽`——
    那是运维看的，用户以为 30 分钟后会有结论，实际静默丢了。
    与"静默 pending 再烧 18 轮"是同一个毛病，只是这次省了钱。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from agent.decision import TurnDecision
    from agent.loop import ROUNDS_EXHAUSTED_WHY, TurnResult
    import agent.main as m_mod
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "push.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)
    schedule_alarm(conn, turn_id=1, due_at=now.isoformat(), market="cn_main",
                   target="sh600519", note="看是否收复 4.97", now=now)
    alarm = due_alarms(conn, now)[0]
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()

    class _Pusher:
        def __init__(self):
            self.notes = []
            self.exempts = []
            self.criticals = []

        # **签名必须与 `agent/push.py::agent_note` 一致**（含 `critical`）：
        # 假对象少一个关键字参数，生产加了参数后这里会 TypeError，
        # 而测试看起来"覆盖了推送路径"。
        def agent_note(self, decision, grounded, code=None, target=None,
                       *, exempt_from_total_cap=False,
                       exempt_from_channel_b_cap=False, critical=False):
            self.notes.append((decision.body, target))
            self.exempts.append(exempt_from_total_cap)
            self.criticals.append(critical)
            return "seq-1"

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = _Pusher()

    main = AgentMain(_Deps(), clock)

    async def _fake(*a, **k):
        return TurnResult(decision=TurnDecision.timeout(ROUNDS_EXHAUSTED_WHY),
                          rounds=6, tool_calls=[], rendered=None, usage=None,
                          fallback=0, latency_ms=90000, why=ROUNDS_EXHAUSTED_WHY)

    with __import__("pytest").MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _fake)
        await main._run(main._trigger("alarm", rounds=6, deadline=0,
                                      alarm_id=alarm["id"], target="sh600519",
                                      note="看是否收复 4.97"))

    row = conn.execute("SELECT status, cancelled_reason FROM agent_schedule WHERE id=?",
                       (alarm["id"],)).fetchone()
    assert row[0] == "cancelled" and "轮数用尽" in row[1], (
        f"取消原因没落库：{tuple(row)}——事后区分不了'按时没跑成'和'跑了没跑出来'")

    # 通知在 `_once()` 末尾的 flush 里发（合并，避免逐条挤占推送额度）
    async def _noop(trigger):
        return None

    main._run = _noop
    main._alarm_swept_at = None
    await main._once()
    notes = main.deps.pusher.notes
    assert len(notes) == 1, f"轮数用尽没有通知用户（推送 {len(notes)} 条）"
    body, _target = notes[0]
    assert "模型未收敛" in body and "1 条" in body, f"通知正文不合预期：{body}"


async def test_give_up_push_failure_does_not_break_the_turn(tmp_path):
    """**推送失败不能让回合链路崩**（与上一条配套）。

    通知是尽力而为的副作用，一条推送失败不值得让整个 `_run` 抛出去——
    那会让闹钟退回、下次再烧一遍。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from agent.decision import TurnDecision
    from agent.loop import ROUNDS_EXHAUSTED_WHY, TurnResult
    import agent.main as m_mod
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "pushfail.db")
    migrate(conn)
    now = datetime(2026, 11, 19, 10, 30, tzinfo=SH)
    clock = FixedClock(now)
    schedule_alarm(conn, turn_id=1, due_at=now.isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=now)
    alarm = due_alarms(conn, now)[0]
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()

    class _Pusher:
        def agent_note(self, *a, **k):
            raise RuntimeError("ntfy 挂了")

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = _Pusher()

    main = AgentMain(_Deps(), clock)

    async def _fake(*a, **k):
        return TurnResult(decision=TurnDecision.timeout(ROUNDS_EXHAUSTED_WHY),
                          rounds=6, tool_calls=[], rendered=None, usage=None,
                          fallback=0, latency_ms=90000, why=ROUNDS_EXHAUSTED_WHY)

    with __import__("pytest").MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _fake)
        await main._run(main._trigger("alarm", rounds=6, deadline=0,
                                      alarm_id=alarm["id"], target="sh600519",
                                      note="回访"))          # **不该抛**

    row = conn.execute("SELECT status FROM agent_schedule WHERE id=?",
                       (alarm["id"],)).fetchone()
    assert row[0] == "cancelled", "推送失败连带闹钟也没取消掉"


async def test_oversized_request_does_not_latch_the_whole_day(tmp_path):
    """**单次请求比剩余额度大一点点，不能把整天锁死**（v0.2.96，Codex 实测）。

    Codex 复现的真实形状：合并事件组请求需要 **41367** 输入 token，剩余 **41366**
    —— 差 1 个 token。原实现把这种情况也记成 `BUDGET_EXHAUSTED_WHY`，
    `agent/main.py` 于是 latch 出 `_quota_exhausted=True`，
    **当天剩余所有回访都被跳过**。

    可实际上紧接着只需 8913 token 的心跳、单票回访完全跑得动。
    Codex 用"同进程新建 `AgentMain` 实例"做对照：latch 一清，那条闹钟立刻完成。

    现在区分两条 why：
      · `BUDGET_EXHAUSTED_WHY` = 连最小请求（`MIN_TURN_EST_IN`）都放不下 → 真没了
      · `BUDGET_TOO_LARGE_WHY`  = 这次请求太大，但还有额度 → 只影响这一回合
    """
    from agent.loop import (BUDGET_EXHAUSTED_WHY, BUDGET_TOO_LARGE_WHY,
                            MIN_TURN_EST_IN, MAX_TOKENS, budget_shortfall)
    from core.clock import FixedClock
    from core.db import connect, migrate
    from llm.budget import Budget
    from tests.helpers import SH
    from datetime import datetime

    clock = FixedClock(datetime(2026, 11, 19, 10, 30, tzinfo=SH))
    conn = connect(tmp_path / "oversize.db")
    migrate(conn)
    # 输入上限 41366；已用 20000 → 剩余 21366。
    # 够最小回合（MIN_TURN_EST_IN = 12000），不够一个 21367 的大请求。
    limits = (41_366, 1_000_000)
    budget = Budget(conn, "agent", limits, clock=clock)
    conn.execute("INSERT INTO llm_budget(day, pool, tokens_in, tokens_out) VALUES (?,?,?,0)",
                 (budget.day, "agent", 20_000))
    conn.commit()

    class _Deps:
        def __init__(self):
            self.budget = budget

    deps = _Deps()

    # ① 大请求放不下，但最小请求放得下 → 只是"这次太大"
    big = budget.limit_in - 20_000 + 1          # 剩余 21366，差 1 个 token
    assert big > MIN_TURN_EST_IN, "前提不成立：大请求应远大于最小请求"
    assert budget_shortfall(deps, big, MAX_TOKENS) == BUDGET_TOO_LARGE_WHY, (
        "大请求被误判成'今天额度用完'：会把当天所有回访锁死")

    # ② 连最小请求都放不下 → 真的没了
    conn.execute("UPDATE llm_budget SET tokens_in = ? WHERE day = ? AND pool = ?",
                 (budget.limit_in, budget.day, "agent"))
    conn.commit()
    assert budget.allow(est_in=0, est_out=0) is True   # 额度表本身没坏
    assert budget_shortfall(deps, MIN_TURN_EST_IN, MAX_TOKENS) == BUDGET_EXHAUSTED_WHY, (
        "连最小请求都放不下却没判成'额度用完'：会一直重试到收盘")

    # ③ **判定的持久性**：`_budget_exhausted_now()` 必须从库重建。
    # v0.2.100 之前它是内存 latch，进程重启（= 每次盘中部署）就清零。
    from agent.context import Rendered
    from agent.loop import Deps
    from agent.main import AgentMain
    from core.config import load_config
    from llm.tools import ToolRegistry

    class _Deps2:
        def __init__(self):
            self.conn = conn
            self.cfg = load_config(Path("config"))
            self.clock = clock
            self.llm = None
            self.budget = budget
            self.tools = ToolRegistry(conn, self.cfg, clock, mcp=None)
            self.render = lambda t: Rendered("…", 1, False, {})
            self.pusher = None
            self.memory = None
            self.westock = None

    d2 = _Deps2()
    d2.conn_factory = lambda: conn
    d2.alert = lambda *a, **k: None
    fresh = AgentMain(d2, clock)          # 模拟重启后的新实例
    assert fresh._budget_exhausted_now() is True, (
        "重启后新实例读不出'额度已用完'：库里的 llm_budget 明明是满的，"
        "说明判定还依赖内存状态")


async def test_too_large_alarm_is_cancelled_not_retried(tmp_path):
    """**"本次请求超出剩余额度"不能退回重试**（v0.2.97，生产实测的回归）。

    v0.2.96 为了修「差 1 个 token 锁死整天」，把它和"额度真用完"分开了。
    但当时仍然走 `release_alarm` 退回重试——而额度**只会更少**，
    隔 60 秒再跑必然还是太大。

    实测代价（11-20 13:20–13:40，额度剩 9056 / 5.5M）：35 条闹钟各退回 3 次，
    写了 **105 行 `rounds=0, latency_ms=0, decision=error`** 的空转记录——
    正是 11-19 事故的记录形状，只是有 3 次上限兜着不会无限转。
    但 10 分钟 105 行照样把日志冲垮、把 churn 5 分钟快线顶到 **114**（阈值 120）。

    正确处理：**这条闹钟今天跑不动了，直接取消并记原因**。
    不 latch 整天（心跳/事件上下文更小，可能还跑得动），也不重试。
    """
    from agent.main import AgentMain
    from agent.schedule import due_alarms, schedule_alarm
    from agent.decision import TurnDecision
    from agent.loop import BUDGET_TOO_LARGE_WHY, TurnResult
    import agent.main as m_mod
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "toolarge.db")
    migrate(conn)
    now = datetime(2026, 11, 20, 13, 27, tzinfo=SH)
    clock = FixedClock(now)
    schedule_alarm(conn, turn_id=1, due_at=now.isoformat(), market="cn_main",
                   target="sh600519", note="回访", now=now)
    alarm = due_alarms(conn, now)[0]
    conn.execute("UPDATE agent_schedule SET status='fired' WHERE id=?", (alarm["id"],))
    conn.commit()

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None

    main = AgentMain(_Deps(), clock)

    async def _fake(*a, **k):
        return TurnResult(decision=TurnDecision.error(BUDGET_TOO_LARGE_WHY),
                          rounds=0, tool_calls=[], rendered=None, usage=None,
                          fallback=0, latency_ms=0, why=BUDGET_TOO_LARGE_WHY)

    with __import__("pytest").MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _fake)
        trig = main._trigger("alarm", rounds=6, deadline=0, alarm_id=alarm["id"],
                             target="sh600519", note="回访")
        await main._run(trig)

    row = conn.execute("SELECT status, attempts, cancelled_reason FROM agent_schedule"
                       " WHERE id=?", (alarm["id"],)).fetchone()
    assert row[0] == "cancelled", (
        f"闹钟仍 {row[0]!r}：额度只会更少，退回重试必然再失败，"
        "每次写一行空转——10 分钟能写上百行")
    assert "额度不足" in row[2], f"取消原因没记清楚：{row[2]!r}"

    # 第二次也不能再被取出来
    clock._t = now + timedelta(seconds=120)
    assert not [a for a in due_alarms(conn, clock.now()) if a["id"] == alarm["id"]], (
        "取消后仍被 due_alarms 取出：还会再写空转行")


async def _placeholder_tail():
    """已被 test_budget_tail_stops_without_writing_rows 取代。"""


async def _placeholder_latch():
    """已被 test_budget_tail_stops_without_writing_rows 取代。"""


async def test_budget_exhausted_skips_event_poll_entirely(tmp_path, monkeypatch):
    """**预算耗尽时连 `poll()` 都不该做**（v0.2.99，生产实测）。

    `poll()` 会把事件从 `new` 标成 `escalated`，然后每组跑一个回合。
    预算耗尽时那些回合必然在预检里返回 `rounds=0, latency_ms=0` 的 error——
    白写一行。实测 11-20 14:20:42 一轮 poll 返回 8 组，**同一秒写了 8 行**空转。

    更关键的是**状态污染**：跳过 `_run` 但已经标了 `escalated`，事件就卡在
    "已升级但没人跑"的中间态。不如不 poll —— 事件保持 `new`，
    跨日由 `heartbeat_housekeeping()` 标 `expired`，语义干净。
    """
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime, timedelta

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "evskip.db")
    migrate(conn)
    now = datetime(2026, 11, 20, 14, 20, tzinfo=SH)
    clock = FixedClock(now)

    # 8 条待处理事件（复刻那一轮的规模）
    for i in range(8):
        conn.execute(
            "INSERT INTO event_log(ts, trade_date, market, kind, scope, target,"
            " payload, salience, escalated, agent_status, dedupe_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (now.isoformat(), 20261120, "cn_main", "breakdown", "target",
             f"sh60001{i}", "{}", 0.45, 0, "new", f"ev-{i}"))
    conn.commit()

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None
            # **必须给 budget**：没有它 `_budget_exhausted_now()` 读
            # `self.deps.budget` 抛 AttributeError，兜底 fail-closed 返回 True——
            # 这条测试就会靠"异常"变绿，根本没走"从库推导耗尽"的路径。
            # 给了有限上限的 Budget 后，耗尽才真的来自 `_exhaust_budget()` 写的那一行。
            from llm.budget import Budget
            self.budget = Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock)

    main = AgentMain(_Deps(), clock)
    # **从库把额度写到用完**（v0.2.100 之后唯一的正确姿势）。
    # 原来这里手设 `_quota_exhausted`/`budget_exhausted`——那正是第 7 次假绿：
    # 手设的是"当前进程的内存状态"，而真实故障是"重启后内存丢了"
    # （每次盘中部署都会重启）。这条测试因此永远抓不到真正的问题。
    _exhaust_budget(conn, clock)
    main._last_day = clock.today()
    main.next_heartbeat_at = now + timedelta(hours=1)
    # 开盘回合先占掉，聚焦事件路径
    conn.execute("INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
                 " fallback, market) VALUES (?,?,?,?,?,?,?)",
                 (now.isoformat(), "open", "占位", 1, "silent", 0, "cn_main"))
    conn.commit()

    await main._once()

    # ① 一行空转都不该写
    runs = conn.execute("SELECT count(*) FROM agent_turn WHERE wake_kind='event'").fetchone()[0]
    assert runs == 0, f"预算耗尽仍跑了 {runs} 个事件回合（每个都会写一行空转）"

    # ② 事件状态不该被改成 escalated（那是"已升级但没人跑"的中间态）
    st = dict(conn.execute("SELECT agent_status, count(*) FROM event_log GROUP BY agent_status"))
    assert st.get("escalated", 0) == 0, f"事件被标成 escalated 却没跑：{st}"
    assert st.get("new", 0) == 8, f"事件状态被污染：{st}"


async def test_budget_cancelled_alarms_notify_the_user_once(tmp_path):
    """**额度不足取消的闹钟必须让用户知道，但只推一条**（第五轮评审 M3 + D.3）。

    11-20 那天因额度不足取消了 35 条闹钟，`_cancel_alarm` 之后**一声不响**——
    用户以为"30 分钟后回来看"，实际什么都没有。这和轮数用尽静默取消是同一个毛病。

    但不能逐条推：`channel_b_daily_cap` 只有 15 条，35 条里 20 条会被压掉，
    而被压时 `_audit_cap()` 还会再写一行 `agent_turn` —— 通知失败又制造噪声。

    所以合并成一条，且**每天最多一条**（`job_state` 里有幂等键）。
    """
    from agent.main import AgentMain
    from agent.decision import TurnDecision
    from agent.loop import BUDGET_TOO_LARGE_WHY, TurnResult
    import agent.main as m_mod
    from agent.schedule import after_alarm, due_alarms, schedule_alarm
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "merge.db")
    migrate(conn)
    now = datetime(2026, 11, 20, 13, 27, tzinfo=SH)
    clock = FixedClock(now)
    for i in range(5):
        schedule_alarm(conn, turn_id=i + 1, due_at=now.isoformat(), market="cn_main",
                       target=f"sh60001{i}", note=f"回访{i}", now=now)

    class _Pusher:
        def __init__(self):
            self.notes = []
            self.exempts = []

        def agent_note(self, decision, grounded, code=None, target=None,
                       *, exempt_from_total_cap=False,
                       exempt_from_channel_b_cap=False, critical=False):
            self.notes.append(getattr(decision, "body", ""))
            self.exempts.append(exempt_from_total_cap)
            return "seq-1"

    # **必须走真实的 `_run()`**：手写一个 `main._run` 替身再手动 `+= 1`，
    # 测的就是"我加的那个数"，不是"生产会不会加"。这正是假绿的形状
    # （`tests/test_no_manual_internal_state.py` 现在会拦下这种写法）。
    from agent.context import Rendered
    from agent.loop import Deps
    from llm.budget import Budget
    from llm.tools import ToolRegistry

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=None,
                budget=Budget(conn, "agent", FINITE_AGENT_BUDGET, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=_Pusher(), westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main.next_heartbeat_at = now.replace(hour=23)

    async def _too_large(*a, **k):
        return TurnResult(decision=TurnDecision.error(BUDGET_TOO_LARGE_WHY),
                          rounds=0, tool_calls=[], rendered=None, usage=None,
                          fallback=0, latency_ms=0, why=BUDGET_TOO_LARGE_WHY)

    with __import__("pytest").MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _too_large)
        await main._once()
    notes = deps.pusher.notes
    assert len(notes) == 1, f"应该合并成 1 条通知，实际 {len(notes)} 条"
    assert "额度用完" in notes[0] and "回访" in notes[0], f"通知正文不合预期：{notes[0]}"

    # 第二轮又取消几条 → 今天已经推过，不该再吵
    with __import__("pytest").MonkeyPatch.context() as mp:
        mp.setattr(m_mod, "run_with_deadline", _too_large)
        main._alarm_swept_at = None
        await main._once()
    assert len(deps.pusher.notes) == 1, (
        f"同一天推了 {len(deps.pusher.notes)} 条：会把 channel_b 的 15 条上限挤爆")


async def test_cancelling_an_already_cancelled_one_does_not_notify(tmp_path):
    """**取消没生效时不能发通知**（第五轮评审 D.2）。

    `_cancel_alarm` 用 `WHERE status='fired'` 条件更新。如果这条闹钟已经被取消，
    UPDATE 影响 0 行——此时再推一条通知就是**重复通知**。

    现在"只推一次"靠的是取消的原子性（`rowcount == 1`），不是靠"现在正好不会重入"。
    """
    from agent.main import AgentMain
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "rowcount.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 11, 20, 10, 0, tzinfo=SH))
    conn.execute(
        "INSERT INTO agent_schedule(created_at, due_at, market, target, note, status)"
        " VALUES (?,?,?,?,?, 'cancelled')",
        (clock.now().isoformat(), clock.now().isoformat(), "cn_main", "sh600519", "回访"))
    conn.commit()
    alarm_id = conn.execute("SELECT id FROM agent_schedule").fetchone()[0]

    class _Deps:
        def __init__(self):
            self.conn = conn
            self.cfg = cfg
            self.clock = clock
            self.pusher = None

    main = AgentMain(_Deps(), clock)
    assert main._cancel_alarm(alarm_id, "轮数用尽") is False, (
        "已经 cancelled 的闹钟再取消仍然报告成功：会重复发通知")


def test_give_up_note_does_not_squeeze_out_market_alerts(tmp_path):
    """**放弃便签不能挤掉 P1 行情提醒**（v0.2.101，Codex 实测）。

    `notify.daily_cap` 那份额度是给**行情信号**的——`notify/dispatcher.py`
    明确它用来保证 P1/P0 不被淹没。而 `agent_note` 原来把它也算进去。

    Codex 实测：先写 59 条 accepted，再发一条 P2 放弃便签，随后派发的 **P1 就被
    suppressed**（P0 与运维告警仍放行）。运维性说明不该和行情信号抢额度。

    豁免是安全的：这类便签由 `_flush_give_up()` 按原因每天最多各一条，
    且仍受 `channel_b_daily_cap`(15) 约束。
    """

    from agent.decision import TurnDecision
    from agent.push import AgentPusher
    from core.clock import FixedClock
    from core.config import load_config
    from core.db import connect, migrate
    from notify.policy import pushed_today
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "cap.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 11, 20, 10, 0, tzinfo=SH))
    today = clock.today()

    class _Ntfy:
        def __init__(self):
            self.sent = []

        def publish(self, msg):
            self.sent.append(msg)
            return "ntfy-1"

    pusher = AgentPusher(conn, _Ntfy(), cfg, clock)

    # 先把全局日额度用掉大半（模拟行情信号已发 59 条）
    cap = int(cfg.notify.daily_cap)
    for i in range(cap):        # **必须填满**：填到 cap-1 时 ≥cap 判断不成立，
                                # 豁免与否都放行，测了个寂寞（第一版就是）
        conn.execute(
            "INSERT INTO push_log(ts, code, kind, level, seq_id, segment, body,"
            " trade_date, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (clock.now().isoformat(), None, f"kw{i}", "P1", f"s{i}", 1, "行情",
             today, "accepted"))
    conn.commit()
    used_now = pushed_today(conn, channel=None, exclude_segments=(2,),
                            exclude_kinds=(), day=today)
    assert used_now >= cap, f"前提不成立：总额度还没占满（{used_now}/{cap}）"

    d = TurnDecision(kind="speak", speak=True, level="P2", body="1 条回访被放弃")
    got = pusher.agent_note(d, None, None, None, exempt_from_total_cap=True)
    assert got is not None, (
        "总日额度快满时运维便签被压掉了（豁免没生效）")

    # 再发一条**普通** P2 便签：它必须仍受总额度约束（豁免不能是全开）
    d2 = TurnDecision(kind="speak", speak=True, level="P2", body="普通便签")
    got2 = pusher.agent_note(d2, None, None, None)
    assert got2 is None, (
        "普通便签也豁免了总额度：那等于把日上限整体取消，会淹掉 P1")


def test_heartbeat_cadence_actually_reads_the_config(tmp_path):
    """**`config/agent.yaml::heartbeat` 必须真的生效**（v0.2.105）。

    2026-11-20 的审计发现：那五个键（`base_min/tight_min/max_min/tight/relaxed`）
    全仓**零读取**，真值写死在 `agent/schedule.py` 的 `_DENSE/_NORMAL/_LOOSE`，
    而两者数值恰好相等（2/5/10 min ↔ 120/300/600 s）——
    **改配置不生效，但完全看不出来**。这与当天修掉的"死配置 #2"是同一个形状。

    这条测试把配置改成一个明显不同的值，断言节奏真的跟着变。
    """
    from agent.schedule import next_heartbeat
    from core.clock import FixedClock
    from core.config import load_config
    from tests.helpers import SH
    from datetime import datetime

    cfg = load_config(Path("config"))
    clock = FixedClock(datetime(2026, 11, 20, 10, 30, tzinfo=SH))

    # 默认：10:30 落在 base 档（09:15–10:00 与 14:30–15:00 之间），5 分钟
    base = next_heartbeat(clock.now(), cfg.agent.heartbeat)
    assert base.strftime("%H:%M") == "10:35", f"默认 base 档不是 5 分钟：{base}"

    # 把 base 改成 7 分钟 —— 必须真的生效
    hb = cfg.agent.heartbeat
    def _hb(**over):
        base = dict(base_min=hb.base_min, tight_min=hb.tight_min,
                    max_min=hb.max_min, tight=hb.tight, relaxed=hb.relaxed)
        base.update(over)
        return SimpleNamespace(**base)

    patched = _hb(base_min=7)
    got = next_heartbeat(clock.now(), patched)
    assert got.strftime("%H:%M") == "10:37", (
        f"把 base_min 改成 7 之后仍是 {got.strftime('%H:%M')}：配置没接线")

    # tight 档也要真的生效
    patched2 = _hb(tight_min=3)
    dense_at = clock.now().replace(hour=9, minute=50)
    got2 = next_heartbeat(dense_at, patched2)
    assert got2.strftime("%H:%M") == "09:53", (
        f"把 tight_min 改成 3 之后仍是 {got2.strftime('%H:%M')}：配置没接线")

    # 时段表也要真的生效：把 10:30 划进 tight 区间，就该走 tight 档
    patched3 = _hb(tight_min=2, tight=(("09:15", "11:00"),))
    got3 = next_heartbeat(clock.now(), patched3)
    assert got3.strftime("%H:%M") == "10:32", (
        f"把 10:30 划进 tight 区间后仍是 {got3.strftime('%H:%M')}：时段表没接线")


def test_max_tokens_actually_reads_the_config(tmp_path, monkeypatch):
    """**`config/llm.yaml::llm.max_tokens` 必须真的生效**（v0.2.105）。

    2026-11-20 的审计发现：三个 `llm.chat()` 调用点**全部显式传值**
    （`agent/loop.py` 的 2000 与 1000、`chat/session.py` 的 2000），
    而 `LlmClient.default_max_tokens()` 只在 `max_tokens` 为假时才生效
    —— 于是改 YAML 里的 `max_tokens` **完全没有效果**。

    这是最费时间的一类假象：遇到"空正文 / `finish_reason=length` / JSON 截断"
    时第一反应就是调这个值，改了却不生效。
    """
    from agent.loop import _max_out
    from chat.session import ChatSession
    from core.config import load_config
    from types import SimpleNamespace
    from pathlib import Path as _P

    cfg = load_config(_P("config"))

    def _deps(mt):
        return SimpleNamespace(cfg=SimpleNamespace(llm=SimpleNamespace(max_tokens=mt)))

    mt = SimpleNamespace(tools=3000, plain=1200)
    assert _max_out(_deps(mt)) == 3000, "走 tools 的回合没读到 max_tokens.tools"
    assert _max_out(_deps(mt), tools=False) == 1200, "重写路径没读到 max_tokens.plain"

    # 缺配置时回退模块常量（不能因为读不到就崩）
    assert _max_out(SimpleNamespace(cfg=None)) == 2000
    assert _max_out(SimpleNamespace(cfg=None), tools=False) == 1000

    # 对话侧同样接线
    s = ChatSession(conn=None, cfg=cfg, clock=None, budget=None, llm=None)
    s.cfg = SimpleNamespace(llm=SimpleNamespace(max_tokens=SimpleNamespace(tools=3333, plain=1)))
    assert s._max_out() == 3333, "对话池没读到 max_tokens.tools"


def test_max_tokens_config_matches_what_code_used_to_hardcode():
    """**配置值必须等于代码里原本写死的值**（v0.2.105）。

    接线时最容易犯的错是"接上了，但把值改了"——那等于顺手改了一次运行时行为。
    `llm.max_tokens.plain` 原来写 800，而 `agent/loop.py::REWRITE_MAX_TOKENS`
    用的是 1000；接线前必须先把配置改成真实值，否则重写路径会被悄悄截断。

    这条测试把两者钉在一起：改任何一边都会红。
    """
    from agent.loop import MAX_TOKENS, REWRITE_MAX_TOKENS
    from core.config import load_config
    from pathlib import Path as _P

    cfg = load_config(_P("config"))
    assert int(cfg.llm.max_tokens.tools) == MAX_TOKENS, (
        f"配置 tools={cfg.llm.max_tokens.tools} 与代码兜底 {MAX_TOKENS} 不一致："
        "接线会改变运行时行为")
    assert int(cfg.llm.max_tokens.plain) == REWRITE_MAX_TOKENS, (
        f"配置 plain={cfg.llm.max_tokens.plain} 与代码兜底 {REWRITE_MAX_TOKENS} 不一致："
        "重写路径会被悄悄截断或放开")


def test_context_limits_actually_read_the_config(conn):
    """**`config/agent.yaml::context.*` 必须真的生效**（v0.2.105）。

    审计发现 `sector_events / own_history` 两个键全仓零读取，真值写死在
    `agent/context.py` 的模块常量里——而**同一段的 `context.max_chars` 却是真读的**。
    同一段配置一半生效一半不生效，是最难查的一种。

    第三个键 `own_history_trim` **删掉了**：它既没有读取点，也没有明确语义
    （"历史超预算时保留几条"最终由 `max_chars` 整体裁剪决定）。
    留着键却不实现，比删掉更容易误导——与 `memory.*` 三键同样处理。
    """
    from agent.context import _limit
    from types import SimpleNamespace

    cfg = SimpleNamespace(agent=SimpleNamespace(context=SimpleNamespace(
        sector_events=3, own_history=6)))

    assert _limit(cfg, "sector_events", 8) == 3, "sector_events 没读到配置"
    assert _limit(cfg, "own_history", 10) == 6, "own_history 没读到配置"

    # 读不到时回退兜底值，不能因为缺配置就崩
    assert _limit(SimpleNamespace(agent=None), "sector_events", 8) == 8
    assert _limit(None, "own_history", 10) == 10
    # 非法值也回退（0 / 负数 / 字符串都不该让渲染崩）
    assert _limit(SimpleNamespace(agent=SimpleNamespace(
        context=SimpleNamespace(sector_events=0))), "sector_events", 8) == 8


def test_broken_heartbeat_config_falls_back_instead_of_raising():
    """**心跳配置写坏了不能抛异常**（v0.2.105）。

    `agent/main.py::_once()` 在推进心跳前**裸调用** `next_heartbeat`，
    而 `run()` 会吞掉异常重试——一次类型错误就会让心跳/闹钟/开盘回合
    **全部停摆**（v0.2.93 修过同一个形状：`.status` 被 `or 200` 吞掉）。

    `core/config.py` 只校验这五个键"存在"，不校验类型，
    所以 `tight_min: "2min"`、`tight:` 留空这类配置真能写进去。
    """
    from agent.schedule import _DEFAULT_TIGHT, _profile, next_heartbeat
    from core.clock import FixedClock
    from tests.helpers import SH
    from datetime import datetime
    from types import SimpleNamespace

    good = SimpleNamespace(base_min=5, tight_min=2, max_min=10,
                           tight=(("09:15", "10:00"),), relaxed=(("11:00", "11:30"),))
    expect = next_heartbeat(datetime(2026, 11, 20, 10, 30, tzinfo=SH), good)

    broken_cases = [
        SimpleNamespace(base_min="2min", tight_min=2, max_min=10,
                        tight=(("09:15", "10:00"),), relaxed=(("11:00", "11:30"),)),
        SimpleNamespace(base_min=5, tight_min=2, max_min=10,
                        tight=None, relaxed=(("11:00", "11:30"),)),
        SimpleNamespace(base_min=-5, tight_min=2, max_min=10,
                        tight=(("09:15", "10:00"),), relaxed=(("11:00", "11:30"),)),
        SimpleNamespace(),                      # 全缺
    ]
    for hb in broken_cases:
        try:
            got = next_heartbeat(datetime(2026, 11, 20, 10, 30, tzinfo=SH), hb)
        except Exception as exc:                          # noqa: BLE001
            raise AssertionError(f"坏配置 {hb} 抛了 {type(exc).__name__}: {exc}")
        assert got == expect, f"坏配置 {hb} 没有退回默认节奏：{got} != {expect}"


def test_max_out_rejects_non_positive_values():
    """**`_max_out` 必须拒绝非正数**（v0.2.105，第七轮评审 L7）。

    `tools: -5` 会直接发出非法 `max_tokens`；`tools: yes` 会被 `int(True)`
    变成 1，于是每次请求都返回空正文、被当成可重试错误一直重试——
    这正是 v0.2.96 那 105 行空转的形状。
    `_limit()` 有 `> 0` 校验，`_max_out()` 原来没有。
    """
    from agent.loop import MAX_TOKENS, REWRITE_MAX_TOKENS, _max_out
    from types import SimpleNamespace

    def _deps(mt):
        return SimpleNamespace(cfg=SimpleNamespace(llm=SimpleNamespace(max_tokens=mt)))

    for bad in (-5, 0, True, "abc", None, 2.9):
        got = _max_out(_deps(SimpleNamespace(tools=bad, plain=bad)))
        assert got > 1, f"max_tokens.tools={bad!r} 被当成 {got} 发出去了"
        assert got == MAX_TOKENS, (
            f"max_tokens.tools={bad!r} 应当回退到 {MAX_TOKENS}，实际 {got}")
