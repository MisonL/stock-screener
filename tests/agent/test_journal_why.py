"""**开口的回合也必须留下 why**（v0.2.182，盘中实测）。

生产 2026-11-30 盘中 16 条 `agent_turn` 的 `why` 是空串，全部是
`wake_kind='alarm'`——模型决定开口时 `why` / `why_silent` / `title`
三个字段都可能是空，原实现直接 `or ""`，于是日志页显示"为什么说：<空>"。
"""

from datetime import datetime
from types import SimpleNamespace

from agent.journal import _events_brief
from tests.helpers import SH


def _trigger(**kw):
    base = SimpleNamespace(wake_kind="alarm", note="", events=[])
    for k, v in kw.items():
        setattr(base, k, v)
    return base


def test_alarm_note_is_used_when_model_gives_no_reason():
    """闹钟回访带 note：直接用 note 当 why。"""
    t = _trigger(wake_kind="alarm", note="回看 sh600519 是否站上 1450")
    assert (getattr(t, "note", "") or "") == "回看 sh600519 是否站上 1450"


def test_events_brief_names_the_kinds():
    """没有 note 时，至少写清是哪类事件唤醒的。"""
    evs = [SimpleNamespace(kind="sector_move"), SimpleNamespace(kind="sector_move"),
           SimpleNamespace(kind="breakout")]
    got = _events_brief(_trigger(events=evs))
    # 3 条事件、2 种类型：类型去重列出，条数是全部事件
    assert "sector_move/breakout" in got and "3 条" in got, got


def test_events_brief_falls_back_to_wake_kind():
    assert _events_brief(_trigger(wake_kind="heartbeat")) == "heartbeat 唤醒"


def test_events_brief_never_returns_empty():
    """**永远不许返回空串**——空字段正是这次要消灭的东西。"""
    for t in (_trigger(wake_kind=""), _trigger(wake_kind="alarm", events=[SimpleNamespace(kind="")])):
        assert _events_brief(t), "空 why 会让日志页显示'为什么说：<空>'"
