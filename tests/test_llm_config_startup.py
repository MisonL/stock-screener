"""**LLM 没配好要在启动时喊出来，不能等到第一次调模型才炸**（v0.2.170）。

仓库默认 `config/llm.yaml` 的 `base_url` 是 `https://api.example.com/v1`
（RFC 2606 保留域名），`api_key_env` 只是个**变量名**，值在环境里。
站点漏配时：进程启动、健康检查、选池、推送全都正常，只有 agent 第一次调模型
拿到 DNS 失败 / 401，而错误信息是 `UpstreamError` 之类——看不出「你根本没配 LLM」。
"""

import os
from types import SimpleNamespace

from core.config import llm_config_problems


def _cfg(base="https://api.deepseek.com/v1", env="DEEPSEEK_API_KEY"):
    return SimpleNamespace(llm=SimpleNamespace(base_url=base, api_key_env=env))


def test_placeholder_base_url_is_reported():
    problems = llm_config_problems(_cfg(base="https://api.example.com/v1",
                                        env="NOPE_NOT_SET_XYZ"))
    assert any("example.com" in p for p in problems), problems


def test_empty_api_key_env_is_reported(monkeypatch):
    monkeypatch.delenv("SS_TEST_LLM_KEY", raising=False)
    problems = llm_config_problems(_cfg(base="https://api.deepseek.com/v1",
                                        env="SS_TEST_LLM_KEY"))
    assert any("SS_TEST_LLM_KEY" in p for p in problems), problems


def test_healthy_config_reports_nothing(monkeypatch):
    monkeypatch.setenv("SS_TEST_LLM_KEY", "sk-real")
    assert llm_config_problems(_cfg(env="SS_TEST_LLM_KEY")) == []


def test_no_api_key_env_means_inherit_and_is_fine(monkeypatch):
    """`api_key_env` 省略时沿用主渠道密钥，不该被当成问题。"""
    assert llm_config_problems(_cfg(env="")) == []


def _budget_cfg(agent=(0, 0), chat=(0, 0)):
    return SimpleNamespace(llm=SimpleNamespace(
        base_url="https://api.deepseek.com/v1", api_key_env="",
        budget=SimpleNamespace(agent=agent, chat=chat)))


def test_zero_budget_is_unlimited_and_not_a_problem():
    """上限配 0 = 该维度不限（v0.2.256），不是配错。"""
    assert llm_config_problems(_budget_cfg()) == []


def test_negative_budget_is_reported_at_startup():
    """负数不是「不限」，是配错——启动时就该有一句人话，不是构造 Budget 时裸抛。"""
    problems = llm_config_problems(_budget_cfg(agent=(10_500_000, -1)))
    assert any("llm.budget.agent" in p for p in problems), problems


def test_malformed_budget_is_reported_not_raised():
    problems = llm_config_problems(_budget_cfg(chat=(200_000,)))
    assert any("llm.budget.chat" in p for p in problems), problems
