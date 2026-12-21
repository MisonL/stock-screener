"""08:55 自检的 LLM 探针：超时口径与失败原因。

生产教训（近 30 天 5 条 P1「自检失败：llm」）：

- 12-15 08:55:00 —— 探针 `max_tokens: 1`，deepseek-flash 先出思考标记再出正文，
  必然 `finish_reason=length` + 空 content；09:17 第一个回合就成功。v0.2.239 已修。
- 12-16 08:55:10 —— 已经在 v0.2.242 之后（12-16 13:12 那条「13:00-14:00 额度已用完」
  的补答只有 v0.2.242 才有），max_tokens=64 的修复**确实在跑**，却仍然报 llm；
  而 09:17:12 起当天 589 次调用全部正常。告警落在 08:55:00 起第 10 秒——
  正好是 `_llm_probe` 里写死的 `timeout=10`。

`config/llm.yaml` 自己就写着：同一站点实测「中转站繁忙时段单次调用要 23–31 秒
（连只回 1 个 token 的请求也是，是网关排队，不是生成慢）」，真回合因此配的是
`agent_call_s: 0`（不设业务上限）+ 3 次重试。探针用 10 秒硬超时去判同一条链路，
等于用比业务更严的尺子量业务——网关一排队就推一条假 P1。

第二件事同样要命：**失败原因哪个字节都没留下**。`self_check` 把异常吞成 `False`，
告警只有「自检失败：llm」，进程日志又随容器重建清空（v0.2.240 同一教训），
于是 12-16 那条现在只能靠告警落在第 10 秒反推——复盘成本比修它更高。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


def _cfg(agent_call_s=0):
    return SimpleNamespace(llm=SimpleNamespace(
        base_url="https://llm.example/v1", api_key_env="LLM_API_KEY",
        model="deepseek-flash",
        timeouts=SimpleNamespace(agent_call_s=agent_call_s)))


class _Resp:
    def __init__(self, status_code=200):
        self.status_code = status_code

    def json(self):
        return {"healthy": True}


@pytest.fixture
def net(monkeypatch):
    """挡住真网络；`net["_status"]` 改返回码、`net["_raise"]` 让请求抛异常。"""
    import httpx

    seen = {}

    def fake_post(url, **kw):
        seen["url"] = url
        seen.update(kw)
        if seen.get("_raise") is not None:
            raise seen["_raise"]
        return _Resp(seen.get("_status", 200))

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_MODEL", "deepseek-flash")
    return seen


def test_llm_probe_timeout_covers_the_sites_measured_gateway_latency(net):
    """探针超时不能短于站点实测的单次调用时长（23–31 秒）。"""
    from jobs.main import _llm_probe

    assert _llm_probe(_cfg(agent_call_s=0)) is True
    assert float(net["timeout"]) >= 30, (
        f"探针只给 {net['timeout']} 秒：网关排队 23–31 秒时会推假 P1"
        "（2026-12-16 08:55:10 那条就是这么来的）")


def test_llm_probe_follows_a_positive_configured_call_timeout(net):
    """站点显式配了单次上限时，探针按同一个口径——不能各量各的。"""
    from jobs.main import _llm_probe

    assert _llm_probe(_cfg(agent_call_s=90)) is True
    assert float(net["timeout"]) == 90


def test_llm_probe_records_the_failure_reason(net):
    """超时/连接错误要把原因交出去，别只留一个 False。"""
    import httpx

    from jobs.main import _llm_probe

    net["_raise"] = httpx.ReadTimeout("read timeout")
    reasons = {}
    assert _llm_probe(_cfg(), reasons=reasons) is False
    assert reasons.get("llm") == "ReadTimeout", reasons


def test_llm_probe_records_http_status(net):
    """4xx/5xx 要记成 `HTTP <status>`：401（密钥）与 429（额度）处置完全不同。"""
    from jobs.main import _llm_probe

    net["_status"] = 401
    reasons = {}
    assert _llm_probe(_cfg(), reasons=reasons) is False
    assert reasons.get("llm") == "HTTP 401", reasons
