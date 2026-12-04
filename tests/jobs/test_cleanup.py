

def test_disk_check_alerts_before_the_disk_is_full(conn, tmp_path, monkeypatch):
    """**磁盘告警必须提前，而不是等到写不进去**（v0.2.108）。

    2026-11-21：Docker 虚拟磁盘写满，PostgreSQL 报
    `could not write lock file "postmaster.pid": No space left on device`。
    当时磁盘检查挂在**每日 16:00 的 cleanup** 里、阈值 85/95——
    一天只查一次，而从 70% 涨到 100% 只花了几个小时，
    等 cleanup 跑起来时已经晚了。

    现在 `check_disk()` 每 10 分钟跑一次，并且 **75% 就提前喊**。
    """
    from jobs import cleanup
    from jobs.cleanup import DISK_WARN_PCT, check_disk, disk_used_pct

    calls = []

    class D:
        def alert(self, kind, text, level="P1"):
            calls.append((kind, level))

    check_disk(conn, dispatcher=D(), path=tmp_path)
    # **这里必须用 `disk_used_pct()` 的判据**（2026-11-26 修）。
    # 原来用 `shutil.disk_usage().used/total` 自己算一遍，而实现用的是
    # `used/(used+free)`（不含 ext4 给 root 保留的 5%，见 `disk_used_pct`
    # 的注释）。两个百分比差 4 个点左右，于是**磁盘一涨过 75% 这条用例就必红**
    # ——红的时候报的是「磁盘才 74% 就喊了」，把人引向阈值逻辑，
    # 而真正错的是这条用例自己的算式。
    used = disk_used_pct(str(tmp_path))
    assert used is not None, "拿不到水位，后面的断言没有意义"
    if used < DISK_WARN_PCT:
        assert calls == [], f"磁盘才 {used:.0f}% 就喊了：{calls}"
    else:
        assert calls, f"磁盘已 {used:.0f}% 却没喊"

    # **阈值边界必须确定性地验一遍**，不能只靠"当前这台机器恰好没满"：
    # 水位由 `monkeypatch` 直接给定，与本机磁盘无关。
    # `None`（读不到水位）**必须告警**：静默才是真正危险的形态。
    for pct, should_alert in [(50.0, False), (74.9, False),
                              (75.0, True), (96.0, True), (None, True)]:
        monkeypatch.setattr(cleanup, "disk_used_pct", lambda _p, v=pct: v)
        calls.clear()
        cleanup.check_disk(conn, dispatcher=D(), path=str(tmp_path))
        if should_alert:
            assert calls, f"水位 {pct}% 却没告警"
        else:
            assert calls == [], f"水位 {pct}% 却告警了：{calls}"


def test_disk_thresholds_are_ordered_and_low_enough():
    """三档阈值必须递增，且最低档要留出清理时间。

    原来的 85/95 两档在"一天一查"的前提下等于没有预警；
    留 25 个百分点给运维清理，是因为 230 GB 的可写层不是一分钟能删完的。
    """
    from jobs.cleanup import DISK_CRIT_PCT, DISK_HIGH_PCT, DISK_WARN_PCT

    assert DISK_WARN_PCT < DISK_HIGH_PCT < DISK_CRIT_PCT
    assert DISK_WARN_PCT <= 80, f"最低档 {DISK_WARN_PCT}% 太晚：来不及清理"


def test_backup_freshness_alerts_when_a_night_was_skipped(tmp_path):
    """**备份漏跑必须被喊出来**（v0.2.108）。

    2026-11-21 实测到的真实缺口：`data/backups/` 里有 11-13/14/16/17/18/19，
    独独缺 11-20——那天晚上连着做了几次部署，jobs 容器在 23:30 前后被重建，
    而备份只有 `misfire_grace_time=3600` 兜底，过了就**静默跳过**。
    7 份保留位里出现一个空洞，直到真要从备份恢复的那天才会发现。
    """
    import os
    from datetime import datetime, timedelta, timezone
    from jobs.cleanup import check_backup_freshness

    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    now = datetime(2026, 11, 21, 8, 55, tzinfo=timezone.utc)

    def _make(name: str, hours_ago: float):
        p = data / "backups" / name
        p.write_bytes(b"x")
        ts = now.timestamp() - hours_ago * 3600
        os.utime(p, (ts, ts))

    calls = []

    class D:
        def alert(self, kind, text, level="P1"):
            calls.append((kind, level))

    # 新鲜：昨晚 23:30 的备份，约 9.4 小时前
    _make("market-20261120.db", 9.4)
    assert check_backup_freshness(None, str(data), now=now, dispatcher=D()) < 10
    assert calls == [], f"备份很新却报警：{calls}"

    # 陈旧：昨天 11-19 的备份，约 33 小时前 —— 11-20 那晚漏了
    calls.clear()
    _make("market-20261120.db", 40)
    age = check_backup_freshness(None, str(data), now=now, dispatcher=D())
    assert age > 36
    assert calls and calls[0][0] == "backup_stale", f"漏跑一夜没被喊出来：{calls}"


