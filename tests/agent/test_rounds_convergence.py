"""回合收敛：最后一轮必须被要求收场，多事件组的轮数要跟着事件数涨。

实测 2026-12-17（弱信号合批上线后当天）：事件回合 117 个里 **43 个 timeout**
（37%，前一天 16 个），其中跑到 `rounds=3` 的有 78 个——模型把三轮全花在查数据上，
一轮不留给 `emit_decision`，于是白烧三轮 LLM、当天 38 条自选股事件最终 `gave_up`
（从未送达）。合批之后一组可能含 5 条事件，3 轮更不够用。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.context import Rendered
from agent.loop import Deps, Trigger, run_with_deadline
from agent.main import event_rounds
from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from llm.budget import Budget
from llm.tools import ToolRegistry
from tests.helpers import SH

CFG = load_config(Path("config"))
T0 = datetime(2026, 12, 17, 10, 30, tzinfo=SH)

NOTE_MARK = "最后一轮"


class ToolCall:
    def __init__(self, name, args):
        self.id = name
        self.name = name
        self.function = SimpleNamespace(name=name,
                                        arguments=json.dumps(args, ensure_ascii=False))

    def get(self, key, default=None):
        return getattr(self, key, default)


class Step:
    def __init__(self, tool_calls=None):
        self.tool_calls = tool_calls or []


class FakeLlm:
    def __init__(self, script):
        self.script = list(script)
        self.sent = []

    async def chat(self, messages, tools=None, max_tokens=None, timeout_s=None,
                   deduct=None, est_in=0, on_attempt=None):
        self.sent.append([dict(m) for m in messages])
        step = self.script.pop(0) if self.script else Step()
        return SimpleNamespace(content="", tool_calls=step.tool_calls, attempts=1,
                               usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20))


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "l.db")
    migrate(c)
    return c


def deps_for(conn, script):
    clock = FixedClock(T0)
    return Deps(conn=conn, cfg=CFG, clock=clock, llm=FakeLlm(script),
                budget=Budget(conn, "agent", CFG.llm.budget.agent),
                tools=ToolRegistry(conn, CFG, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=SimpleNamespace(
                    second_segment=lambda *a, **k: "p1", agent_note=lambda *a, **k: "p2",
                    open_second_segment=lambda *a, **k: "p3",
                    confirm_card=lambda *a, **k: "p4"),
                westock=None)


def ev_trigger(n_events=1, budget=3):
    events = [SimpleNamespace(id=10 + i, kind="watch_rule", scope="stock",
                              target=f"sh60000{i}", agent_status="escalated")
              for i in range(n_events)]
    group = SimpleNamespace(channel="B", id="g1", market="cn_main", events=events, watch=True)
    return Trigger(wake_kind="event", group=group, events=events, channel="B",
                   market="cn_main", rounds_budget=budget, deadline_s=0)


def query_step():
    return Step(tool_calls=[ToolCall("get_quote", {"code": "sh600000"})])


def emit_step():
    return Step(tool_calls=[ToolCall("emit_decision",
                                     {"speak": False, "why_silent": "没有可核的新事实（ctx）"})])


async def test_final_round_is_asked_to_converge(conn):
    """三轮上限的回合：第三次调用必须带上「这是最后一轮，请直接 emit_decision」的提醒。"""
    d = deps_for(conn, [query_step(), query_step(), query_step()])
    r = await run_with_deadline(ev_trigger(budget=3), d)
    assert len(d.llm.sent) == 3 and r.decision.kind == "timeout"
    assert not any(NOTE_MARK in m.get("content", "") for m in d.llm.sent[0])
    assert not any(NOTE_MARK in m.get("content", "") for m in d.llm.sent[1])
    assert any(NOTE_MARK in m.get("content", "") for m in d.llm.sent[2]), (
        "最后一轮没有要求收场，模型会继续查数据把回合烧成 timeout")


async def test_no_note_before_the_final_round(conn):
    """两轮就收场的正常回合不该收到任何提醒（否则每轮都在多花 token）。"""
    d = deps_for(conn, [query_step(), emit_step()])
    r = await run_with_deadline(ev_trigger(budget=3), d)
    assert r.decision.kind == "silent"
    assert all(not any(NOTE_MARK in m.get("content", "") for m in sent) for sent in d.llm.sent)


def test_event_rounds_grow_with_group_size():
    """一组 N 条事件要查 N 只票，3 轮兜不住；按事件数补轮数，并设上限防失控。"""
    assert event_rounds(3, 1) == 3
    assert event_rounds(3, 2) == 4
    assert event_rounds(3, 3) == 5
    assert event_rounds(3, 5) == 6
    assert event_rounds(3, 50) == 6, "额外轮数没有上限，一组 50 条会把额度烧穿"
    assert event_rounds(3, 0) == 3
