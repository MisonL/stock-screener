"""上游日额度用尽的 429：一次失败就熔断，不重试 3 次把开盘段卡死。

生产实测 2026-12-17 / 12-18 上午：中转站免费额度「每天（北京时间）最多 1 积分」
用尽后返回 429，正文里写明 `Daily usage limit exceeded ... resets at ...`。
`retry_on: [429]` 把这种**等一天才恢复**的 429 和「稍后再来」的突发限流当成
同一种：每次重试 3 次、单次 attempt 24~285 秒——09:20-09:47 连续 23 个回合
全死在同一个错误上，开盘段 27 分钟没人说话，7 条事件被回收成 gave_up。

修法分两层：
1. `llm/client.py`：识别「日额度用尽」正文 → `QuotaExhausted`，本端点不重试；
2. `agent/main.py`：回合结果里看到这个原因 → 暂停 5 分钟不调模型（事件保持
   `new`、闹钟不认领、开盘回合不消耗尝试次数），额度恢复后照常工作。
"""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agent.context import Rendered
from agent.loop import QUOTA_EXHAUSTED_WHY, Deps, _map_llm_error
from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from llm.budget import Budget
from llm.client import (LlmClient, QuotaExhausted, RetriesExhausted,
                        _looks_like_quota_exhausted)
from llm.tools import ToolRegistry
from tests.helpers import SH

CFG = load_config(Path("config"))

_QUOTA_429 = ("Daily usage limit exceeded: at most 1 pt per day (Beijing time) "
              "for this key. It resets at 2026-12-19 00:00 UTC+8. 已达额度上限")
_RATELIMIT_429 = "Rate limit reached: 12 requests per minute. Try again in 1.2s."


def _err_body(msg):
    return {"error": {"message": msg, "type": "rate_limit_error", "code": None}}


def _ok_body(content="ok"):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": CFG.llm.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _mock(script):
    """`script` 是 [(状态码, 正文), ...]；返回 (客户端, 请求列表)。"""
    requests = []

    def handler(request):
        requests.append(request)
        status, body = script.pop(0) if len(script) > 1 else script[0]
        return httpx.Response(status, json=body)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    return LlmClient(CFG, http_client=http), requests


def test_classify_quota_vs_burst():
    assert _looks_like_quota_exhausted(_QUOTA_429) is True
    assert _looks_like_quota_exhausted(_RATELIMIT_429) is False
    assert _looks_like_quota_exhausted("boom") is False


async def test_daily_quota_429_is_not_retried():
    """日额度用尽的 429：只打一次就抛 `QuotaExhausted`。"""
    client, requests = _mock([(429, _err_body(_QUOTA_429)), (200, _ok_body())])

    with pytest.raises(QuotaExhausted) as exc:
        await client.chat([{"role": "user", "content": "hi"}])

    assert isinstance(exc.value, RetriesExhausted), \
        "QuotaExhausted 必须仍能被 failover / 上层降级接住"
    assert len(requests) == 1, f"日额度用尽的 429 还重试了（发了 {len(requests)} 次）"


async def test_burst_429_is_still_retried():
    """突发限流（几秒后就好）照旧重试——别把两类 429 混为一谈。"""
    client, requests = _mock([(429, _err_body(_RATELIMIT_429)), (200, _ok_body())])

    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result.message.content == "ok"
    assert len(requests) == 2, "突发限流没有被重试"


def test_quota_error_maps_to_distinct_why():
    """回合失败原因必须与其它 429/timeout 分开——`AgentMain` 靠前缀识别暂停。"""
    decision = _map_llm_error(QuotaExhausted(_QUOTA_429, attempts=1))
    assert decision.kind == "timeout"
    assert decision.why.startswith(QUOTA_EXHAUSTED_WHY)


def test_quota_pause_gate():
    """暂停窗口内不 poll / 不跑回合；窗口过后自动恢复。"""
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    now = datetime(2026, 12, 18, 9, 30, tzinfo=SH)
    assert b._quota_paused(now) is False
    b._quota_paused_until = now + timedelta(seconds=300)
    assert b._quota_paused(now) is True
    assert b._quota_paused(now + timedelta(seconds=299)) is True
    assert b._quota_paused(now + timedelta(seconds=300)) is False


def _deps(tmp_path, *, exc=None):
    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "q.db")
    migrate(conn)
    now = datetime(2026, 12, 18, 9, 30, tzinfo=SH)
    clock = FixedClock(now)

    class _Llm:
        async def chat(self, *a, **k):
            if exc is not None:
                raise exc
            raise AssertionError("不该被调用")

    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_Llm(),
                budget=Budget(conn, "agent", (0, 0), clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=None, westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None
    return deps, conn, clock, now


async def test_quota_failure_enters_pause_window(tmp_path):
    """回合撞上额度用尽 → 进入暂停窗口（事件不再被升级）。"""
    from agent.main import AgentMain

    deps, conn, clock, now = _deps(tmp_path, exc=QuotaExhausted(_QUOTA_429, attempts=1))
    main = AgentMain(deps, clock)

    await main._run(main._trigger("heartbeat", rounds=3, deadline=0))

    assert main._quota_paused(now) is True, "回合报了额度用尽，但没进入暂停窗口"
    row = conn.execute(
        "SELECT decision, why FROM agent_turn ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == "timeout" and row[1].startswith(QUOTA_EXHAUSTED_WHY)


async def test_paused_agent_does_not_poll_events(tmp_path):
    """暂停期间**不 poll**：事件保持 `new`，不会被标成 escalated 后回收成 gave_up。

    生产实测 2026-12-18：额度用尽期间 19 个事件回合全废，7 条事件到收盘仍是
    `gave_up`（收盘清扫把 pending_retry 判成「收盘未接手」）。
    """
    from agent.main import AgentMain

    deps, conn, clock, now = _deps(tmp_path, exc=QuotaExhausted(_QUOTA_429, attempts=1))
    main = AgentMain(deps, clock)
    main._quota_paused_until = now + timedelta(seconds=300)

    polled = []
    main.attention.poll = lambda: polled.append(1) or []

    await main._once()

    assert polled == [], "暂停期间还在 poll 事件（会白升级一批事件再被回收）"
