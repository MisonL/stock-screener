"""每日 16:00 的清理任务（D19）。

三条容易踩的坑：

1. **`chat_session` 没有 `ts` 列**，按 `ts` 删会 `no such column: ts`，整条清理链第一步就炸。
2. **批2 才建的表（`agent_schedule` / `chat_session` / `chat_message`）在批1 单跑时不存在**，
   每条 DELETE 前先查 `sqlite_master`，缺表跳过并记日志——不能因为「以后才有的表」让
   磁盘水位检查也一起跳过。
3. **`status='pending'` 且过期的 agent 计划要改 `cancelled`**：agent 停摆几天后一次性取出
   一串「回访 3 天前」的回合，烧预算还推无意义消息。
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

# (表名, 时间列, 保留天数, 额外条件)；**顺序即删除顺序**
PRUNE_RULES = (
    ("push_log", "ts", 30, None),
    ("event_log", "ts", 30, None),
    # **`signals` 原来不在清理表里**：只增不减，2 万行时接口返回 3MB、
    # 事件循环停顿 1.4 秒，而 Signals 页每 10 秒轮询一次（v0.2.177）。
    ("signals", "ts", 30, None),
    ("pool", "trade_date", 90, None),
    # **`auction_daily` 原来只增不减**（v0.2.194）：实测 2026-11-11 起 22 天就
    # 积了 89,328 行 / 2.1 MB，按这个速度一年约 35 MB 且永远不清。
    # 唯一的消费方是 `_auction_baselines`，它只要"最近 `baseline_days` 个交易日"
    # （配置个位数）。留 90 天比实际需要宽十倍，不会让任何判断失去输入。
    ("auction_daily", "trade_date", 90, None),
    # 记账明细：预算配速看"今天"、`budget_gap_note` 看最近几百行，
    # 90 天足够复盘一个季度的口径漂移，再久也没有消费方。
    ("token_audit", "ts", 90, None),
    # 抓取日志：排障用，与 event_log/push_log 同口径留 30 天。
    # **`purpose='backfill'` 的行绝不能删**（v0.2.194，评审指出）：它是
    # `jobs/backfill.py` 断点续跑的判据（`SELECT code FROM fetch_log WHERE
    # purpose='backfill' AND status='ok'`）。删光之后 `done_codes` 变成空集，
    # 下次 `backfill(resume=True)` 会把**整个宇宙（约 5581 只 × 1700 根）重拉一遍**，
    # 而 `report.skipped` 静默归零，没有任何提示——一次清理就能烧掉一整天预算。
    # 其余 purpose 是"最近一次快照结果"，30 天足够排障。
    ("fetch_log", "ts", 30, "purpose <> 'backfill'"),
    # chat_message 必须排在 chat_session 前面：它有 `REFERENCES chat_session(id)`，
    # 先删父表会让整条清理链以 FOREIGN KEY constraint failed 中断
    ("chat_message", "ts", 90, None),
    ("chat_session", "created_at", 90, None),          # 不是 ts！
)


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


#: `job_state` 里**按天记账**的键前缀（`<前缀>.<YYYYMMDD>`）。
#:
#: 这些键是"今天这件事做完了"的幂等标记，过几天就没有意义了，但原来**从不删除**：
#: 生产实测 53 个带日期的键（`agent_close` 20 / `eod` 14 / `sector_members` 13 …），
#: 每天 +3、永远增长。表小，但它是"只增不减"的，容器跑一年就是上千行。
JOB_STATE_DAILY_PREFIXES = (
    "agent_close",
    "eod",
    "sector_members",
    "review.missed_alarms",
    "open_done",
    "auction_done",
    # 下面四个是**每天都在新增**的（原来不在表里，等于"只增不减"只修了一半）：
    "agent.paced_skip",          # 每天 1 条
    "push.dropped",              # 每天若干条，日期在**中间**
    "alarm_give_up",             # 每天若干条，日期在**中间**
    "llm_failover.count",        # 每天 1 条
    # **以下几组是 v0.2.198 期间新加的，差点又变成"只增不减"**：
    # 实测生产有 5 个带日期的键不在名单里（谁写的都有，就是没人删）。
    "agent.cap_skip",            # 通道 B 满额计数：`alarm_ticks` / `heartbeat` 各 1 条/天
    "alerted.actions_failed",    # 除权失败告警的按天去重键，1 条/天
    "agent.note.unverified",     # 「整条校验失败」被拦下的便签计数，1 条/天
    "pool.candidates",           # 每天每个市场 1 条（`pool.candidates.<market>.<日期>`）
    "cleanup.last",              # 每次清理 1 条，记录淘汰总行数
)


def _prune_dated_job_state(conn, now, keep_days: int) -> int:
    """删掉 `keep_days` 天前的按天 `job_state` 键，返回删除行数。"""
    cutoff = int((now - timedelta(days=keep_days)).strftime("%Y%m%d"))
    removed = 0
    # **必须在事务里**（v0.2.177，审查发现）：原来这三行裸 DELETE 会隐式开启写事务
    # 并一直挂着，紧接着 `cleanup` 里的 `dispatcher.alert()` 第一句就是
    # `BEGIN IMMEDIATE` → 抛 `cannot start a transaction within a transaction`，
    # 于是整轮 cleanup 报失败，而 `gap_backlog` 那条告警**一次都落不了库**。
    with conn:
        for prefix in JOB_STATE_DAILY_PREFIXES:
            rows = conn.execute(
                "SELECT name FROM job_state WHERE name LIKE ?", (f"{prefix}.%",)).fetchall()
            stale = []
            for (name,) in rows:
                # **日期可能不在最后一段**：`push.dropped.<日>.<原因>`、
                # `alarm_give_up.<原因>.<日>` 都是这种形状，只看后缀永远匹配不上，
                # 于是"清理按天键"这件事只对一半的键成立。这里扫描**任意一段**。
                parts = name.split(".")
                day = next((p for p in parts if len(p) == 8 and p.isdigit()), None)
                if day is not None and int(day) < cutoff:
                    stale.append(name)
                elif day is None and len(parts) > 1 and parts[-1].isdigit() \
                        and len(parts[-1]) != 8:
                    continue                       # 非日期后缀（如 `额度不足`）不碰
            for name in stale:
                conn.execute("DELETE FROM job_state WHERE name = ?", (name,))
            removed += len(stale)
    return removed


def cleanup(conn, clock, dispatcher=None, data_dir: str = "/app/data") -> dict[str, int]:
    """跑一轮清理，返回 `{表/指标: 处理行数}`。"""
    now = clock.now()
    out: dict[str, int] = {}

    with conn:
        for table, column, days, extra in PRUNE_RULES:
            cutoff = now - timedelta(days=days)
            value = cutoff.strftime("%Y%m%d") if column == "trade_date" else cutoff.isoformat()
            if not _has_table(conn, table):
                out[table] = -1                     # -1 = 跳过（表不存在）
                continue
            if table == "chat_session" and _has_table(conn, "chat_message"):
                # 会话过期时，它名下的消息也要一起删：只删父表会撞 FOREIGN KEY
                # （90 天前的会话仍可能挂着新消息——用户翻旧会话继续聊就是这种情况）。
                # **必须再查一次 chat_message**：批1 单跑时它不存在（002 才建），
                # 少了这个判断整条清理链会以 no such table 中断。
                conn.execute(
                    "DELETE FROM chat_message WHERE session_id IN"
                    " (SELECT id FROM chat_session WHERE created_at < ?)", (value,))
            sql = f"DELETE FROM {table} WHERE {column} < ?"
            if extra:
                sql += f" AND {extra}"
            out[table] = conn.execute(sql, (value,)).rowcount

        # **僵尸 pending 回收到 failed**：推送认领后、状态回写前进程被杀，那一行会永远
        # 停在 pending——它既占着当日熔断额度（`_capped` 数 pending/accepted），
        # 又让同 seq_id 再也认领不了。超过 10 分钟仍在 pending 的必然是僵尸。
        if _has_table(conn, "push_log"):
            stale = (now - timedelta(minutes=10)).isoformat()
            out["push_log.zombie"] = conn.execute(
                "UPDATE push_log SET status='failed', error=COALESCE(error,'zombie pending')"
                " WHERE status='pending' AND ts < ?", (stale,)).rowcount

        # 过期的 pending 计划改 cancelled（不是删除：留痕才能回答「为什么没跑」）
        #
        # **按日期（3 个自然日），不是按"过期满 72 小时"**（v0.2.90 修的 L3）：
        # 用 `due_at < now - 3d` 时，一条 4 天前到期、但昨天才被作废的闹钟
        # 会**活到明天**才被删——它与 `agent/main.py::sweep_stale_alarms()` 的
        # "按日期"口径不一致，两条路径对"过期"的定义不同，排查时对不上。
        # 这里统一成"3 个自然日之前的 due_at"。
        if _has_table(conn, "agent_schedule"):
            stale_day = (now - timedelta(days=3)).date().isoformat()
            out["agent_schedule.cancelled"] = conn.execute(
                "UPDATE agent_schedule SET status='cancelled'"
                " WHERE status='pending' AND substr(due_at, 1, 10) < ?",
                (stale_day,)).rowcount
            out["agent_schedule"] = conn.execute(
                "DELETE FROM agent_schedule"
                " WHERE status IN ('fired','cancelled') AND substr(due_at, 1, 10) < ?",
                (stale_day,)).rowcount
        else:
            out["agent_schedule.cancelled"] = -1
            out["agent_schedule"] = -1

    # upstream_calls 只留近 2 小时：写入侧用的是 clock.now().isoformat()，
    # 这里也必须用同一格式与同一时钟（datetime('now','-2 hours') 是 UTC 且格式不同，字符串比较会错）
    if _has_table(conn, "upstream_calls"):
        cutoff = (now - timedelta(hours=2)).isoformat()
        with conn:
            out["upstream_calls"] = conn.execute(
                "DELETE FROM upstream_calls WHERE ts < ?", (cutoff,)).rowcount
    else:
        out["upstream_calls"] = -1

    # **刷新优化器统计**：`daily_bars` 816 万行、`WITHOUT ROWID`，若从没跑过统计，
    # 优化器对选择性一无所知，选池那条 `WHERE date <= ? GROUP BY code` 会走全表
    # SCAN（实测 3570ms）；有统计后走主键跳扫，1009ms（3.5 倍）。
    # 用 `PRAGMA optimize` 而不是全库 `ANALYZE`：前者只在统计过期时才干活，
    # 后者每次都扫一遍全库（1.2GB，成本高得多）。
    # 放在清理尾巴上：此刻没有盘中写压力。
    try:
        conn.execute("PRAGMA optimize")
    except sqlite3.Error as e:                       # noqa: BLE001 —— 统计失败不该中断清理
        out["optimize"] = -1
        log.warning("PRAGMA optimize 失败：%s", e)

    used = disk_used_pct(data_dir)
    out["disk_used_pct"] = None if used is None else int(used)
    if dispatcher is not None:
        # **必须传 `conn`**（Codex 评审）：不传就绕过了去抖，每日 cleanup 会在
        # 稳态水位下**再推一条**，把 10 分钟巡检的去抖白做。
        _alert_disk(dispatcher, used, conn)

    # 按天记账的 `job_state` 键：保留 30 天足够排查，再旧就是纯垃圾
    out["job_state_daily"] = _prune_dated_job_state(conn, now, 30)

    # **缺口积压要说话**（v0.2.172）：`gap_pending` 只有手动跑 `backfill` 才会清，
    # 而没人会主动去看这张表。生产实测 13 条缺口跨 7 个交易日（约 2 条/天），
    # 最老的已经 9 天——这几只票的指标/复权/回测都是带洞的，而系统一个字都不提。
    if _has_table(conn, "gap_pending"):
        # **先清掉「停牌日」造成的假缺口**（v0.2.173）：那几天票根本没成交，
        # 上游不会给 bar，永远补不上。生产实测 13 条里有 10 条是这种——不清的话
        # 下面这条告警会为一批永远补不出来的行天天喊，喊两天就没人看了。
        if _has_table(conn, "suspension_calendar"):
            bad = conn.execute(
                "SELECT p.code FROM gap_pending p WHERE EXISTS ("
                " SELECT 1 FROM suspension_calendar s WHERE s.code = p.code"
                " AND s.start_date <= p.missing_through"
                " AND (s.end_date IS NULL OR s.end_date >= p.missing_through))"
            ).fetchall()
            # **不能按 code 整行删**：`gap_pending` 每只票只有一行，
            # `missing_through` 用 `MIN` 聚合——它往往同时代表多个缺口，
            # 其中一个是停牌造成的假缺口、另一个是真缺口。整行删会把真缺口
            # 的续跑入口一起抹掉，而 `_defer_gap` 因为"行已存在"也不会重建。
            # v0.2.173 第一版就是这么写的，这里收紧成只删**整行都能确认是假缺口**
            # 的那些：除停牌判据外，还要求该日之后已有 bar（说明缺口确实被跨过）。
            if bad:
                truly_fake = []
                for (code,) in bad:
                    row = conn.execute(
                        "SELECT missing_through FROM gap_pending WHERE code = ?",
                        (code,)).fetchone()
                    if row is None:
                        continue
                    day = int(row[0])
                    later = conn.execute(
                        "SELECT 1 FROM daily_bars WHERE code = ? AND date > ? LIMIT 1",
                        (code, day)).fetchone()
                    if later is not None:
                        truly_fake.append((code,))
                if truly_fake:
                    with conn:
                        conn.executemany("DELETE FROM gap_pending WHERE code = ?", truly_fake)
                    out["gap_suspended_cleared"] = len(truly_fake)

        stuck = conn.execute(
            "SELECT count(*), min(first_seen) FROM gap_pending").fetchone()
        out["gap_pending"] = int(stuck[0] or 0)
        if dispatcher is not None and stuck[0]:
            oldest_days = 0
            if stuck[1]:
                try:
                    oldest_days = (now - datetime.fromisoformat(stuck[1])).days
                except (TypeError, ValueError):
                    oldest_days = 0
            if stuck[0] >= 5 or oldest_days >= 7:
                dispatcher.alert(
                    "gap_backlog",
                    f"日线缺口积压 {stuck[0]} 条（最老 {oldest_days} 天）：这些票的"
                    f"指标/复权会带洞，跑一次 backfill 补（见 RUNBOOK §7）", "P2")
    return out


#: 磁盘水位阈值。**分三档**：2026-11-21 那次本机事故里，
#: 原来的 85/95 两档在"一天只查一次"的前提下等于没有预警——
#: Docker 虚拟磁盘从 70% 涨到 100% 只用了几个小时，等到 16:00 的 cleanup
#: 跑起来时 PostgreSQL 已经起不来了。
#:
#: 现在由 `jobs/main.py` 每 10 分钟查一次（与交易日无关，磁盘不看开市），
#: 75% 就提前喊，留出清理时间。
DISK_WARN_PCT = 75.0
DISK_HIGH_PCT = 85.0
DISK_CRIT_PCT = 95.0


#: 同一档位内，水位变化**超过这个百分点**才再告警一次。
#:
#: 为什么需要：`Dispatcher.alert` 的 30 分钟去重只按 `kind + 时间`，
#: **不看内容**。生产实测 2026-11-25：磁盘一整天稳在 80~82%，
#: `disk_p2` 却推了 **17 条**，每条都是同一句"磁盘水位 82%（75% 以上，
#: 建议清理）"。这种推送比不推送更糟——它训练用户忽略告警，
#: 真正该升到 P1/P0 的那条会被当成噪音划掉。
# 已不再使用：同档位内一律不重发（见 `_alert_disk`）。保留一行说明，
# 免得下一个读代码的人以为"水位变化超过它就会二次告警"。
# DISK_RENOTIFY_PCT = 3.0


def _disk_state(conn) -> tuple[str | None, float | None]:
    """读出上次告警的档位与水位数（没有就 `(None, None)`）。"""
    rows = dict(conn.execute(
        "SELECT name, value FROM job_state WHERE name IN"
        " ('disk_alert.kind', 'disk_alert.pct')").fetchall())
    kind = rows.get("disk_alert.kind") or None
    try:
        pct = float(rows["disk_alert.pct"]) if rows.get("disk_alert.pct") else None
    except (TypeError, ValueError):
        pct = None
    return kind, pct


def _save_disk_state(conn, kind: str, pct: float) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                     ("disk_alert.kind", kind))
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                     ("disk_alert.pct", f"{pct:.2f}"))


def _alert_disk(dispatcher, used: float | None, conn=None) -> None:
    """按水位发告警。

    **`used is None`（读不到）必须单独告警，不能当成 0% 静默**：
    读不到的常见原因是 bind mount 丢失 / 路径不存在 / EIO，
    这时磁盘可能已经满了，而 0% 会让 75/85/95 三档全部不触发。

    **kind 必须带档位**（`disk_p2` / `disk_p1` / `disk_p0`）。
    `Dispatcher.alert` 的 30 分钟去重判据是 `kind + 时间`，**不看 level**：
    75% 先发一条 P2 之后，10 分钟内升到 85%/95% 的 P1/P0 会被
    "同 kind 刚发过"直接压掉——最该升级的那次反而发不出去。
    分档 kind 让它们各自去重，升级一定发得出去。
    """
    if used is None:
        dispatcher.alert("disk_unknown", "读不到磁盘占用（statvfs 失败），无法判断水位", "P1")
        return

    if used >= DISK_CRIT_PCT:
        kind, level, text = ("disk_p0",
                             "P0",
                             f"磁盘水位 {used:.0f}%（{DISK_CRIT_PCT:.0f}% 以上，随时可能写不进）")
    elif used >= DISK_HIGH_PCT:
        kind, level, text = ("disk_p1",
                             "P1",
                             f"磁盘水位 {used:.0f}%（{DISK_HIGH_PCT:.0f}% 以上）")
    elif used >= DISK_WARN_PCT:
        kind, level, text = ("disk_p2",
                             "P2",
                             f"磁盘水位 {used:.0f}%（{DISK_WARN_PCT:.0f}% 以上，建议清理）")
    else:
        # 回到安全线以下：**清掉状态**，这样下次再越线能立刻告警，
        # 而不是因为"上次是 70%"被自己的去抖压掉。
        if conn is not None:
            with conn:
                conn.execute("DELETE FROM job_state WHERE name IN"
                             " ('disk_alert.kind', 'disk_alert.pct')")
        return

    # **只在跨档时告警**（v0.2.177，生产审查发现）：原来同档位内水位每涨
    # 3% 就再推一条，8 天推了 113 条（占全部推送 20.6%），最危险的 92%
    # P1 恰好被淹没在同批噪音里——用户必然开始忽略磁盘告警。
    # 告警的意义是"要采取行动"，不是"汇报当前水位"：档位没变就闭嘴。
    # 降到安全线以下时上面已经删了状态，再次越线会立刻告警。
    if conn is not None:
        last_kind, last_pct = _disk_state(conn)
        if last_kind == kind:
            log.debug("磁盘仍处 %s 档（%.1f%%，上次 %.1f%%），不重复告警",
                      kind, used, last_pct)
            return

    # **先发再记状态**（Codex 评审）：`Dispatcher.alert()` 会在维护模式、
    # 30 分钟去重时直接返回、也可能推送失败。原来先写状态再发，
    # 于是"记成已告警、其实一条都没送达"，之后同水位一直被去抖压着——
    # 磁盘真涨上去也不会有第二条。
    # 返回 `False` 表示这次没送到：不记状态，下一轮（10 分钟后）还会再试。
    delivered = dispatcher.alert(kind, text, level)
    if conn is not None and delivered is not False:
        _save_disk_state(conn, kind, used)


def check_disk(conn, dispatcher=None, path: str | None = None) -> float | None:
    """**独立于每日 cleanup 的磁盘巡检**（每 10 分钟一次）。

    监控的是**宿主机根分区**而不是只看 `/app/data`：容器里 `df /` 看到的就是
    宿主机文件系统（Docker 的 `/var/lib/docker` 也在上面），所以 Docker 自身的
    可写层膨胀也会被算进来——2026-11-21 那次就是这么被撑爆的。

    `/app/data` 不存在时（bind mount 丢失）**明确记一条警告**再退到 `/`：
    悄悄换测量对象会让人以为监控一直正常。
    """
    if path is None:
        if Path("/app/data").exists():
            path = "/"
        else:
            # 日志要说**实际**测的是哪个路径：原来写"改测 /"，而下一行是 "."，
            # 排障时会把人引到完全不同的文件系统上。
            path = "."
            log.warning("/app/data 不存在（bind mount 丢了？），改测 %s", Path(path).resolve())
    used = disk_used_pct(path)
    if dispatcher is not None:
        _alert_disk(dispatcher, used, conn)
    return used


def disk_used_pct(path: str) -> float | None:
    """`/app/data` 的占用百分比；**独立于表清理，无论如何都要算**。

    **读不到时返回 `None`，绝不返回 `0.0`**：0 是"磁盘很空"，
    它同时意味着所有阈值（75/85/95）都不触发——**告警彻底静默**，
    而 `push_log` 里只会留下一条"磁盘 0%"的假记录。这和本函数
    刚修掉的"口径偏低导致 P0 永不触发"是同一个后果，只是触发条件
    从"算错"换成了"读不到"（bind mount 没挂上、路径不存在、EIO）。

    **必须用 `used/(used+free)`，不能用 `used/total`**：ext4 默认给 root
    保留 5% 空间（本机实测 5.02 GB / 98 GB）。`total` 把这块保留区算进分母，
    于是同一个磁盘本函数报 80.3%、`df` 报 84.6%——**差 4.3 个百分点**。

    后果不是"数字难看"，而是**告警永远不会按时触发**：
    P1（85%）要等 `df` 到 89.5%，P0（95%）要等 `df` 到 100.2%——
    磁盘写满那一刻 P0 还没到线。2026-11-21 那次撑爆正是这个形态
    （那时是"一天只查一次"，这次是"口径不对"，同一个结果）。

    RUNBOOK §571 的约定也是「与 df 一致（±2%）」，本函数此前违反了它。
    """
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    # `free` 是给非 root 的可用量（f_bavail），保留块不在其中——
    # 用它做分母才和 `df` 的 Use% 同口径。
    usable = usage.used + usage.free
    if not usable:
        return None
    # 夹到 [0,100]：部分网络/配额文件系统 `f_bavail` 可能为负，
    # 不夹会写出 `-3%` 这种日志，让人以为读数坏了。
    return min(100.0, max(0.0, usage.used / usable * 100))


#: 备份允许的最大陈旧时间（小时）。备份在 23:30 跑，次日 08:55 的自检若看到
#: 最新备份超过这个时长，说明**昨晚那次没跑成**。
#: **必须 < 33.4 小时**（次日 08:55 距昨晚 23:30 的实际间隔）：
#: 我原来设 36，评审实测发现**单晚中断恰好是 33.4h，永远摸不到阈值**——
#: 连漏两晚（57.4h）才报警，等于对最常发生的单晚故障完全失明。
#: 29h 留 4.4h 余量：既覆盖 23:30→次日 08:55 的正常间隔，又能抓住单晚断档。
BACKUP_STALE_H = 29


def check_backup_freshness(conn, data_dir, now=None, dispatcher=None,
                           *, stale_h: int = BACKUP_STALE_H) -> float | None:
    """返回最新备份距今的小时数；**超时则告警**。

    为什么需要它：备份只有 `misfire_grace_time=3600` 的兜底，部署窗口正好压在
    23:30 时那一晚的备份会被**静默跳过**——7 份保留位里出现一个空洞，
    谁都不会发现，直到真要从备份恢复的那天。

    只看文件时间，不碰数据库，所以不需要写锁。
    """
    from datetime import datetime, timezone
    from pathlib import Path as _P

    root = _P(data_dir) / "backups"
    if not root.is_dir():
        # **目录不存在不能静默**（v0.2.165，审查发现）：bind mount 丢了、data_dir
        # 配错了、启动补备建目录失败——这三种情况下备份一条都不会有，而原来这里
        # 直接 return None，和"检查通过"长得一模一样，一整天没有任何告警。
        if dispatcher is not None:
            dispatcher.alert("backup_stale",
                             f"备份目录不存在（{root}）：bind mount 丢了或路径配错", "P1")
        return None
    files = sorted(root.glob("market-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        if dispatcher is not None:
            dispatcher.alert("backup_stale", "没有任何数据库备份", "P1")
        return None
    newest = files[0]
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    age_h = (now_ts - newest.stat().st_mtime) / 3600
    if dispatcher is not None and age_h > stale_h:
        dispatcher.alert(
            "backup_stale",
            f"最新备份是 {newest.name}（{age_h:.0f} 小时前），超过 {stale_h} 小时",
            "P1")
    return age_h