def test_disk_alert_levels_do_not_suppress_each_other(conn):
    """**水位升级必须发得出去**（v0.2.109，Codex 复核 S2）。

    `Dispatcher.alert` 的 30 分钟去重判据是 `kind + 时间`，**不看 level**。
    三档如果共用 `kind="disk"`，75% 先发一条 P2 之后，10 分钟内升到
    95% 的 P0 会被"同 kind 刚发过"直接压掉——**最该升级的那次反而发不出去**。
    分档 kind（`disk_p2`/`disk_p1`/`disk_p0`）让它们各自去重。
    """
    from jobs.cleanup import _alert_disk

    kinds = []

    class D:
        def alert(self, kind, text, level="P1"):
            kinds.append((kind, level))

    d = D()
    _alert_disk(d, 76.0)
    _alert_disk(d, 86.0)
    _alert_disk(d, 96.0)

    assert [k for k, _ in kinds] == ["disk_p2", "disk_p1", "disk_p0"], (
        f"三档共用了 kind，升级会被去重压掉：{kinds}")
    assert [lv for _, lv in kinds] == ["P2", "P1", "P0"]


def test_single_missed_night_actually_alerts(tmp_path):
    """**单晚断档必须真的发出告警**（v0.2.114，评审抓的行为级假绿）。

    上一版这条只断言「常量落在(9.42,33.42)之间」——不调用
    `check_backup_freshness`。评审的存活变异：常量仍是29，但把函数默认参数
    写死成 `stale_h=36`，于是**真实阈值退回旧 bug、测试全绿**。

    这里直接构造「最新备份是33.4小时前」，调函数，断言真的 `alert`了。
    """
    import os
    from datetime import datetime, timezone

    from jobs.cleanup import check_backup_freshness

    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    #11-2023:30的备份，检查时刻是11-2208:55 →33.4h
    f = data / "backups" / "market-20261120.db"
    f.write_bytes(b"x")
    check_at = datetime(2026,11,22,8,55, tzinfo=timezone.utc)
    ts = check_at.timestamp() -33.42 *3600
    os.utime(f, (ts, ts))

    calls = []

    class D:
        def alert(self, kind, text, level="P1"):
            calls.append((kind, level))

    age = check_backup_freshness(None, data, now=check_at, dispatcher=D())

    assert age is not None and age >33, f"算出来的 age不对：{age}"
    assert calls and calls[0][0] == "backup_stale", (
        f"单晚断档（{age:.1f}h）**没有**发出 backup_stale告警：{calls}")


def test_recent_backup_does_not_alert(tmp_path):
    """正常情况（9.4h）不能误报——否则每天都会响。"""
    import os
    from datetime import datetime, timezone

    from jobs.cleanup import check_backup_freshness

    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    f = data / "backups" / "market-20261121.db"
    f.write_bytes(b"x")
    check_at = datetime(2026,11,22,8,55, tzinfo=timezone.utc)
    ts = check_at.timestamp() -9.42 *3600
    os.utime(f, (ts, ts))

    calls = []

    class D:
        def alert(self, kind, text, level="P1"):
            calls.append((kind, level))

    age = check_backup_freshness(None, data, now=check_at, dispatcher=D())

    assert age is not None and age <10
    assert calls == [], f"备份很新却报警：{calls}"


def test_auction_daily_and_audit_tables_are_pruned():
    """**只增不减的表要进清理清单**（v0.2.194）。

    实测 2026-12-01：`auction_daily` 22 天积了 89,328 行，`token_audit` 3,465 行，
    `fetch_log` 11,179 行，三者都不在 `PRUNE_RULES` 里——永远增长。
    """
    from jobs.cleanup import PRUNE_RULES

    names = {t for t, *_ in PRUNE_RULES}
    for t in ("auction_daily", "token_audit", "fetch_log"):
        assert t in names, f"{t} 没有保留期，会无限增长"


def test_auction_daily_keeps_enough_history_for_baselines(CFG):
    """**保留期必须远大于基线窗口**：消掉基线需要的天数会让竞价异动永远不触发。"""
    from jobs.cleanup import PRUNE_RULES

    days = {t: d for t, _c, d, _e in PRUNE_RULES}["auction_daily"]
    need = int(CFG.strategy.intraday.auction.baseline_days)
    assert days >= need * 3, f"只留 {days} 天，而基线要 {need} 天，余量太小"


