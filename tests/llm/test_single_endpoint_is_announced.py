"""只有一个端点时，故障转移**不是坏了，是没有对象**——必须让运维看得见。

2026-11-27 代价：唯一供应商 403 权限丢失，agent 从 09:15 哑到 10:53，四小时里
所有行情它都没说。当时没人知道「备用渠道根本没配」。
"""

import logging
from types import SimpleNamespace

import pytest

from llm.client import LlmClient


def _client(fallbacks=None):
    """按真实签名构造：`LlmClient(cfg)`，端点从 cfg.llm 读。"""
    cfg = SimpleNamespace(llm=SimpleNamespace(
        base_url="http://x/v1", model="m", api_key_env="LLM_API_KEY",
        fallbacks=fallbacks))
    return LlmClient(cfg)


def test_single_endpoint_logs_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        c = _client()
    assert len(c.endpoints) == 1
    assert any("只有 1 个端点" in r.message or "只有 1 个端点" in r.getMessage()
               for r in caplog.records), "单端点没有告警，运维无从得知冗余缺失"


def test_single_endpoint_warning_mentions_the_remedy(caplog):
    with caplog.at_level(logging.WARNING):
        _client()
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "fallbacks" in msg, "告警没告诉人该怎么修"


def test_two_endpoints_do_not_warn(caplog):
    """配了 fallbacks 就不该再吵。"""
    with caplog.at_level(logging.WARNING):
        c = _client([{"base_url": "http://y/v1", "model": "backup"}])
    assert len(c.endpoints) == 2
    assert not any("只有 1 个端点" in r.getMessage() for r in caplog.records)


def test_broken_fallback_still_warns_about_single(caplog):
    """fallbacks 写坏了（缺 base_url）→ 实际仍只有 1 个端点 → 照样要告警。"""
    with caplog.at_level(logging.WARNING):
        c = _client([{"model": "backup"}])
    assert len(c.endpoints) == 1
    assert any("只有 1 个端点" in r.getMessage() for r in caplog.records)
