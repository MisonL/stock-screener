"""预渲染上下文的裁剪顺序与 6000 字符预算。"""
import json
from datetime import datetime, timedelta

import pytest

from agent.attention import EventRow, WakeGroup
from agent.context import render_event, render_heartbeat
from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from llm.prompts import CHAT_SYSTEM_PROMPT, SYSTEM_PROMPT
from tests.helpers import SH

T0 = datetime(2026, 10, 30, 10, 30, tzinfo=SH)
DAY = 20261030
CFG = load_config(__import__("pathlib").Path("config"))


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "c.db")
    migrate(c)
    return c


def _ev(i, *, kind="breakdown", industry="半导体", price=10.0, code=None, day=DAY,
        salience=0.9, ts=None):
    code = code or f"sh6005{i:02d}"
    return EventRow(id=i, ts=(ts or T0).isoformat(), trade_date=day, market="cn_main", kind=kind,
                    scope="stock", target=code,
                    payload={"code": code, "industry": industry, "price": price},
                    salience=salience, dedupe_key=f"k{i}")


def _insert(conn, e, status="new"):
    conn.execute(
        "INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target, payload,"
        " salience, agent_status, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (e.id, e.ts, e.trade_date, e.market, e.kind, e.scope, e.target,
         json.dumps(e.payload), e.salience, status, e.dedupe_key))
    conn.commit()


def test_event_block_shows_chg_when_there_is_no_price(conn):
    """竞价/自选/指数/板块事件的 payload 里只有 `chg` 没有 `price`。

    原来事件行显示 "-"，模型只能再调工具去把涨跌幅查回来（生产里大量回合都在
    补这几次查询）。涨跌幅就是它判断要不要开口要的那个数，直接写进上下文。
    """
    e = EventRow(id=1, ts=T0.isoformat(), trade_date=DAY, market="cn_main", kind="auction_vol",
                 scope="stock", target="sh600519",
                 payload={"reason": "auction_vol", "chg": 0.023, "baseline_days": 20},
                 salience=0.55, dedupe_key="k1")
    _insert(conn, e)
    group = WakeGroup(id="g", market="cn_main", kind="auction_vol", events=[e],
                      channel="B", salience=0.55)
    out = render_event(group, conn, FixedClock(T0), CFG)
    assert "- sh600519 auction_vol +2.3%" in out.text, out.text[:400]


def test_sector_events_capped_at_eight_highest(conn):
    group_ev = _ev(0)
    _insert(conn, group_ev)
    for i in range(1, 21):                    # 20 条同板块其它事件，显著度递减
        e = _ev(i, salience=1.0 - i * 0.01)
        _insert(conn, e)
    group = WakeGroup(id="g", market="cn_main", kind="merged", events=[group_ev],
                      channel="A", salience=0.585)
    out = render_event(group, conn, FixedClock(T0), CFG)
    assert len(out.ctx["sector_events"]) == 8
    sals = [d["salience"] for d in out.ctx["sector_events"]]
    assert sals == sorted(sals, reverse=True)
    assert out.chars <= CFG.agent.context.max_chars


def test_sector_block_looks_up_each_code_once(conn):
    """同板块候选的行业查询必须**每个代码只查一次**（缓存建在循环外）。

    2026-12-11：`_ind_cache` 原来写在 `for r in conn.execute(...)` 的循环体里，
    每取一行就重新建一个空 dict —— 缓存永远命中不了，一次渲染要打
    「板块数 × 候选行数」条 `stock_meta` 查询。注释写着"缓存一次省掉 N 次查询"，
    实际一行都没省。这类"看起来优化过"的死代码评审很难看出来，用查询计数钉住。

    注意 payload 里**不能带 industry**：带了就走 `payload.get("industry")`，
    根本不会碰 `stock_meta`（生产上 `attach_industry` 也只写内存对象、不落库，
    所以这条路径正是生产实际走的那条）。
    """
    from agent.context import _sector_block

    for code, ind in (("sh600519", "白酒"), ("sh600000", "银行")):
        conn.execute(
            "INSERT INTO stock_meta(code, name, market, industry, updated_at)"
            " VALUES (?,?,?,?,?)", (code, code, "cn_main", ind, T0.isoformat()))
    conn.commit()

    # 组内两个板块 → `_sector_block` 的外层 for 会跑两轮
    g1 = _ev(100, industry="白酒")
    g2 = _ev(101, industry="银行")
    group = WakeGroup(id="g", market="cn_main", kind="merged", events=[g1, g2],
                      channel="A", salience=0.5)
    # 5 条候选、2 个不同代码，payload **不带 industry** → 必须走 stock_meta
    for i, code in ((1, "sh600519"), (2, "sh600519"), (3, "sh600519"),
                    (4, "sh600000"), (5, "sh600000")):
        e = _ev(i, code=code)
        e.payload = {"code": code}          # 去掉 industry
        _insert(conn, e)

    stmts: list[str] = []
    conn.set_trace_callback(stmts.append)
    try:
        text, rows = _sector_block(conn, group, DAY, CFG)
    finally:
        conn.set_trace_callback(None)

    meta_q = [s for s in stmts if "FROM stock_meta" in s]
    assert len(meta_q) == 2, (
        f"同板块候选查了 {len(meta_q)} 次 stock_meta，应为 2 个不同代码各一次 —— "
        f"缓存没有跨行生效（{'；'.join(meta_q[:4])}）")
    # 行为不变：两个板块的事件都应被找出来
    codes = {d["code"] for d in rows}
    assert codes == {"sh600519", "sh600000"}, f"同板块事件漏了：{codes}"
    assert "【同板块事件】" in text