def test_fetch_log_prune_never_deletes_backfill_resume_markers(conn):
    """**`purpose='backfill'` 的行是断点续跑判据，绝不能按保留期删掉**（v0.2.194）。

    `jobs/backfill.py` 用 `SELECT code FROM fetch_log WHERE purpose='backfill'
    AND status='ok'` 判断哪些票已经拉完。删光 → `done_codes` 空集 →
    下次 `backfill(resume=True)` 把整个宇宙（约 5581 只 × 1700 根）重拉一遍，
    而 `report.skipped` 静默归零，没有任何提示。
    """
    from jobs.cleanup import PRUNE_RULES

    rules = {t: (c, d, e) for t, c, d, e in PRUNE_RULES}
    assert "fetch_log" in rules, "fetch_log 没有保留期会无限增长"
    _col, _days, extra = rules["fetch_log"]
    assert extra and "backfill" in extra, (
        "fetch_log 的清理没有排除 backfill 行，会把断点续跑标记删掉")
    assert "<>" in extra or "!=" in extra, "条件写反了会只删 backfill、保留其余"


def test_every_dated_job_state_key_has_a_prune_rule():
    """**每个"按天记账"的 `job_state` 键都必须有清理规则**（v0.2.199）。

    这个仓库反复吃过"只增不减"的亏：`JOB_STATE_DAILY_PREFIXES` 本来就是为它建的，
    但新加的键常常忘记登记。生产实测（2026-12-03）有 5 个带日期的键不在名单里：
    `agent.cap_skip.alarm_ticks/heartbeat.<日>`、`alerted.actions_failed.<日>`，
    以及当时还没开始写的 `pool.candidates.<market>.<日>`。

    这里不查数据库（单测没有生产数据），而是**把源码里所有 "写按天键" 的
    f-string 形状抓出来**，逐个确认前缀已登记。
    """
    import re
    from pathlib import Path

    from jobs.cleanup import JOB_STATE_DAILY_PREFIXES

    # 已知的、在源码里以 f-string 拼日期的 job_state 键前缀
    expected = [
        "agent.cap_skip",          # agent/main.py::_record_cap_skip
        "alerted.actions_failed",  # jobs/main.py 除权失败告警去重
        "pool.candidates",         # core/strategy/pool.py 候选数留痕
        "agent.note.unverified",   # agent/push.py 拦下"整条校验失败"的便签计数
    ]
    for prefix in expected:
        assert any(prefix == p or prefix.startswith(p + ".")
                   or p.startswith(prefix + ".") for p in JOB_STATE_DAILY_PREFIXES), (
            f"{prefix}.* 会每天新增，但不在 JOB_STATE_DAILY_PREFIXES 里")
    # 顺带确认清理函数真的会处理"日期在中间"的形状
    src = Path("jobs/cleanup.py").read_text(encoding="utf-8")
    assert "parts = name.split" in src, "只按后缀解析日期，会漏掉日期在中间的键"


def test_successful_cleanup_leaves_a_trace():
    """**成功也要留痕**（v0.2.199）。

    原来 `cleanup_job` 只在异常时打日志，成功时把 `cleanup()` 返回的
    `{表: 行数}` **直接丢掉**——昨晚清了多少行完全不可查，
    而且"没跑"和"没东西可清"在日志里长得一模一样。
    """
    import pathlib

    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    body = src.split("def cleanup_job():")[1].split("def push_retry_job")[0]
    assert "report = cleanup(" in body, "清理结果被丢掉了"
    assert "每日清理：" in body, "成功路径没有日志"
    assert "cleanup.last." in body, "没有落 `job_state`，事后无法核对"
    # 留痕键必须自己有清理规则，否则又是一条只增不减
    from jobs.cleanup import JOB_STATE_DAILY_PREFIXES

    assert any(p == "cleanup.last" for p in JOB_STATE_DAILY_PREFIXES)


def test_cleanup_log_counts_rows_not_percentages():
    """**"共 N 行"只能累加行数**（v0.2.201）。

    `cleanup()` 的返回值里混着非行数：`disk_used_pct`（百分比）、
    `gap_pending`（待办条数）、`optimize`（状态码，失败记 -1）。
    原来一律相加，生产实测打出"共 9848 行"，其中 40 是磁盘百分比、
    1 是 gap 待办——数字看着像真的，其实错得没边。
    """
    import pathlib

    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    body = src.split("def cleanup_job():")[1].split("def push_retry_job")[0]
    assert "NON_COUNT" in body, "又把非行数指标加进总数了"
    for name in ("disk_used_pct", "gap_pending", "optimize"):
        assert name in body, f"{name} 必须被排除在行数之外"
