"""模型必须看得见「今天还能排几条回访」。

v0.2.224 加 `_alarm_room()` 时的原话是「宁可少排、**让模型在排期时做取舍**」，
但取舍所需的那个数从来没进过上下文：模型照常每轮承诺「我 30 分钟后再来看」，
`_run()` 在推送**之后**静默拒排，`agent.schedule.refused.<日>` 就是这件事的计数。

生产实测（本机 market.db，只读查询）：

| 日期 | 被拒的排期 | 收盘仍 pending |
|------|-----------|---------------|
| 2026-12-09 | 33 | — |
| 2026-12-10 | 24 | 6 |

每一条被拒的排期都是一句已经发出去、并且不会兑现的承诺。收盘说明（v0.2.227）
只是事后承认，用户当时已经被骗过一次了。

修法是把门限**在模型说话之前**告诉它，并且和闸门用同一个计数口径——
本文件的最后一条测试钉的就是这件事：告诉模型的数和实际拦它的数不许分家。
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agent.context import render_event, render_heartbeat
from agent.attention import EventRow, WakeGroup
from agent.main import AgentMain
from core.clock import FixedClock, SH
from core.config import load_config
from pathlib import Path

T0 = datetime(2026, 12, 10, 10, 30, tzinfo=SH)
DAY = 20261210
DAY_ISO = "2026-12-10"
CFG = load_config(Path("config"))


def _queue(conn, n, *, day=DAY_ISO, market="cn_main"):
    for i in range(n):
        conn.execute(
            "INSERT INTO agent_schedule(created_at, due_at, market, target, note, status)"
            " VALUES (?,?,?,?,?,'pending')",
            (f"{day}T09:00:00+08:00", f"{day}T10:{i:02d}:00+08:00", market,
             f"sh6000{i:02d}", "回访"))
    conn.commit()


def _ev(i=0, code="sh600519"):
    return EventRow(id=i + 1, ts=T0.isoformat(), trade_date=DAY, market="cn_main",
                    kind="breakout", scope="stock", target=code,
                    payload={"code": code, "industry": "白酒", "price": 32.9},
                    salience=0.9, dedupe_key=f"k{i}")


def _group():
    return WakeGroup(id="g", market="cn_main", kind="merged", events=[_ev()],
                     channel="B", salience=0.9)


def _boss(conn, cap=15):
    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(
        conn=conn,
        cfg=SimpleNamespace(agent=SimpleNamespace(channel_b_daily_cap=cap)),
    )
    b.clock = SimpleNamespace(now=lambda: T0, today=lambda: DAY)
    return b


def test_heartbeat_shows_remaining_slots(conn):
    """还剩 3 个名额时，上下文要写清「还能再排 3 条」，并且能被出处校验引用。"""
    _queue(conn, 12)
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), CFG)
    assert out.ctx["review_room"] == {"day": DAY_ISO, "used": 12, "cap": 15, "left": 3}
    assert "12/15" in out.text and "还能再排 3 条" in out.text


def test_full_queue_tells_the_model_to_stop_promising(conn):
    """排满时不能只报数字，要明确说「不要再承诺稍后回访」。"""
    _queue(conn, 15)
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), CFG)
    assert out.ctx["review_room"]["left"] == 0
    assert "已排满" in out.text and "不要承诺" in out.text


def test_event_turn_carries_it_too(conn):
    """事件回合同样要看到——被拒的排期里大半来自事件回合。"""
    conn.execute("INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target,"
                 " payload, salience, agent_status, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (1, T0.isoformat(), DAY, "cn_main", "breakout", "stock", "sh600519",
                  '{"code":"sh600519","price":32.9}', 0.9, "new", "k0"))
    conn.commit()
    _queue(conn, 15)
    out = render_event(_group(), conn, FixedClock(T0), CFG)
    assert out.ctx["review_room"]["left"] == 0
    assert "回访" in out.text


def test_room_survives_truncation(conn):
    """超预算裁剪时也不能把它裁掉：裁掉就等于退回「模型看不见容量」的老行为。"""
    _queue(conn, 15)
    for i in range(30):
        conn.execute(
            "INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target,"
            " payload, salience, agent_status, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (1000 + i, T0.isoformat(), DAY, "cn_main", "breakout", "stock",
             f"sh60{i:04d}", '{"price":1.5}', 0.8, "new", f"t{i}"))
    conn.commit()
    cfg = SimpleNamespace(agent=SimpleNamespace(
        context=SimpleNamespace(max_chars=120), channel_b_daily_cap=15))
    out = render_heartbeat(T0 - timedelta(hours=3), conn, FixedClock(T0), cfg)
    assert out.truncated is True
    assert "回访" in out.text


def test_no_capacity_config_says_nothing(conn):
    """读不到 `channel_b_daily_cap` 时宁可不写，也不能编一个数给模型当事实。"""
    _queue(conn, 3)
    cfg = SimpleNamespace(agent=SimpleNamespace(context=SimpleNamespace(max_chars=6000)))
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), cfg)
    assert "review_room" not in out.ctx
    assert "回访" not in out.text


def test_context_agrees_with_the_gate(conn):
    """**口径不许分家**：上下文说的「还能排 N 条」与 `_alarm_room()` 的放行必须一致。

    分家时模型会按提示说话、闸门按另一套数拒绝，比完全不给数更糟。
    """
    for n in (0, 13, 14, 15, 20):
        c2 = _fresh_conn()
        _queue(c2, n)
        out = render_heartbeat(T0 - timedelta(minutes=5), c2, FixedClock(T0), CFG)
        allowed = _boss(c2)._alarm_room(T0 + timedelta(minutes=30))
        assert allowed is (out.ctx["review_room"]["left"] > 0), f"used={n}"


def _fresh_conn():
    from core.db import connect, migrate
    import tempfile

    path = Path(tempfile.mkdtemp()) / "r.db"
    c = connect(path)
    migrate(c)
    return c


def test_unreadable_cap_returns_nothing(conn):
    """配置读不出整数时 `review_room` 给 None，让上层「不提容量」而不是编一个。"""
    from agent.schedule import review_room

    assert review_room(conn, None, DAY_ISO) is None
    assert review_room(conn, "abc", DAY_ISO) is None


def test_zero_cap_is_full_not_unknown(conn):
    """`channel_b_daily_cap: 0` 是「通道 B 关着」，不是「读不到」——照实报满。"""
    from agent.schedule import review_room

    assert review_room(conn, 0, DAY_ISO)["left"] == 0
    assert _boss(conn, cap=0)._alarm_room(T0 + timedelta(minutes=30)) is False


def test_schedule_day_handles_naive_and_aware():
    """带时区的 due 要按上海时区取日期：跨零点时 UTC 日期会差一天。"""
    from agent.schedule import schedule_day

    aware = datetime(2026, 12, 9, 16, 30, tzinfo=timezone.utc)   # 北京时间 12-10 00:30
    assert schedule_day(aware) == "2026-12-10"
    assert schedule_day(datetime(2026, 12, 10, 0, 30)) == "2026-12-10"
