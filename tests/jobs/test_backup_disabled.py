"""备份停用开关（v0.2.218；v0.2.227 改为行为断言）。

2026-12-07 用户决定停用备份。停用**不是删代码**：历史文件保留，设
`SS_BACKUP_ENABLED=1` 即可恢复。这里钉住三件事：

1. 默认（不设环境变量）就是停用；
2. 只有明确真值才启用；
3. 停用后备份健康检查不能报"陈旧的 P0"——备份本来就没跑，
   那不是故障，是配置。

⚠️ v0.2.227 评审：原来的三条用例只 `inspect.getsource()` 查源码字符串，
从不调用 `_backup_enabled()`，也不执行 `backup_health_job`——把它改成
`return True`、或删掉 job 里的开关判断，测试仍全绿。现在全部走行为断言。
"""

from datetime import datetime

import pytest

from core.clock import FixedClock
from jobs import main as jobs_main
from jobs.main import make_scheduler
from tests.helpers import SH


def test_backup_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SS_BACKUP_ENABLED", raising=False)
    assert jobs_main._backup_enabled() is False, "默认没停用，备份会悄悄恢复运行"


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "ture", "enabled", "garbage"])
def test_only_explicit_true_enables(monkeypatch, value):
    """空串/0/false/no/off、拼错的真值都算停用（fail-closed）。"""
    monkeypatch.setenv("SS_BACKUP_ENABLED", value)
    assert jobs_main._backup_enabled() is False, f"{value!r} 不该启用备份"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_explicit_true_enables(monkeypatch, value):
    monkeypatch.setenv("SS_BACKUP_ENABLED", value)
    assert jobs_main._backup_enabled() is True, f"{value!r} 应该启用备份"


def _health_job(CFG, conn, tmp_path):
    clock = FixedClock(datetime(2026, 12, 8, 9, 0, tzinfo=SH))
    sched, _ = make_scheduler(CFG, conn, clock, data_dir=str(tmp_path))
    return sched.get_job("backup_health").func


def test_freshness_check_is_gated_too(monkeypatch, CFG, conn, tmp_path):
    """停用后必须连陈旧检查一起跳过，否则每天一条必然误报的 P0。

    行为断言：直接调用调度器里注册的 `backup_health_job`，
    看 `check_backup_freshness` 有没有真的被执行。
    """
    calls = []
    monkeypatch.setattr(jobs_main, "check_backup_freshness",
                        lambda *a, **k: calls.append(1))
    job = _health_job(CFG, conn, tmp_path)

    monkeypatch.delenv("SS_BACKUP_ENABLED", raising=False)
    job()
    assert calls == [], "备份停用后陈旧检查仍跑了——会天天误报 P0"

    monkeypatch.setenv("SS_BACKUP_ENABLED", "1")
    job()
    assert calls == [1], "备份启用后陈旧检查没跑，开关把正常路径也挡住了"


def test_health_job_keeps_its_docstring(CFG, conn, tmp_path):
    """提前 return 不能写在 docstring 之前（v0.2.227 评审 P2）。

    函数体第一句若是 `if ...: return`，后面的字符串字面量就不再是 docstring，
    `__doc__` 变 None——帮助、审计和"这个 job 为什么存在"的说明一起消失。
    """
    job = _health_job(CFG, conn, tmp_path)
    assert job.__doc__ and "备份" in job.__doc__, \
        f"backup_health_job 的 docstring 丢了：{job.__doc__!r}"
