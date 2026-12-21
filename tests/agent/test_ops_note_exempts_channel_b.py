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
from notify.policy import channel_b_today
from tests.helpers import SH
from datetime import datetime


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


def _pusher(conn, cap=15, extra=0, notify_cap=60, gap=0):
    from core.config import load_config
    from pathlib import Path

    cfg = load_config(Path("config"))
    # FrozenDict 不能改：用 SimpleNamespace 覆盖要用的两个字段
    from types import SimpleNamespace
    cfg = SimpleNamespace(
        agent=SimpleNamespace(channel_b_daily_cap=cap,
                              channel_b_critical_extra=extra,
                              agent_note_min_gap_s=gap),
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


# ---- 豁免通知不能反占行情额度（v0.2.227，评审 P1）-------------------------
#
# 原来的实现只是让运维通知**绕过**上限，它照样以 `kind='agent_note'` 写进
# `push_log`，于是 `channel_b_today()` 也把它数进去：8 条普通 + 1 条豁免之后，
# 当天只剩 6 个普通名额——白丢一个。修法是给豁免行单独的 kind，让它天然
# 不进行情额度的计数；间隔节流与 seq 编号也必须跟着分开看。


def test_ops_note_does_not_eat_a_channel_b_slot(conn):
    """8 条普通 + 1 条运维之后，普通便签还能再发 7 条（而不是 6 条）。"""
    _fill(conn, 8)
    p = _pusher(conn, cap=15)
    assert p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="ops"),
                        None, None, None, exempt_from_total_cap=True,
                        exempt_from_channel_b_cap=True, critical=True), "运维通知没发出去"

    accepted = 0
    for _ in range(10):
        if p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="x"),
                        None, None, None):
            accepted += 1
    assert accepted == 7, (
        f"运维通知吃掉了行情额度：8 条普通之后只发出 {accepted} 条（应为 7）")


def test_ops_note_is_stored_with_its_own_kind(conn):
    """运维通知必须与行情便签分开记账，计数才知道该排除谁。"""
    _fill(conn, 1)
    p = _pusher(conn, cap=15)
    p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="ops"),
                 None, None, None, exempt_from_total_cap=True,
                 exempt_from_channel_b_cap=True, critical=True)
    kind = conn.execute("SELECT kind FROM push_log ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert kind == "agent_note_ops", f"运维通知仍记成行情便签：{kind}"
    assert channel_b_today(conn, 20261207) == 1, "运维通知被算进了通道 B 计数"


def test_ops_note_does_not_open_the_gap_throttle(conn):
    """运维通知不能把普通便签的间隔节流打开。

    `last_agent_note_at()` 只该看行情便签：收盘清扫的通知刚发完，用户下一句
    真正需要看的行情提醒不该因此被静默 45 秒。
    """
    p = _pusher(conn, cap=15, gap=600)
    assert p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="ops"),
                        None, None, None, exempt_from_total_cap=True,
                        exempt_from_channel_b_cap=True, critical=True)
    seq = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="y"),
                       None, None, None)
    assert seq, "运维通知之后的第一条普通便签被间隔节流挡掉了"


def test_ops_note_does_not_eat_the_total_notify_cap(conn):
    """运维通知也不该占 `notify.daily_cap`(60) 的最后一个名额。

    v0.2.227 只修了通道 B；独立评审指出同一缺陷还在总额度上：
    59 条行情 + 1 条运维 → `pushed_today` 数到 60，下一条普通便签被压。
    而 60 那份额度是保护 P1/P0 不被淹没的（`agent/push.py` 自己的注释）。
    """
    _fill(conn, 59)
    p = _pusher(conn, cap=1000, notify_cap=60)
    assert p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="ops"),
                        None, None, None, exempt_from_total_cap=True,
                        exempt_from_channel_b_cap=True, critical=True), "运维通知没发出去"

    regular = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="x"),
                           None, None, None)
    assert regular, "运维通知占掉了推送总额度的最后一个名额，下一条普通便签被压"
    blocked = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="y"),
                           None, None, None)
    assert blocked is None, "总额度真的满了却仍放行——豁免不能把日上限整体取消"


def test_ops_and_regular_notes_get_different_seq_ids(conn):
    """seq 编号必须覆盖两种 kind：撞号会让 ntfy 把一条通知当成另一条的更新。"""
    p = _pusher(conn, cap=15)
    ops = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="ops"),
                       None, None, None, exempt_from_total_cap=True,
                       exempt_from_channel_b_cap=True, critical=True)
    regular = p.agent_note(TurnDecision(kind="speak", speak=True, level="P2", body="x"),
                           None, None, None)
    assert ops and regular and ops != regular, f"seq 撞号：{ops!r} / {regular!r}"


# ---- 三个调用点必须真的带上豁免（v0.2.227 评审：原来只测 pusher 参数，
#      删掉 main.py 里的 flag 仍全绿）----------------------------------------


def _recording_boss(conn, when):
    """返回记录每次 agent_note 关键字参数的 AgentMain。"""
    from types import SimpleNamespace
    from agent.main import AgentMain

    calls = []

    class _Pusher:
        def agent_note(self, decision, *a, **kw):
            calls.append((decision.body, kw))
            return "seq-1"

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(
        conn=conn, pusher=_Pusher(),
        cfg=SimpleNamespace(agent=SimpleNamespace(channel_b_daily_cap=15,
                                                  channel_b_morning_cap=8)))
    b.clock = _Clock(when)
    return b, calls


def test_cap_notice_call_site_is_exempt(conn):
    b, calls = _recording_boss(conn, datetime(2026, 12, 7, 17, 50, tzinfo=SH))
    b._notify_cap_exhausted(b.clock.now())
    assert calls, "满额通知没发"
    assert calls[0][1].get("exempt_from_channel_b_cap") is True, \
        "满额通知自己占了一个行情名额，最需要它的时候正好发不出去"


def test_give_up_notice_call_site_is_exempt():
    """`_flush_give_up` 的计数器由生产路径推导，测试不能手设（见
    `test_no_manual_internal_state`）；这里用 AST 钉住它的调用参数。

    删掉 `main.py` 里的 `exempt_from_channel_b_cap=True` 立刻红——
    原来的用例只测 pusher 参数，正是这个洞。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/main.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_flush_give_up")
    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "agent_note"]
    assert calls, "_flush_give_up 没有调用 agent_note"
    assert any(k.arg == "exempt_from_channel_b_cap"
               and isinstance(k.value, ast.Constant) and k.value.value is True
               for c in calls for k in c.keywords), \
        "放弃回访的通知没有显式豁免通道 B（会占行情名额）"
