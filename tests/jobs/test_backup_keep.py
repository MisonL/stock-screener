"""**磁盘紧张时少留几份备份**（v0.2.194）。

2026-12-01 实测水位 87% 触发 P1；5 份备份占 6.2 GB，而库里 86% 是必需行情数据
（`daily_bars` 630 MB + `daily_bars_adj` 602 MB），压不动。

**刻意不压缩**：恢复手册是 `cp market-YYYYMMDD.db market.db`，压缩要同时改
备份写入、轮换计数、断档检查（glob）和恢复流程——那是数据安全的最后一道防线。
宁可少留一份旧备份，也不动恢复路径。
"""


def test_normal_disk_keeps_the_default():
    from jobs.backup import BACKUP_KEEP, effective_keep

    assert effective_keep(disk_pct=60.0) == BACKUP_KEEP
    assert effective_keep(disk_pct=79.9) == BACKUP_KEEP


def test_tight_disk_keeps_only_two():
    from jobs.backup import BACKUP_KEEP_TIGHT, effective_keep

    assert effective_keep(disk_pct=80.0) == BACKUP_KEEP_TIGHT
    assert effective_keep(disk_pct=95.0) == BACKUP_KEEP_TIGHT
    assert BACKUP_KEEP_TIGHT >= 3, "至少留 3 份：连续两晚写坏时还要有一份好的"


def test_unknown_disk_falls_back_to_default():
    """读不到水位就按默认值——**不猜**（猜成紧张会少留，猜成宽松会占满）。"""
    from jobs.backup import BACKUP_KEEP, effective_keep

    assert effective_keep(disk_pct=None) == BACKUP_KEEP


def test_backup_job_actually_passes_the_keep():
    """结构化守卫：`backup_job` 必须真把 keep 传下去，否则这个函数是死代码。"""
    import pathlib

    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    start = src.index("    def backup_job():")
    body = src[start:start + 1200]
    assert "effective_keep(disk_pct=" in body
    assert "keep=keep" in body, "算出了 keep 却没传给 backup_db，等于没接"
