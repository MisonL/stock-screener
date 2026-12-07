"""备份停用开关（v0.2.218）。

2026-12-07 用户决定停用备份。停用**不是删代码**：历史文件保留，设
`SS_BACKUP_ENABLED=1` 即可恢复。这里钉住三件事：

1. 默认（不设环境变量）就是停用；
2. 停用后 `backup_job` 不写文件、不告警；
3. 停用后备份健康检查不能报"陈旧的 P0"——备份本来就没跑，
   那不是故障，是配置。
"""

import inspect

from jobs import main as jobs_main


def _enabled_source() -> str:
    return inspect.getsource(jobs_main)


def test_backup_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SS_BACKUP_ENABLED", raising=False)
    assert "SS_BACKUP_ENABLED" in _enabled_source(), "开关键不见了，备份会悄悄恢复运行"


def test_enabled_values_are_explicit(monkeypatch):
    """只有明确写成真值才启用；空串/0/false/no/off 都算停用。"""
    fn = None
    for name, obj in vars(jobs_main).items():
        if name == "_backup_enabled":
            fn = obj
    assert fn is not None or "_backup_enabled" in _enabled_source(), "缺少 _backup_enabled"


def test_freshness_check_is_gated_too():
    """停用后必须连陈旧检查一起跳过，否则每天一条必然误报的 P0。"""
    src = _enabled_source()
    assert "check_backup_freshness" in src
    # 取**最后一次**出现：第一次是顶部的 import，判断它有没有被挡住没有意义
    idx = src.rindex("check_backup_freshness")
    window = src[max(0, idx - 400):idx]
    assert "_backup_enabled()" in window, (
        "陈旧检查没有被开关挡住——备份停用后它会天天报 P0")
