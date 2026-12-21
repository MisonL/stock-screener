"""模型必须看得见「今天最多还能兑现几条回访」。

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

报给模型的数取**排期名额与通道 B 推送额度的较小者**（评审 P2）：上午只花
`channel_b_morning_cap`(8) 条，额度花完后 `agent_note` 直接丢便签——只报排期余量
等于把空头承诺从「排不上」换成「说了等于没说」。
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agent.attention import EventRow, WakeGroup
from agent.context import render_event, render_heartbeat
from agent.main import AgentMain
from core.clock import FixedClock, SH
from core.db import connect, migrate
from core.config import load_config
from pathlib import Path
import tempfile

T0 = datetime(2026, 12, 10, 10, 30, tzinfo=SH)          # 上午：受 morning_cap 约束
T_AFTERNOON = datetime(2026, 12, 10, 14, 5, tzinfo=SH)
REOPEN = datetime(2026, 12, 10, 13, 30, tzinfo=SH)
DAY = 20261210
DAY_ISO = "2026-12-10"
CFG = load_config(Path("config"))


def _cfg(daily=15, morning=8, max_chars=6000):
    """显式配置：测试里的 15/8 不能依赖站点 YAML 恰好是这个数。"""
    return SimpleNamespace(agent=SimpleNamespace(
        channel_b_daily_cap=daily, channel_b_morning_cap=morning,
        context=SimpleNamespace(max_chars=max_chars)))


C = _cfg()


def _queue(conn, n, *, day=DAY_ISO):
    for i in range(n):
        conn.execute(
            "INSERT INTO agent_schedule(created_at, due_at, market, target, note, status)"
            " VALUES (?,?,?,?,?,'pending')",
            (f"{day}T09:00:00+08:00", f"{day}T10:{i:02d}:00+08:00", "cn_main",
             f"sh6000{i:02d}", "回访", ))
    conn.commit()


def _notes(conn, n):
    """今天已经推出去的通道 B 便签条数（`channel_b_today` 的口径）。"""
    for i in range(n):
        conn.execute(
            "INSERT INTO push_log(ts, code, kind, level, seq_id, segment, trade_date, status)"
            " VALUES (?,?,?,?,?,1,?, 'accepted')",
            (T0.isoformat(), f"sh6000{i:02d}", "agent_note", "P1", f"s{i}", DAY))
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


def _room(conn, when=T0, cfg=None):
    return render_heartbeat(when - timedelta(minutes=5), conn, FixedClock(when),
                            cfg or C).ctx["review_room"]


def _fresh_conn():
    c = connect(Path(tempfile.mkdtemp()) / "r.db")
    migrate(c)
    return c


# ---- 报给模型的数 ----------------------------------------------------------

def test_morning_push_cap_binds_before_the_queue(conn):
    """**评审 P2**：排期还有 10 个名额，但上午 8 条推送额度已花完 —— 不能说还能排。

    这时回访照样会跑，只是 `agent_note` 把便签丢掉：报排期余量等于换一种空头承诺。
    """
    _queue(conn, 5)
    _notes(conn, 8)
    room = _room(conn)
    assert room["schedule_left"] == 10 and room["push_left"] == 0
    assert room["left"] == 0
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), C)
    assert "不要承诺稍后回访" in out.text


def test_reopen_window_uses_its_own_cap(conn):
    """13:00-14:00 用「上午 8 + 午后 3」= 11：已用 9 条时只剩 2 次，不是 6 次。

    与闸门同源（`notify.policy.channel_b_window_cap`）：这里报 6 次、闸门只放 2 次，
    就是又一次「告诉模型还能排、推送侧把它丢掉」。
    """
    _queue(conn, 5)                    # schedule_left = 10
    _notes(conn, 9)                    # push_left = 11 - 9 = 2
    room = _room(conn, REOPEN)
    assert room["push_cap"] == 11 and room["push_left"] == 2 and room["left"] == 2


def test_afternoon_uses_the_daily_cap(conn):
    """13:00 之后上限回到 15：已用 12 条时还能兑现 3 次，取较小的那一边。"""
    _queue(conn, 5)                    # schedule_left = 10
    _notes(conn, 12)                   # push_left = 3
    room = _room(conn, T_AFTERNOON)
    assert room["push_cap"] == 15 and room["push_left"] == 3 and room["left"] == 3
    out = render_heartbeat(T_AFTERNOON - timedelta(minutes=5), conn, FixedClock(T_AFTERNOON), C)
    assert "还能兑现 3 次" in out.text and "已排 5/15" in out.text


def test_queue_can_bind_too(conn):
    """反过来：推送额度多、排期只剩 1 个时，报的也是 1。"""
    _queue(conn, 14)
    _notes(conn, 0)
    assert _room(conn)["left"] == 1


def test_full_queue_says_stop_promising(conn):
    """排满时不能只报数字，要明确说「不要承诺稍后回访」。"""
    _queue(conn, 15)
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), C)
    assert out.ctx["review_room"]["left"] == 0
    assert "已用完" in out.text and "不要承诺" in out.text


def test_event_turn_carries_it_too(conn):
    """事件回合同样要看到——被拒的排期里大半来自事件回合。"""
    conn.execute("INSERT INTO event_log(id, ts, trade_date, market, kind, scope, target,"
                 " payload, salience, agent_status, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (1, T0.isoformat(), DAY, "cn_main", "breakout", "stock", "sh600519",
                  '{"code":"sh600519","price":32.9}', 0.9, "new", "k0"))
    conn.commit()
    _queue(conn, 15)
    out = render_event(_group(), conn, FixedClock(T0), C)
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
    out = render_heartbeat(T0 - timedelta(hours=3), conn, FixedClock(T0),
                           _cfg(max_chars=120))
    assert out.truncated is True
    assert "回访" in out.text


def test_line_names_the_citation_path(conn):
    """**评审 P2**：得把出处路径写进行里。

    模型若自己猜一个 `ctx.review_room.remaining`，`llm/grounding.py` 判 `path_missing`
    → 白烧一次重写调用 → 仍错就把整句换成「数据校验失败，请查网页。」，
    正是它自己记的 26%~37% 那个生产故障形态。
    """
    _queue(conn, 3)
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), C)
    assert "ctx.review_room.left" in out.text


def test_no_capacity_config_says_nothing(conn):
    """读不到 `channel_b_daily_cap` 时宁可不写，也不能编一个数给模型当事实。"""
    _queue(conn, 3)
    cfg = SimpleNamespace(agent=SimpleNamespace(context=SimpleNamespace(max_chars=6000)))
    out = render_heartbeat(T0 - timedelta(minutes=5), conn, FixedClock(T0), cfg)
    assert "review_room" not in out.ctx
    assert "回访" not in out.text


def test_works_with_the_shipped_config():
    """站点 YAML 里那两个键必须还在（改名会让上面的显式配置测试失去意义）。"""
    assert int(CFG.agent.channel_b_daily_cap) == 15
    assert int(CFG.agent.channel_b_morning_cap) == 8


# ---- 闸门与口径 ------------------------------------------------------------

def test_context_agrees_with_the_gate(conn):
    """**口径不许分家**：闸门放不放行，必须与上下文报的「排期余」一致。

    `left`（能兑现几条）可以比 `schedule_left` 更小——那是**保守方向**：
    模型少承诺、闸门仍放行，不会骗用户。反过来（报 0 却偷偷排上）才是事故。
    """
    for n in (0, 13, 14, 15, 20):
        c2 = _fresh_conn()
        _queue(c2, n)
        room = _room(c2)
        allowed = _boss(c2)._alarm_room(T0 + timedelta(minutes=30))
        assert allowed is (room["schedule_left"] > 0), f"pending={n}"
        assert room["left"] <= room["schedule_left"]


def test_gate_fails_open_when_cap_unreadable(conn):
    """**评审 P2**：闸门读不出名额时按「有位置」放行（沿用 v0.2.224 的 fail-open）。

    这条改动把判断挪进了 `review_room`，不钉住的话「读不到就当排得下」只剩口述。
    """
    _queue(conn, 99)
    for bad in (None, "abc"):
        assert _boss(conn, cap=bad)._alarm_room(T0 + timedelta(minutes=30)) is True


def test_unreadable_cap_returns_nothing(conn):
    from agent.schedule import followup_room

    assert followup_room(conn, SimpleNamespace(channel_b_daily_cap=None), T0) is None
    assert followup_room(conn, SimpleNamespace(channel_b_daily_cap="abc"), T0) is None


def test_zero_cap_is_full_not_unknown(conn):
    """`channel_b_daily_cap: 0` 是「通道 B 关着」，不是「读不到」——照实报满。"""
    from agent.schedule import followup_room

    assert followup_room(conn, SimpleNamespace(channel_b_daily_cap=0), T0)["left"] == 0
    assert _boss(conn, cap=0)._alarm_room(T0 + timedelta(minutes=30)) is False


def test_missing_push_log_degrades_to_schedule_only(conn):
    """老库没有 `push_log` 时只报排期那一半，不能因为查不到表就把整个回合弄挂。"""
    c2 = _fresh_conn()
    _queue(c2, 12)
    c2.execute("DROP TABLE push_log")
    c2.commit()
    room = _room(c2)
    assert room["push_left"] is None and room["left"] == 3


def test_schedule_day_handles_naive_and_aware():
    """带时区的 due 要按上海时区取日期：跨零点时 UTC 日期会差一天。"""
    from agent.schedule import schedule_day

    aware = datetime(2026, 12, 9, 16, 30, tzinfo=timezone.utc)   # 北京时间 12-10 00:30
    assert schedule_day(aware) == "2026-12-10"
    assert schedule_day(datetime(2026, 12, 10, 0, 30)) == "2026-12-10"