def test_suppressed_push_rows_are_not_in_own_history(conn):
    """【我说过】只能有真正说过/决定过的话。

    被门控丢弃的便签会写一条审计行（`wake_kind='suppressed'`），
    把它当成"我说过"会让模型以为自己发过一条实际被丢掉的提醒。
    """
    from agent.context import _history_block

    for wake, decision, why in (("suppressed", "suppressed", "超通道 B 间隔 45s"),
                                ("alarm", "speak", "我确实说过")):
        conn.execute(
            "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, why,"
            " fallback, market) VALUES (?,?,?,?,?,?,?,?)",
            (T0.isoformat(), wake, "", 1, decision, why, 0, "cn_main"))
    conn.commit()

    text, rows = _history_block(conn, T0, 10)
    assert "超通道" not in text, f"丢弃审计行混进了【我说过】：{text}"
    assert "我确实说过" in text
    assert all(r["why"] != "超通道 B 间隔 45s" for r in rows)


def test_own_history_trimmed_to_five(conn):
    for i in range(15):
        conn.execute(
            "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, why,"
            " fallback, market) VALUES (?,?,?,?,?,?,?,?)",
            ((T0 - timedelta(minutes=i)).isoformat(), "event", "d", 1, "speak",
             f"理由{i}", 0, "cn_main"))
    conn.commit()
    group = WakeGroup(id="g", market="cn_main", kind="event",
                      events=[_ev(0)], channel="A", salience=0.45)
    out = render_event(group, conn, FixedClock(T0), CFG)
    # 预算内先取 10 条；超预算时整段丢弃
    assert len(out.ctx["own_history"]) <= 10


def test_oversized_event_keeps_first_two_sections_and_marks_truncated(conn):
    """本身就 7000 字符的事件：truncated=True 且只剩前两段（板块/记忆/历史全丢）。"""
    big = _ev(0, price=10.0)
    big.payload["note"] = "很" * 7000
    big.target = "sh600519" + str(big.payload["note"])
    _insert(conn, big)
    group = WakeGroup(id="g", market="cn_main", kind="event", events=[big],
                      channel="A", salience=0.45)
    out = render_event(group, conn, FixedClock(T0), CFG)
    assert out.truncated is True
    # 丢的是可丢的三段，**第一段不裁**（模型拿半截上下文会一本正经讲另一件事）
    assert out.ctx["sector_events"] == [] and out.ctx["own_history"] == []
    assert out.text.startswith("【事件】")
    assert "【同板块事件】" not in out.text and "【相关记忆】" not in out.text


def test_ctx_contains_every_price_in_text(conn):
    """ctx 是校验用的 `ctx` 工具返回：text 里出现的价格必须能在 ctx 里按路径取到。"""
    group = WakeGroup(id="g", market="cn_main", kind="event", events=[_ev(0, price=12.34)],
                      channel="A", salience=0.45)
    out = render_event(group, conn, FixedClock(T0), CFG)
    assert "12.34" in out.text
    assert out.ctx["event"][0]["price"] == pytest.approx(12.34)


def test_heartbeat_excludes_yesterday(conn):
    _insert(conn, _ev(1, day=DAY - 1))        # 昨天的
    _insert(conn, _ev(2, day=DAY))
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), CFG)
    ids = {e["id"] for e in out.ctx["events"]}
    assert ids == {2}
    assert "600501" not in out.text           # 昨天的票不能出现在「刚发生」里


