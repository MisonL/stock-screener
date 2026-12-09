"""备份开关只认明确真值（v0.2.226，评审 P2）。

原来是 fail-open：不在假值清单里的任何字符串都算启用。拼错 `ture`、写成
`enabled`、甚至 `garbage` 都会**悄悄把自动备份打开**——对一个"什么时候跑
要可解释"的开关，这是错的方向。宁可少跑，也不要因为笔误在没人预期的时候
拷 1.3 GB。
"""

import pytest

from jobs.main import _backup_enabled


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_explicit_true_enables(monkeypatch, value):
    monkeypatch.setenv("SS_BACKUP_ENABLED", value)
    assert _backup_enabled() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "ture", "enabled", "on! ", "garbage"])
def test_everything_else_disables(monkeypatch, value):
    monkeypatch.setenv("SS_BACKUP_ENABLED", value)
    assert _backup_enabled() is False, f"{value!r} 不该启用备份"


def test_unset_disables(monkeypatch):
    monkeypatch.delenv("SS_BACKUP_ENABLED", raising=False)
    assert _backup_enabled() is False
