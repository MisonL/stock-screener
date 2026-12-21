"""只有一个端点时，故障转移**不是坏了，是没有对象**——启动日志要说明这个状态。

v0.2.218：用户明确只有一条 API 渠道、备用能力保留不启用，所以这条从
WARNING 降为 INFO——已知状态不该每次重启都亮黄灯（告警疲劳）。
信息仍在启动日志里（`basicConfig` 级别是 INFO）。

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


def test_single_endpoint_is_announced_at_info(caplog):
    with caplog.at_level(logging.INFO):
        c = _client()
    assert len(c.endpoints) == 1
    assert any("只有 1 个端点" in r.getMessage() for r in caplog.records), (
        "单端点没有在启动日志里说明，运维无从得知冗余缺失")
    assert caplog.records[0].levelno == logging.INFO, "已知状态不该用 WARNING 报警"


def test_single_endpoint_notice_mentions_the_remedy(caplog):
    with caplog.at_level(logging.INFO):
        _client()
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "fallbacks" in msg, "告警没告诉人该怎么修"


def test_two_endpoints_do_not_warn(caplog):
    """配了 fallbacks 就不该再吵。"""
    with caplog.at_level(logging.INFO):
        c = _client([{"base_url": "http://y/v1", "model": "backup"}])
    assert len(c.endpoints) == 2
    assert not any("只有 1 个端点" in r.getMessage() for r in caplog.records)


def test_broken_fallback_still_warns_about_single(caplog):
    """fallbacks 写坏了（缺 base_url）→ 实际仍只有 1 个端点 → 照样要说明。"""
    with caplog.at_level(logging.INFO):
        c = _client([{"model": "backup"}])
    assert len(c.endpoints) == 1
    assert any("只有 1 个端点" in r.getMessage() for r in caplog.records)


# ---- v0.2.164：生产配置是 tuple，不是 list ---------------------------------

def test_frozen_config_fallbacks_are_actually_used():
    """**生产上 fallbacks 永远是 tuple**：`core/config.py::_freeze()` 把 YAML 的
    list 递归变成 tuple。原判定只收 `list`，于是配了备用端点也不生效——
    整套故障转移在线上是空转，而单测用普通 list 假配置，全绿。

    这里用**真实的 `load_config`**（走 `_freeze`）来构造，不手搓 list。
    """
    import shutil
    import tempfile
    from pathlib import Path

    from core.config import load_config

    # 复制仓库的 config/ 再覆盖 llm.yaml：走**真实**的 load_config + _freeze
    src = Path(__file__).resolve().parents[2] / "config"
    root = Path(tempfile.mkdtemp(prefix="ss-cfg-")) / "config"
    shutil.copytree(src, root)
    import yaml

    doc = yaml.safe_load((root / "llm.yaml").read_text(encoding="utf-8"))
    doc["llm"]["fallbacks"] = [
        {"base_url": "http://backup/v1", "model": "backup-model"}]
    (root / "llm.yaml").write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    cfg = load_config(root)
    # 前置确认：冻结后的类型就是 tuple
    assert isinstance(cfg.llm.fallbacks, tuple), type(cfg.llm.fallbacks)

    c = LlmClient(cfg)
    assert len(c.endpoints) == 2, (
        f"配了 fallbacks 却只解析出 {len(c.endpoints)} 个端点——生产上就是这种形状")
    assert c.endpoints[1].base_url == "http://backup/v1"