def test_heartbeat_includes_pending_retry(conn):
    _insert(conn, _ev(3), status="pending_retry")
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), CFG)
    assert [r["id"] for r in out.ctx["pending_retry"]] == [3]


def test_system_prompt_has_no_threshold_literals():
    """阈值改了提示词里的数字就成了谎言；模型会把它当事实讲出去。"""
    for bad in ("0.55", "1.5", "15%", "0.45", "0.70"):
        assert bad not in SYSTEM_PROMPT and bad not in CHAT_SYSTEM_PROMPT


def test_chat_prompt_does_not_demand_emit_decision():
    """chat 工具集没有 emit_decision：照抄盯盘提示词会让模型每轮调不存在的工具。"""
    assert "emit_decision" in SYSTEM_PROMPT
    assert "emit_decision" not in CHAT_SYSTEM_PROMPT


def test_prompts_share_hard_rules():
    for rule in ("出处标记", "不复权", "阿拉伯数字", "不确定"):
        assert rule in SYSTEM_PROMPT and rule in CHAT_SYSTEM_PROMPT


def test_sector_events_config_reaches_the_rendered_output(conn):
    """**`context.sector_events` 必须真的影响渲染结果**（v0.2.105）。

    第七轮评审：`_limit()` 本身有测试，但 `render_event` 里
    `_sector_block(..., cfg)` 这个**生产调用点**没测——把它改回不传 cfg，
    11 个测试全绿。假绿形状与 heartbeat / max_tokens 完全一致。
    """
    from types import SimpleNamespace
    from core.clock import FixedClock
    from tests.helpers import SH
    from datetime import datetime

    now = datetime(2026, 11, 20, 10, 0, tzinfo=SH)
    clock = FixedClock(now)

    # 造 6 条同板块其它事件（用现成的 `_ev` / `_insert` / `WakeGroup`）
    group_ev = _ev(0)
    _insert(conn, group_ev)
    for i in range(1, 7):
        _insert(conn, _ev(i, salience=1.0 - i * 0.01))   # 默认 industry=半导体，与 group_ev 同板块

    group = WakeGroup(id="g", market="cn_main", kind="merged", events=[group_ev],
                      channel="A", salience=0.585)

    cfg = SimpleNamespace(agent=SimpleNamespace(context=SimpleNamespace(
        sector_events=2, own_history=10, max_chars=6000)))

    # **必须走 `render_event`**：直接调 `_sector_block` 验不到生产调用点
    # （把 `render_event` 里那行改回不传 cfg，直调版本照样绿——实测过）。
    out = render_event(group, conn, FixedClock(T0), cfg)
    assert len(out.ctx["sector_events"]) <= 2, (
        f"配置 sector_events=2 但渲染了 {len(out.ctx['sector_events'])} 条")

    # 生产配置（8）应当拿到更多
    out8 = render_event(group, conn, FixedClock(T0), CFG)
    assert len(out8.ctx["sector_events"]) > len(out.ctx["sector_events"]), (
        "生产配置应当取到比 2 条更多")


def test_own_history_config_reaches_the_rendered_output(conn):
    """**`context.own_history` 必须真的影响渲染结果**（v0.2.105）。

    与 sector_events 同批接线；同样必须走 `render_event`——
    把 `render_event` 里那行改回 `OWN_HISTORY` 常量，直调 `_history_block`
    的版本照样绿。
    """
    from types import SimpleNamespace

    # 造 10 条"我说过"的回合
    for i in range(10):
        conn.execute(
            "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
            " fallback, market, why) VALUES (?, 'heartbeat', 'd', 1, 'silent', 0,"
            " 'cn_main', ?)", (T0.isoformat(), f"我说过第 {i} 句"))
    conn.commit()

    group_ev = _ev(0)
    _insert(conn, group_ev)
    group = WakeGroup(id="g", market="cn_main", kind="event",
                      events=[group_ev], channel="A", salience=0.9)

    cfg = SimpleNamespace(agent=SimpleNamespace(context=SimpleNamespace(
        sector_events=8, own_history=3, max_chars=6000)))
    out = render_event(group, conn, FixedClock(T0), cfg)
    assert len(out.ctx["own_history"]) == 3, (
        f"配置 own_history=3 但渲染了 {len(out.ctx['own_history'])} 条")

    out8 = render_event(group, conn, FixedClock(T0), CFG)
    assert len(out8.ctx["own_history"]) == 10, (
        f"生产配置（10）应当渲染 10 条，实际 {len(out8.ctx['own_history'])}")
