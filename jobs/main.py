"""jobs 容器的主进程：BlockingScheduler 驻留 + 启动恢复（D10）+ 心跳（D9）+ 自检（D26）。

**必须是 BlockingScheduler**：`start()` 阻塞主线程直到进程被杀，这才是容器要的。
换成 `BackgroundScheduler` 后主线程一 `return` 进程就退出，16:00 清理、15:05 eod、
23:30 备份全都永远跑不到，而容器看起来是「正常运行」。

**除权/停牌刷新既有启动补跑、也有周期任务**：`startup_recovery` 按「距上次
≥7 天」补跑一次；`actions_refresh*` 几个 cron 在非交易时段每 20 分钟滚动推进
一小段（上游限频决定了一次拉不完全市场，见 `mcp/westock.py::batch_dividend`）。
能力缺失（客户端没有这两个方法）时回调为 `None`，两处都直接跳过并打 warning。

**PID 1 必须自己装 SIGTERM**：容器里 `python -m jobs.main` 是 1 号进程，没装 handler
时 SIGTERM 不执行默认终止，`docker stop` 会等满 10 秒再 SIGKILL，正在写的事务被硬杀。
"""
from __future__ import annotations

import json
import inspect
import os
import logging
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from jobs.backup import (BACKUP_HOUR, BACKUP_MINUTE, BackupBusy, backup_db, effective_keep,
                        catch_up_missed_backup, prune_orphan_tmp)
from jobs.cleanup import check_backup_freshness, check_disk, cleanup
from jobs.intraday import IntradayTick
from jobs.snapshot import SnapshotLoops, calls_by_scope
from core.clock import SH, SystemClock, TradingCalendar
from core.http import direct_http as _direct_http

HEARTBEAT_S = 30
#: 概念板块在**这么多个不同交易日**都抓取失败后放弃重试（进放弃名单）。
#: 3 是"偶发网络抖动不算、持续性故障才算"的分界。
#: 除权刷新**整批无响应**连续多少轮后强制把游标绕回开头。
#: 这个 job 每 2 分钟一轮，10 轮 = 20 分钟；再久就说明不是偶发抖动了。
ACTIONS_STUCK_WRAP_ROUNDS = 10
CONCEPT_MEMBERS_GIVE_UP_DAYS = 3
#: 每天补多少个**概念板块**的成分股名单。172 个缺口 ÷ 20 ≈ 9 个交易日补齐。
#: 取 20 是为了让额外上游调用（每个板块还要分页）控制在当日预算的 1% 以内。
CONCEPT_MEMBERS_PER_DAY = 20
#: EOD 撞写锁时的重试次数与退避基数（第 n 次等 n × 基数秒）。
#: 备份要拷 1.3G、可能占锁几分钟，所以总退避约 15 分钟；
#: 再长就没意义了——留给 `startup_recovery` 补跑，那是设计好的兜底。
EOD_LOCK_RETRIES = 3
EOD_LOCK_RETRY_DELAY_S = 60
def _null_lock():                                  # pragma: no cover - 无锁测试兜底
    import contextlib

    return contextlib.nullcontext()


JOB_DEFAULTS = dict(misfire_grace_time=300, coalesce=True, max_instances=1)
# 启动后多久补跑一次 westock 续期。给 60 秒是让启动恢复先跑完
# （盘中重启时要先起循环），同时不至于拖太久。
STARTUP_RENEW_DELAY_S = 60
# 缺口自愈每只票取多少根 K 线：要覆盖"中间缺一天"的洞，60 根 ≈ 三个月，
# 足够而且不会像 1700 根那样把单次补拉拖到分钟级。
GAP_HEAL_COUNT = 60

log = logging.getLogger("jobs.main")


def _is_locked(exc: BaseException) -> bool:
    """是否 SQLite 的锁冲突（`database is locked` / `database table is locked`）。"""
    return "locked" in str(exc).lower()


def _backup_enabled() -> bool:
    """备份总开关（2026-12-07 用户决定停用）。

    **不是删代码**：历史备份文件原样留在 `data/backups/`，恢复只需设
    `SS_BACKUP_ENABLED=1` 再重启。默认关闭，而 job 仍注册在调度器里——
    调度表能看出"这台机器本来有备份任务"，不会被误认成从来没配过。

    备份健康检查与启动补备也跟着停：备份不跑，它们每天都会报"备份陈旧"，
    那就是一条必然误报的 P0。
    """
    # **只认明确写成真值的**（v0.2.226，评审 P2）：原来是"不在假值清单里就算启用"，
    # 于是拼错一个字母（`ture`、`enabled`、`on`）就会**悄悄把自动备份打开**。
    # 对一个"什么时候跑要可解释"的开关，fail-open 是错的方向：宁可少跑一次，
    # 也不要因为笔误在没人预期的时候拷 1.3 GB。
    raw = (os.environ.get("SS_BACKUP_ENABLED") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def make_scheduler(cfg, conn, clock, *, loops=None, tick=None, dispatcher=None,
                    reg=None, data_dir="data", mcp=None, westock_runner=None,
                    westock_env_path=None):
    """装配调度器。返回 `(scheduler, state)`；`state` 里放心跳与自检需要的共享字段。

    `mcp` / `westock_runner` / `westock_env_path` 是批2 Task 6 的三个注入口子：
    前者喂 09:00 的自选股导入；后两者喂 08:40 的 token 续期（测试不真的起 node
    子进程、也不真的去写 `/state/westock.env`）。
    """
    sched = BlockingScheduler(timezone="Asia/Shanghai", job_defaults=JOB_DEFAULTS)
    # ISO 串而不是 epoch 秒：与 `last_beat_at` 同一口径，watchdog 不必猜单位；
    # 非交易时段置 None——否则隔夜一直是昨天 15:04 的值，次日 09:15 一开闸就误报「循环未推进」
    state = {"loop_last_tick_at": None, "loops": loops, "tick": tick, "self_check": None}
    # 心跳与自检各自的写互斥（同一个 30s 心跳行），而写库串行化交给 loops.lock（tick 共享）
    _heartbeat_lock = threading.RLock()

    def _write_lock(loops_obj):
        return loops_obj.lock if loops_obj is not None else _null_lock()
    # 交易日历按日缓存：tick 每秒一次，每次重建会读一遍 sh000300 全历史
    cal_cache: dict = {"day": None, "cal": None}
    cal_lock = threading.Lock()

    def is_trading_day(now):
        day = int(now.strftime("%Y%m%d"))
        if cal_cache["day"] == day and cal_cache["cal"] is not None:
            return cal_cache["cal"].is_trading_day(day)
        with cal_lock:                      # 先构造再发布，避免另一线程读到 cal=None
            if cal_cache["day"] != day or cal_cache["cal"] is None:
                cal_cache["cal"] = TradingCalendar(conn)
                cal_cache["day"] = day
            cal = cal_cache["cal"]
        return cal.is_trading_day(day)

    def tick_job():
        now = clock.now()
        # **先记「调度还活着」**（2026-11-29，P1）：`tick_last_epoch` 是心跳
        # 线程判"调度是否在跑"的唯一依据，必须**每次调度都写**，包括非交易
        # 时段。原先它写在下面那个 early-return 之后，于是收盘后
        # （15:05 至次日 09:15，约 18 小时）这个值冻住不动，心跳线程会把
        # 一个**完全正常**的进程判成 stale —— 一旦修好上面那个无条件的
        # 写者，jobs 容器就会每晚误报 unhealthy。
        #
        # 判"调度活着"和判"盘中在算"是两件事：前者看这个 epoch，
        # 后者看 `tick_last_at`（下面仍然只在盘中写）。
        state["tick_last_epoch"] = time.time()
        if not _in_session(now) or not is_trading_day(now):
            state["loop_last_tick_at"] = None
            state["tick_last_at"] = None
            return
        tick.tick()
        state["tick_last_at"] = now.isoformat()
        # **loop 标记必须反映快照循环，不是 tick 自己**：tick 每秒都在空转，
        # 用它当标记会让「快照循环已经卡死」在心跳里显示成「一切正常」。
        epoch = getattr(loops, "last_tick_at", 0.0) if loops is not None else 0.0
        state["loop_last_tick_at"] = (
            datetime.fromtimestamp(epoch, tz=now.tzinfo).isoformat() if epoch else None)

    def heartbeat_job():
        # 心跳与自检写同一行 service_heartbeat：整体 REPLACE 会把对方写的 detail 盖掉，
        # 所以两处都在共享锁里做「读-改-写」
        with _write_lock(loops), _heartbeat_lock:
            detail = {"loop_last_tick_at": state["loop_last_tick_at"],
                        "tick_last_at": state.get("tick_last_at"),
                        "calls_by_scope": calls_by_scope(conn, clock.now())}
            # **降级要能被看见**（v0.2.188）：主源退到备源时接口照样 200，
            # 只看状态码永远发现不了精度下降。快照缓存里只有"最后一帧用的谁"，
            # 而"主源今天退了多少次"要靠这些计数。
            if reg is not None and hasattr(reg, "source_stats"):
                try:
                    detail["sources"] = reg.source_stats()
                except Exception:                      # noqa: BLE001 —— 统计失败不能拖垮心跳
                    # **但不能完全不出声**：静默吞掉会让 `/api/status` 的 `sources`
                    # 永远是 null，而"降级统计坏了"和"没有降级"看起来一模一样。
                    log.warning("降级统计写入心跳失败", exc_info=True)
            if state.get("self_check") is not None:
                detail["self_check"] = state["self_check"]
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO service_heartbeat(service, last_beat_at, detail)"
                        " VALUES ('jobs',?,?)",
                        (clock.now().isoformat(), _json(detail)),
                    )
            except sqlite3.OperationalError as exc:
                # **锁冲突时安静跳过**：EOD 的事务会持锁数分钟，而 busy_timeout 只有 5 秒。
                # 抛给 apscheduler 等于每分钟刷一条 ERROR（曾经就是这样，日志被刷爆）。
                # 跳过是安全的：30 秒后还有下一次，判活阈值是 120 秒。
                if not _is_locked(exc):
                    raise
                log.warning("心跳写库撞锁，跳过本次（30 秒后重试）")

    def health_touch_job():
        """健康标记：**不碰数据库、不碰写锁**，独立成任务。

        原先 `Path("/tmp/jobs_healthy").touch()` 写在 `heartbeat_job` 里，于是
        EOD 持写锁约 4 分钟时它跟着被阻塞。compose 的健康检查是
        `find /tmp/jobs_healthy -mmin -2`、每 60 秒一次、连 3 次失败判 unhealthy——
        正好会被那 4 分钟打穿。

        ⚠️ 2026-11-29 第二次修：这里**也必须用 `heartbeat_is_fresh`**。
        原先无条件 touch，于是 `_touch_loop` 的修复被完全绕过 —— 只要
        APScheduler 还在跑（哪怕 tick 已经卡死、数据库写不进去），
        这个任务照样每 30 秒刷新文件，容器永远 healthy。
        换个地方加判据、留着另一个无条件写者，等于没修。
        """
        if heartbeat_is_fresh(state):
            Path("/tmp/jobs_healthy").touch()

    def eod_job():
        from jobs.after_close import run as after_close
        from jobs.eod import name_quality_gap, run_eod

        # **整条写路径都必须在同一把写锁里**：`after_close` 也写 `pool` 表。
        # 它原先跑在锁外（只锁了 run_eod），结果心跳写库撞上它、
        # busy_timeout（5 秒）耗尽后抛 `database is locked`。EOD 事务本身持锁约 3 分钟、
        # after_close 选三个市场约 46 秒，而判活阈值只有 STALE_S=120 秒——
        # 连续几个心跳周期失败就会让 watchdog 误判 jobs 已死（P0 误报）。
        # **`loops.lock` 就是 `tick.lock`，生产里是不可重入的 `threading.Lock()`**
        # （`jobs/intraday.py:53`；只有 SnapshotLoops 不传锁时才自建 RLock）。
        # after_close 内部不会再取它，才敢这么包——**任何人往里加一次嵌套取锁
        # 都会同线程自锁**，别被"看起来是 RLock"误导（v0.2.208 改正注释）。
        # **EOD 必须用独立连接**（v0.2.192，生产事故）：调度器原来直接把
        # 共享连接（busy_timeout=5s）传给 `run_eod`，而快照线程在同一条连接上
        # 有未提交事务——EOD 一开大事务就 `database is locked`，整轮回滚，
        # 当天没有 bar、没有 pool，告警发了但没人立刻处理。
        # `startup_recovery` 早就用 `_own_connection`（60s 超时）补跑 EOD，
        # 调度器这条路径却漏了。两条路径口径必须一致。
        # 独立连接与共享连接的事务天然隔离；WAL 下照样并发，
        # 写冲突由 60 秒的 busy_timeout 排队等，而不是让 EOD 输掉竞争。
        report, failed = _run_eod_with_retry(run_eod, cfg, reg, conn, clock, log)
        # **`alert` 也写共享连接**（push_log），必须在同一把锁里**——
        # 原来它写在锁外，而 EOD 失败往往正是锁竞争，告警本身又去撞锁，
        # 于是"最该发出去的那条 P0"反而最容易失败。
        with _write_lock(loops):
            if failed is not None:
                if dispatcher is not None:
                    dispatcher.alert("eod_job",
                                     f"EOD 失败：{type(failed).__name__}: {failed}", "P0")
                return "failed"               # 不写 marker，留给 startup_recovery
            if not report.skipped:
                after_close(cfg, conn, clock, eod_report=report, dispatcher=dispatcher)
                # **marker 只能在真跑完时写**：`skipped` 表示「这次没算」（上游快照
                # 还是上一交易日的、时间门未到、宇宙未回填）。原来的写法在
                # `if not report.skipped` **之外**无条件写 'done'，于是
                # `startup_recovery` 的补跑判据（"`eod.<date>` marker 不存在"）
                # 永远不成立 → **那个交易日永久失去补偿**，当天无 bar、无选股池，
                # 次日 `prev_day` 直接跨过去。`startup_recovery` 自己
                # 对 skipped 就是不写 marker 的，两处口径必须一致。
                with conn:
                    conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, 'done')",
                                    (f"eod.{clock.today()}",))
                # **名称质量**（v0.2.238）：坏掉时没有任何可见失败——生产实测
                # 15 只票的名字被写成代码、6 只带除权前缀，坏了几周才被人工发现。
                # EOD 刚用行情短名刷过一遍，这里还超阈值说明刷新链路断了。
                gap = name_quality_gap(conn)
                if gap is not None and dispatcher is not None:
                    dispatcher.alert("name_bad", gap, "P2")
                return "done"
            # 不写 marker，但要留痕——否则排障只能看到"今天没跑"
            log.warning("EOD 跳过（不写 marker，留待 startup_recovery 补跑）：%s", report)
            return "skipped"

    def auction_job():
        """09:25:30 与 09:27:30 各跑一次：用 pool/market 快照缓存里的报价与 `auction_daily` 基线出简报。

        两轮是同一个函数：`capture_auction` 只认撮合后（09:25:00–09:30:00）的快照，
        第一轮的缓存可能还是撮合前的（market 循环约 60 秒一轮，撞不上就得等下一轮），
        那时它不落库也不发简报；第二轮拿到撮合后的快照才采。采成功后留下
        `auction.<day>` 标记，第二轮直接跳过，不会重复发简报。
        """
        if tick is None or not is_trading_day(clock.now()):
            return
        quotes = _cached_quotes(conn, "market") or _cached_quotes(conn, "pool")
        if not quotes:
            return
        # **竞价要用 auction_scope_of，不能用 focus_of**：后者只认候选池，
        # 单独自选、没进池的票会被判 outside，高开 +5% 也不产生事件（v0.2.70 回归）。
        scope = tick.auction_scope_of() if hasattr(tick, "auction_scope_of") else tick.focus_of()
        tick.capture_auction(quotes, _auction_baselines(conn, clock.today(), cfg), scope)

    def close_digest_job():
        """15:10：当日推送/信号统计。与其它写库线程共用 `tick.lock`。"""
        if dispatcher is None or not is_trading_day(clock.now()):
            return
        # 统一走 `_write_lock`：`close_digest` 经 `_push_log` 写 `push_log`。
        # 原来分成 `with tick.lock:` / 裸调用两支，裸调用那支在无 tick 时会绕过锁；
        # `_write_lock(None)` 返回 nullcontext，所以一条写法覆盖两种情况。
        with _write_lock(loops):
            dispatcher.close_digest()

    def members_job():
        """08:50：刷行业成分股（非交易日不跑）。"""
        if reg is None or not is_trading_day(clock.now()):
            return
        from jobs.eod import (concept_sectors_missing_members, fetch_sector_members,
                              industry_projection_gap, write_sector_members)

        try:
            # **先抓完、再加锁写**：抓几十个板块要好几分钟，若连网络请求一起放在
            # `loops.lock` 里，每秒的 tick 和 30 秒的心跳会全程堵着——
            # 曾经因为等锁超过 30 秒，心跳被 APScheduler 直接跳过。
            sectors = fetch_sector_members(reg.sina)
            # **概念板块轮转补齐**（v0.2.194）：`fetch_sector_list()` 只给 49 个
            # 行业板块，而快照有 221 个（172 个是概念）。概念在列表页显示"97 只"，
            # 点进去却是空白——成员名单从没被抓过。一次抓完约 400~500 次调用，
            # 而当日预算已用掉大半；按天补 CONCEPT_MEMBERS_PER_DAY 个，
            # 几天补齐后这里返回空列表，不再花预算。
            # **这两次读共享连接必须在写锁里**（v0.2.194，codex 评审指出）：
            # 仓库硬约定是"共享连接的所有访问都串行"。抓取（网络）在锁外没问题，
            # 但读快照/读已有板块会碰共享连接——放在锁外就可能与每秒的 tick 交错。
            # 只读两条小查询，持锁时间是毫秒级，不影响心跳。
            with _write_lock(loops):
                snapshot_codes = _sector_snapshot_codes(conn)
                extra = concept_sectors_missing_members(
                    conn, snapshot_codes, CONCEPT_MEMBERS_PER_DAY)
            failed: list[str] = []
            for code in extra:
                try:
                    members = list(reg.sina.fetch_sector_members(code))
                except Exception:                  # noqa: BLE001 —— 单个板块失败不影响其它
                    log.warning("概念板块成分股抓取失败：%s", code, exc_info=True)
                    failed.append(code)
                    continue
                if not members:
                    # 上游返回空成员：**不是失败，但也别每天再问一遍**。
                    # 这类板块（已下线/空壳）会永远不在 `sector_member` 里，
                    # 没有退避的话每个交易日都要白花一次分页请求。
                    failed.append(code)
                    continue
                sectors.append((code, code, members))
            with _write_lock(loops):
                write_sector_members(conn, sectors)
                # **失败要留痕并退避**（v0.2.194，评审指出）：原来只 log.warning，
                # 永久 403 的板块会每天重试、每天白花钱，而且没有任何人会知道。
                # 记 `concept_members.failed.<day>` 与累计失败次数，
                # 抓取稳定出错（连续 3 天有失败）时发 P1。
                if failed:
                    _note_concept_failed(conn, clock.today(), failed)
                with conn:
                    conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, 'done')",
                                    (f"sector_members.{clock.today()}",))
                # **判据在锁内读**：与 tick 共用同一个 conn
                gap_msg = industry_projection_gap(conn)
            if gap_msg is not None and dispatcher is not None:
                # `alert` 经 `_push_log` 写 `push_log`，必须在写锁内
                with _write_lock(loops):
                    dispatcher.alert("industry_empty", gap_msg, "P2")
        except Exception:                          # noqa: BLE001 —— 一次刷新失败不能拖死调度器
            if dispatcher is not None:
                # `alert` 经 `_push_log` 写 `push_log`，必须在写锁内
                with _write_lock(loops):
                    dispatcher.alert("members", "成分股刷新失败", "P1")
            return

    def _note_concept_failed(conn, day: int, failed: list[str]) -> None:
        """记下概念板块抓取失败；累计到 3 个不同日期就进放弃名单并告警一次。

        **调用方必须已持写锁**（本函数只做读写，不再自己取锁）。

        v0.2.195 重写（codex 评审）：上一版用一个 `promoted` 标志防止重复 promote，
        但那个标志会被紧随其后的 `INSERT OR REPLACE` 覆盖掉——于是"是否已经
        promote 过"时有时无，失败持续时大约隔天就重复 promote + 重复发 P1。
        现在**不需要任何标志**：往放弃名单里加板块是集合求并，天然幂等，
        同一天跑一百遍结果一样；告警则按"首次达到阈值的那一天"判定。
        """
        import json as _json

        key = "concept_members.failed"
        row = conn.execute("SELECT value FROM job_state WHERE name = ?", (key,)).fetchone()
        prev: dict = {}
        if row and row[0]:
            try:
                prev = _json.loads(row[0]) or {}
            except (ValueError, TypeError):
                prev = {}
        # 记录"哪些日期出现过失败"，而不是一个会漂移的计数器：
        # 中间隔了几天没跑也不会被算成"连续"。
        days = [int(d) for d in (prev.get("days") or []) if str(d).isdigit()]
        if day not in days:
            days.append(day)
        days = sorted(days)[-10:]                      # 只留最近 10 个，键不会无限长

        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                (key, _json.dumps({"days": days,
                                   "codes": sorted(failed)[:50],
                                   "count": len(failed)}, ensure_ascii=False)))
            conn.execute(
                "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                (f"concept_members.failed.{day}", str(len(failed))))

        if len(days) < CONCEPT_MEMBERS_GIVE_UP_DAYS:
            return

        # 达到阈值：把失败的板块并进放弃名单（**幂等**，不需要标志位）。
        promoted: list[str] = []
        try:
            from jobs.eod import _concept_skip_set

            before = _concept_skip_set(conn)
            promoted = sorted(set(failed) - before)
            if promoted:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                        ("concept_members.skip",
                         _json.dumps(sorted(before | set(failed)), ensure_ascii=False)))
        except Exception:                          # noqa: BLE001 —— 写不进放弃名单不该拖垮刷新
            log.warning("写概念板块放弃名单失败", exc_info=True)
            promoted = []                          # 没写成功就不报警，下一轮还会走到这里

        # **只在真正新增了放弃项的那天告警**：`promoted` 为空说明早就放弃了，
        # 不必每天再吵一遍。
        if promoted and dispatcher is not None:
            dispatcher.alert(
                "members",
                f"概念板块成分股已在 {len(days)} 个交易日抓取失败，"
                f"放弃重试 {len(promoted)} 个（如 {', '.join(promoted[:3])}）；"
                "这些板块点开会是空白，请查上游或下线该板块", "P1")

    def archive_job():
        from jobs.archive import run as archive_run

        try:
            # **必须与 tick 共用 loops.lock**：归档是「插归档 → 置空引用 → 删原表」
            # 三步，而本进程里每 30 秒的心跳 / 每秒的 tick 共用一个 conn；
            # 线程交错时对方的 `with conn` 会把归档的中间状态提交掉，
            # 三步就失去原子性（可能出现「归档表有、原表也还在」或「删了没归档」）。
            with _write_lock(loops):
                out = archive_run(conn, clock)
                # **leftover 非零必须留痕**：那意味着有行的 id 与归档表里已有行冲突，
            # 既没搬走也没删除。静默留着会一天天堆，最后没人知道为什么原表越来越大。
            if out.get("leftover"):
                logging.getLogger("jobs").warning(
                    "agent_turn 归档遗留 %s 行（id 冲突，已保留未删）", out["leftover"])
        except Exception as exc:                              # noqa: BLE001
            if dispatcher is not None:
                with _write_lock(loops):
                    dispatcher.alert("archive", f"agent_turn 归档失败：{exc}", "P1")
            return
        # 归档量不写日志也行：表里的行数本身就是证据，多一行日志反而要防重复
        _ = out

    def cleanup_job():
        # **必须与其它写库任务共用 loops.lock**：cleanup 写 6 张表
        # （push_log / event_log / pool / chat_message / chat_session / agent_schedule /
        # upstream_calls），还跑 `PRAGMA optimize`（读全库统计）。
        # 本进程的 tick（每秒）、心跳（30 秒）、after_close 选池共用**同一个** conn，
        # 线程交错时对方的 `with conn` 会把 cleanup 的中间状态提前提交，
        # 多条 DELETE 就失去原子性。本文件里其它写库任务（eod / members / archive /
        # self_check）都已经在锁里了，只有这里漏了。
        # **必须包 try 并告警**（v0.2.164，多代理审查发现）：本文件里 eod / members /
        # archive / backup / self_check 全都有 P0/P1 告警，**只有 cleanup 是裸奔的**。
        # 它一炸，push_log / event_log / pool / agent_schedule / upstream_calls 全部
        # 停止回收，10 分钟僵尸 pending 回收与过期闹钟作废也一起停摆；而健康检查只看
        # `/tmp/jobs_healthy`（不依赖 DB 与写锁），Docker 照样显示 healthy。
        try:
            with _write_lock(loops):
                report = cleanup(conn, clock, dispatcher=dispatcher)
            # **成功也要留痕**（v0.2.199）：原来成功时一行日志都不打，
            # 于是"昨晚到底清了多少行"完全不可查——`cleanup` 明明返回了
            # `{表: 行数}`，却被直接丢掉。这个仓库反复修的就是
            # "机制存在但看不见"，别让它再发生一次。
            # 全部为 0 时也打（说明它跑了，只是没什么可清），
            # 否则"没跑"和"没东西可清"在日志里长得一模一样。
            # **`report` 里不全是"行数"**（v0.2.201）：`disk_used_pct` 是百分比、
            # `gap_pending` 是待办条数、`optimize` 是状态码（失败记 -1）。
            # 原来一律相加，于是"共 9848 行"里混进了 `disk_used_pct=40`——
            # 一个百分比被当成 40 行，数字看着像真的，其实错得没边。
            NON_COUNT = {"disk_used_pct", "gap_pending", "optimize"}
            total = sum(v for k, v in report.items()
                        if isinstance(v, int) and v > 0 and k not in NON_COUNT)
            detail = "，".join(f"{k}={v}" for k, v in report.items() if v) or "无淘汰"
            logging.getLogger("jobs").info("每日清理：共 %s 行；%s", total, detail)
            with _write_lock(loops), conn:
                conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                    (f"cleanup.last.{clock.today()}", f"{total}"))
        except Exception as exc:                       # noqa: BLE001 —— 调度任务不能死
            logging.getLogger("jobs").exception("每日清理失败")
            # **告警本身也要在锁里**：`dispatcher.alert()` 会往 push_log 写行
            # （BEGIN IMMEDIATE），和 tick/心跳共用同一个 conn。
            # `test_every_db_writing_job_holds_the_shared_write_lock` 专门守这条。
            if dispatcher is not None:
                try:
                    with _write_lock(loops):
                        dispatcher.alert("cleanup_job", f"每日清理失败：{exc}", "P1")
                except Exception:                      # noqa: BLE001 —— 告警失败不能再抛
                    logging.getLogger("jobs").exception("清理失败的告警也没发出去")

    def push_retry_job():
        """**补发送失败的通知**（v0.2.174）。

        生产实测 `push_log` 里 28 条 `failed` 永远不会被重试，其中 17 条是磁盘
        P1/P2、6 条是 `push_channel_down`——最需要送达的告警恰好一条没到手机上。
        `suppressed`（日上限/去抖主动压制）不在此列：那些重发就是刷屏。

        补发不重跑 LLM，正文就在 `push_log.body` 里，按 `kind` 还原标题即可。
        与磁盘巡检同频（10 分钟）：ntfy 短暂抽风通常几分钟内就恢复。
        """
        if dispatcher is None:
            return 0
        from notify.retry import retry_failed

        try:
            # **写库必须持共享写锁**（v0.2.177，审查发现）：补发在同一个 `conn` 上
            # `with conn:` 逐行提交，若与 tick 的半条事务交错，会把别人的事务提前
            # 提交——正是 `core/db.py` 里记过的"event 有、signal 没有"。
            # 锁只包写库阶段（发布在锁外），见 `retry_failed` 的说明。
            out = retry_failed(conn, dispatcher.ntfy, cfg, clock, secret=dispatcher.secret,
                               write_lock=_write_lock(loops))
        except Exception:                              # noqa: BLE001 —— 调度任务不能死
            log.warning("告警补发失败", exc_info=True)
            return 0
        return out.get("recovered", 0)

    def disk_job():
        """每 10 分钟查一次宿主机磁盘水位。

        **不看交易日、不看盘中窗口**：2026-11-21 本机那次是夜里到早上涨满的，
        而原来的磁盘检查挂在每日 16:00 的 cleanup 里——一天只查一次，
        Docker 虚拟磁盘从 70% 涨到 100% 只花了几个小时，等 cleanup 跑起来时
        PostgreSQL 已经写不进 `postmaster.pid` 了。

        **必须与其它写库任务共用 `loops.lock`**：巡检本身只读 `shutil.disk_usage`，
        但越阈值时会走 `dispatcher.alert()` → `_push_log()` 的
        `BEGIN IMMEDIATE`，写的是同一个 conn 的 `push_log`。
        磁盘越线时正赶上 tick/心跳/快照线程交错，事务状态就乱了
        （与 `cleanup_job` 上面那段注释是同一个理由）。
        """
        try:
            with _write_lock(loops):
                check_disk(conn, dispatcher=dispatcher)
        except Exception:                          # noqa: BLE001 —— 巡检失败不能拖死调度器
            log.warning("磁盘巡检失败", exc_info=True)

    def backup_job():
        if not _backup_enabled():
            logging.getLogger("jobs").info(
                "备份已停用（SS_BACKUP_ENABLED 未开启），本次跳过；历史备份保留")
            return
        try:
            # **磁盘紧张就少留几份**（v0.2.194）：12-01 水位到 87% 触发 P1，
            # 而库里 86% 是必需行情数据、压不动。只让"本来也会被删的旧备份"
            # 早几天删，不改任何恢复语义；水位回落后自动恢复 5 份。
            from jobs.backup import effective_keep
            from jobs.cleanup import disk_used_pct

            try:
                pct = disk_used_pct(data_dir)
            except Exception:                      # noqa: BLE001 —— 读不到就按默认值
                pct = None
            keep = effective_keep(disk_pct=pct)
            if keep != 5:
                log.warning("磁盘 %.0f%% 偏紧，本次备份只保留 %d 份（默认 5 份）",
                            pct or 0, keep)
            path = backup_db(conn, Path(data_dir), keep=keep, clock=clock)
        except BackupBusy:
            # **并发跳过不是失败**：两实例叠在一起时，第二份安静退出即可。
            #这里绝不能落到下面的 P0 ——部署重叠会平白制造一条「备份失败」。
            log.warning("另一份备份正在进行，本次跳过")
            return
        except Exception: # noqa: BLE001 ——备份失败不能让调度器死掉
            path = None
        if path is None and dispatcher is not None:
            # **只包告警，不包 `backup_db`**：备份要拷 1GB+，占着写锁会把 tick 饿死；
            # 而 `backup_db` 用的是 `conn.backup(dest)`（读源库、写目标文件），
            # 不写源库，本来就不需要写锁。
            with _write_lock(loops):
                dispatcher.alert("backup", "备份失败或完整性校验未通过", "P0")
            return
        # 同盘检查已移除（v0.2.218，用户决定）：这台机器只有一块盘，独立卷做不到，
        # 与其每天报一次改不了的事，不如不报。备份任务本身照常运行。
        # 若将来加了独立卷，需要重新评估的是 `jobs/backup.py` 的落盘位置，不是告警。

    def gap_heal_job():
        """**自动补 `gap_pending` 里的缺口**（v0.2.183）。

        为什么必须有这个 job：`backfill` 原先**只存在于命令行**，全仓没有任何
        调度点；而 EOD 的缺口判据是 `last_date < prev_day`——**只看最后一根**。
        于是"中间缺一天、后面又有 bar"的洞（生产实测 sz002122 缺 20261120、
        sz002872 缺 20261123、sh603595 缺 20261125）两边都看不见：
        EOD 判不出来，backfill 又没人跑。缺口就这么躺了 10 天。

        这里只补 `gap_pending` 里点名的票（不扫全宇宙），所以代价可控：
        正常 0 条时是一次 `SELECT`，有缺口时最多几条 × 300ms。
        补完由 `backfill` 自己的逻辑清标记 / 自增 `attempts`。
        """
        from jobs.backfill import backfill

        try:
            pending = [row[0] for row in conn.execute("SELECT code FROM gap_pending")]
        except Exception:                          # noqa: BLE001 —— 查不了就跳过
            log.warning("读取缺口列表失败", exc_info=True)
            return
        if not pending:
            return
        log.info("自动补缺口 %d 只：%s", len(pending), ", ".join(pending[:10]))
        # `http` 在 `make_scheduler` 里没有局部变量——唯一出口挂在主源上，
        # 从 `reg.primary.http` 取，保证与其它作业走**同一个限速器与记账钩子**
        # （自己 new 一个 Http 就等于绕过限额，还会让 `upstream_calls` 少记）。
        http = getattr(getattr(reg, "primary", None), "http", None)
        if http is None:
            log.warning("缺口自愈缺少 http 出口，跳过")
            return
        try:
            report = backfill(cfg, http, conn, codes=pending, count=GAP_HEAL_COUNT,
                              sleep_s=0.3, resume=False)
        except Exception:                          # noqa: BLE001 —— 不能拖死调度器
            log.warning("缺口自愈失败", exc_info=True)
            if dispatcher is not None:
                with _write_lock(loops):
                    dispatcher.alert("gap_heal", "缺口自愈任务异常（上游可能不可用）", "P2")
            return
        log.info("缺口自愈完成：补成 %d、未补上 %d、失败 %d",
                 report.done, report.gap_unfilled, report.failed)
        if report.failed and dispatcher is not None:
            with _write_lock(loops):
                dispatcher.alert(
                    "gap_heal",
                    f"缺口自愈有 {report.failed} 只取数失败（共 {len(pending)} 只）", "P2")

    def eod_watchdog_job():
        """**收盘后确认当天 EOD 真的落了盘**（v0.2.193）。

        为什么需要它：EOD 的补跑判据是「`eod.<date>` marker 不存在」，
        而那个判据**只在 `startup_recovery`（容器启动）时被检查**。
        2026-12-01 的现场就是这样：15:05 的 EOD 撞锁失败、按设计不写 marker，
        但容器此后没有重启，于是**整天没有任何人来看这个缺口**——
        没有 bar、没有选股池，`/tmp/jobs_healthy` 照常刷新，Docker 显示 healthy，
        `self_check`（08:55，看的是**上一个**交易日）也不会报。
        唯一能发现它的是用户翻页面时觉得"今天怎么没数据"。

        **补跑直接复用 `eod_job`**，不另写一份：它已经包含
        `run_eod` → `after_close`（出池）→ 写 marker → 撞锁重试。
        只补 `run_eod` 会留下"有 bar 但没有选股池"的半残状态——
        2026-12-01 的人工恢复就得手工补两次。
        """
        if not is_trading_day(clock.now()):
            return
        day = clock.today()

        def _done():
            return conn.execute(
                "SELECT 1 FROM job_state WHERE name = ?", (f"eod.{day}",)).fetchone() is not None

        if _done():
            return                                  # 正常路径：一声不响
        log.warning("EOD 终检：%s 没有完成标记，就地补跑（含出池）", day)
        status = eod_job()                          # 自带锁、重试、marker 与 P0 告警
        if status == "done":
            log.warning("EOD 终检：%s 补跑成功", day)
            return
        if status == "skipped":
            # 上游快照还停在上一交易日（半天休市/数据源延迟）。不是我们的错，
            # 但用户看到的就是"今天没数据"，必须给个理由。
            if dispatcher is not None:
                with _write_lock(loops):
                    dispatcher.alert(
                        "eod_job", f"收盘终检：{day} 的 EOD 被跳过（上游无当日快照）", "P1")
            return
        # `failed`：`eod_job` 自己已经发过 P0（含重试耗尽的原因），这里不再重复。

    def backup_health_job():
        """**每天**查备份是否断档 +清半截备份（不看交易日、不看周末）。

        为什么独立成 job而不是塞进 `self_check_job`：`self_check()`会拉行情
        快照、发 ntfy、跑一次 LLM；周末这些都没意义。备份在23:30跑、库7×24
        在写，检查它没有理由跟着交易日走——但也不该顺带把别的探测带进周末。

        ⚠️ docstring 必须在**第一句**（v0.2.227 评审 P2）：原来开关的提前
        return 写在它前面，这个字符串就不再是 docstring，`__doc__` 变 None。
        """
        if not _backup_enabled():
            logging.getLogger("jobs").info("备份已停用，跳过备份健康检查")
            return
        try:
            gone = prune_orphan_tmp(Path(data_dir) / "backups")
            if gone:
                log.info("清理中断备份 %d个：%s", len(gone), ", ".join(gone))
        except Exception: # noqa: BLE001
            log.warning("清理中断备份失败", exc_info=True)
        try:
            #陈旧时也会 `dispatcher.alert`（写 push_log），所以同样在写锁里
            with _write_lock(loops):
                check_backup_freshness(conn, data_dir, now=clock.now(),
                dispatcher=dispatcher)
        except Exception: # noqa: BLE001
            log.warning("备份陈旧检查失败", exc_info=True)

    def self_check_job():
        # **自检自己也得被看见**（v0.2.207，审查发现）：原来这里裸调，
        # `self_check` 一抛异常，`state["self_check"]` 就停在上一天的值，
        # `/api/status` 照旧显示绿——「自检挂了」恰恰是最没人知道的那种坏。
        # 同文件的 disk/cleanup/archive/backup 都有 try + 告警，只有这里漏了。
        try:
            reasons: dict[str, str] = {}
            result = self_check(cfg, conn, clock, reg=reg, reasons=reasons)
        except Exception:                   # noqa: BLE001 —— 自检失败不能把调度搞挂
            log.warning("自检执行失败", exc_info=True)
            if dispatcher is not None:
                with _write_lock(loops):
                    dispatcher.alert("self_check", "自检执行失败（异常，详见日志）", "P1")
            return
        state["self_check"] = result        # 心跳下一次会把 self_check 一起写进去，不会互相覆盖
        with _write_lock(loops), _heartbeat_lock:
            row = conn.execute(
                "SELECT detail FROM service_heartbeat WHERE service='jobs'").fetchone()
            detail = {**_json_load(row[0] if row else None), "self_check": result}
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO service_heartbeat(service, last_beat_at, detail)"
                    " VALUES ('jobs',?,?)",
                    (clock.now().isoformat(), _json(detail)),
                )
        if not all(result.values()) and dispatcher is not None:
            # **告警要说清为什么**（v0.2.252）：`自检失败：llm` 背后是三件处置完全不同的事
            # （`HTTP 401` 换密钥、`HTTP 429` 是额度、`ConnectTimeout` 才是链路），
            # 而 `push_log` 是唯一活得比容器久的地方——进程日志随重建清空（v0.2.240 教训）。
            failed = ",".join(f"{k}({reasons[k]})" if reasons.get(k) else k
                              for k, v in result.items() if not v)
            with _write_lock(loops):
                dispatcher.alert("self_check", f"自检失败：{failed}", "P1")

    # ---- 批2 Task 6：westock token 续期与自选股导入 ----------------------

    def westock_renew_job():
        """08:40：剩余 < 24h 就静默续期；「每天至多一次」的落点在 app_secret。

        失败后 08:46 还有一次（`westock_renew_retry` 任务），再失败才 P1 让人扫码。
        """
        from jobs.westock_renew import renew_if_needed

        runner = westock_runner
        if runner is None:
            import subprocess

            runner = subprocess.run
        kwargs = {} if westock_env_path is None else {"env_path": westock_env_path}
        # 写 `app_secret`（每天至多一次的落点 + 到期时间）：同进程每秒的 tick
        # 共用同一个 conn，不串行就会交错。启动补跑是 DateTrigger(+60s)，
        # 可能落在盘中任何时刻，所以不能只按「08:40 不在盘中」推断安全。
        #
        # **锁只包住写库那几句，不包脚本**：`_run` 会等扫码，最长 600 秒。
        # 原来整段都在锁里，续期期间每秒的 tick、心跳、快照缓存全部停摆，
        # watchdog 会判死，而独立健康文件照常刷新——Docker 绿着，业务已经停了。
        return renew_if_needed(conn, clock, runner, dispatcher=dispatcher,
                                write_lock=_write_lock(loops), **kwargs)

    def actions_refresh_job():
        """滚动推进除权/停牌刷新（每轮一小段，见 `make_refresh_hooks`）。"""
        # **每轮留一行文件痕迹**：容器 stdout 在部分宿主机上不落 docker logs
        # （实测连 `logger.info` 都进不去），只靠日志排障会瞎。
        # 文件小、每轮一行、自动截断，排查"这次到底跑没跑"时直接 cat。
        _trace(f"actions_refresh 开始 (mcp={type(mcp).__name__ if mcp is not None else 'None'})")
        refine_actions, refine_susp = make_refresh_hooks(mcp, cfg, conn, clock)
        if refine_actions is None:
            _trace("actions_refresh 跳过：westock 客户端不具备取数能力")
            return
        try:
            # 取数在锁外、写库在锁内，见 `_actions` 的说明
            n = refine_actions(_write_lock(loops), now=clock.now())
            # **`None` = 取数失败，必须有人知道**（v0.2.196）：这个 job 每 2 分钟
            # 跑一次，生产实测 `refresh_actions.last` 停在 20261117——除权数据
            # **15 天没刷新过一次**，而它只写 `log.warning` + 一行 `_trace` 文件。
            # 除权数据是 `daily_bars_adj.factor` 的输入，陈旧会让新除权股的
            # 前复权价格错（实测这类偏差 6%~19%），界面上完全看不出来。
            # 每 2 分钟告警会刷屏，所以一天只喊一次。
            if n is None:
                _trace("actions_refresh 取数失败（游标不动）")
                if dispatcher is not None:
                    with _write_lock(loops):
                        key = f"alerted.actions_failed.{clock.today()}"
                        # **顺序不能反**（v0.2.197，实机验证抓到的）：
                        # 先 INSERT 去重键再调 `alert()` 会炸
                        # `OperationalError: cannot start a transaction within a
                        # transaction`——INSERT 已经隐式开了事务，而 `alert()`
                        # 内部是 `with self.conn:`，二次 BEGIN 直接抛错。
                        # 抛错后异常冒到外层 except，**告警一条都没发出去**，
                        # 而去重键已经落下 → 当天余下时间彻底静默。
                        #
                        # 正确顺序：先告警（它自己管事务），拿到返回值确认真的发出去了，
                        # 再记去重键。`alert()` 的返回值语义见它的 docstring：
                        # 维护模式/30 分钟冷却都会返回 False。
                        seen = conn.execute(
                            "SELECT 1 FROM job_state WHERE name = ?", (key,)).fetchone()
                        if seen is None:
                            sent = dispatcher.alert(
                                "actions", "除权数据刷新失败（上游无响应）："
                                "前复权因子会停在旧值，新除权股的价格会算错", "P1")
                            if sent:
                                with conn:
                                    conn.execute(
                                        "INSERT OR REPLACE INTO job_state(name, value)"
                                        " VALUES (?, '1')", (key,))
                            else:
                                # 没发出去就不记账：2 分钟后的下一轮再试
                                # （`alert` 自己有 30 分钟冷却，不会刷屏）
                                _trace("除权告警未发出（冷却或维护模式），本轮不记账")
                    return
            # 停牌很便宜（1 个请求），每轮顺手带上；**写库同样要持锁**
            # （它写 suspension_calendar，与 tick 共享同一个 conn）
            if refine_susp is not None:
                refine_susp(_write_lock(loops))
        except Exception as exc:                                  # noqa: BLE001
            _trace(f"actions_refresh 异常：{type(exc).__name__}: {exc}")
            log.warning("除权/停牌滚动刷新异常：%s: %s", type(exc).__name__, exc)
            return
        _trace(f"actions_refresh 结束：写入 {n} 行")
        if n is not None:
            log.info("除权滚动刷新：本段写入 %s 行", n)

    def westock_import_job():
        """09:00：手机自选股单向导入 `watch_stock(source='westock')`（只增不改）。"""
        if mcp is None:
            return 0
        from mcp.westock import import_watchlist

        # 写 `watch_stock`：与 tick 共用同一个 conn，必须串行
        with _write_lock(loops):
            return import_watchlist(conn, mcp)

    sched.add_job(tick_job, "interval", seconds=1, id="tick", **JOB_DEFAULTS)
    sched.add_job(heartbeat_job, "interval", seconds=HEARTBEAT_S, id="heartbeat", **JOB_DEFAULTS)
    # 健康标记独立调度：与心跳同频，但**不取写锁**（见 health_touch_job 的说明）
    sched.add_job(health_touch_job, "interval", seconds=HEARTBEAT_S, id="health_touch",
                    **JOB_DEFAULTS)
    # **每个 CronTrigger 都要显式 timezone**：容器是 UTC，不传时 APScheduler 按本地时区
    # 解释 hour/minute，15:05 的 eod 会跑到北京时间 23:05。
    sched.add_job(eod_job, CronTrigger(hour=15, minute=5, day_of_week="mon-fri", timezone=SH),
                    id="eod", **JOB_DEFAULTS)
    sched.add_job(eod_watchdog_job,
                    CronTrigger(hour=15, minute=45, day_of_week="mon-fri", timezone=SH),
                    id="eod_watchdog", **JOB_DEFAULTS)
    sched.add_job(cleanup_job, CronTrigger(hour=16, minute=0, day_of_week="mon-fri", timezone=SH),
                    id="cleanup", **JOB_DEFAULTS)
    # 磁盘巡检**每 10 分钟**，与交易日/盘中窗口无关（磁盘不看开市）
    sched.add_job(disk_job, "interval", minutes=10, id="disk", **JOB_DEFAULTS)
    # 告警补发与磁盘巡检同频：ntfy 短暂抽风通常几分钟内恢复，拖久了通知就过期了
    sched.add_job(push_retry_job, "interval", minutes=10, id="push_retry", **JOB_DEFAULTS)
    # 15:30 归档 `agent_turn`（90 天前移到 archive 表，不删）。**不注册就永远不跑**：
    # 批1 的 cleanup 不管这张表，回合表会无限增长
    sched.add_job(archive_job, CronTrigger(hour=15, minute=30, day_of_week="mon-fri",
                                            timezone=SH), id="archive", **JOB_DEFAULTS)
    sched.add_job(backup_job,
                    CronTrigger(hour=BACKUP_HOUR, minute=BACKUP_MINUTE, timezone=SH),
                    id="backup", misfire_grace_time=3600, coalesce=True, max_instances=1)
    sched.add_job(self_check_job,
                    CronTrigger(hour=8, minute=55, day_of_week="mon-fri", timezone=SH),
                    id="self_check", **JOB_DEFAULTS)
    #备份健康：**每天**跑（含周末）。备份23:30跑、库7×24在写，
    #没有理由只在工作日检查——周五断档要等到周一会浪费两天窗口。
    sched.add_job(backup_health_job,
        CronTrigger(hour=8, minute=55, timezone=SH),
        id="backup_health", **JOB_DEFAULTS)
    # **缺口自愈**：09:35 跑（开盘后 5 分钟，避开 09:30 的竞价/开盘作业尖峰），
    # 每天一次、不看交易日——周末补上周五漏下的洞同样有意义，而且周末上游
    # 空闲、限速器不会跟盘中三循环抢。
    # 这个 job 存在的理由见 `gap_heal_job` 的 docstring：`backfill` 原先
    # 只有命令行入口，EOD 又只看最后一根 bar，中间的空洞没有任何人负责。
    sched.add_job(gap_heal_job,
        CronTrigger(hour=9, minute=35, timezone=SH),
        id="gap_heal", **JOB_DEFAULTS)
    sched.add_job(members_job,
                    CronTrigger(hour=8, minute=50, day_of_week="mon-fri", timezone=SH),
                    id="members", **JOB_DEFAULTS)
    sched.add_job(auction_job,
                    CronTrigger(hour=9, minute=25, second=30, day_of_week="mon-fri", timezone=SH),
                    id="auction", **JOB_DEFAULTS)
    # 竞价补跑：09:25:00 撮合、09:30:00 开盘，这中间的量就是竞价量。
    # market 快照循环约 60 秒一轮，09:25:30 那一刻缓存里可能还是 09:24:xx 的
    # （集合竞价没撮合，累计量恒为 0）——`capture_auction` 会拒收并拒绝落库。
    # 09:27:30 再来一轮：距撮合 150 秒，必然至少有一轮撮合后的快照。
    # 同一分钟里两轮不会都落库：第一轮采到就写了 `auction.<day>` 标记。
    sched.add_job(auction_job,
                    CronTrigger(hour=9, minute=27, second=30, day_of_week="mon-fri", timezone=SH),
                    id="auction_retry", **JOB_DEFAULTS)
    sched.add_job(close_digest_job,
                    CronTrigger(hour=15, minute=10, day_of_week="mon-fri", timezone=SH),
                    id="close_digest", **JOB_DEFAULTS)
    # 08:40 续期 + 08:46 唯一一次重试（间隔 ≥5 分钟，与 renew_if_needed 的退避一致）；
    # 09:00 自选股导入（09:15 开盘前完成，不占用盘中资源）
    #
    # **续期必须每天跑，不能只挂 mon-fri**：token 到期时刻由腾讯决定，不认交易日历。
    # 续期到期日可能正好落在周末：只挂工作日 cron 的话周六周日都不跑，
    # 直到周一 08:40 才动——那时已过期 18.8 小时，期间任何 westock 调用都失败
    # （除权事件、停牌日历）。续期本身很便宜（剩 ≥24h 直接 skip），
    # 多跑周末两天没有成本。
    sched.add_job(westock_renew_job,
                    CronTrigger(hour=8, minute=40, timezone=SH),
                    id="westock_renew", **JOB_DEFAULTS)
    sched.add_job(westock_renew_job,
                    CronTrigger(hour=8, minute=46, timezone=SH),
                    id="westock_renew_retry", **JOB_DEFAULTS)
    # **启动补跑**：`misfire_grace_time` 只有 5 分钟，08:40 那一刻进程不在
    # （部署、重启、崩溃）这次就整个丢了。补跑是幂等的——
    # `renew_if_needed` 剩 ≥24h 直接 skip、当天已成功也 skip，
    # 所以每次启动都调一次不会重复打腾讯。
    # 用 DateTrigger（跑一次就没了），若改成 interval 等于把频率调成每分钟。
    #
    # **`run_date` 用占位值，真正的时刻在 `sched.start()` 之前由
    # `arm_startup_renew()` 重算**。原因：本函数在 `startup_recovery()` **之前**执行，
    # 而后者会补跑最多 5 天 EOD（每只票都发请求），耗时可达数十分钟。若在这里把
    # `run_date` 定成 `now+60s`，等到 `sched.start()` 时它早已过期，
    # 超过 `misfire_grace_time`(300s) 就被 APScheduler **静默丢弃**——
    # 启动补跑一次都不跑，而且不报错。那正是这道保险要兜的场景。
    sched.add_job(westock_renew_job, "date",
                    run_date=clock.now() + timedelta(seconds=STARTUP_RENEW_DELAY_S),
                    id="westock_renew_startup", **JOB_DEFAULTS)

    def arm_startup_renew() -> None:
        """在调度器启动前重算补跑时刻（`startup_recovery` 之后调用）。"""
        sched.modify_job("westock_renew_startup",
                            next_run_time=clock.now() + timedelta(seconds=STARTUP_RENEW_DELAY_S))

    sched.add_job(westock_import_job,
                    CronTrigger(hour=9, minute=0, day_of_week="mon-fri", timezone=SH),
                    id="westock_import", **JOB_DEFAULTS)
    # **除权/停牌滚动刷新**：上游限频决定了一次拉不完全市场（实测连发 8–10 个
    # 请求就限频、单次返回也残缺），所以每 20 分钟推进一小段（游标见
    # `jobs/eod.py::actions_cursor`），几天滚完一遍全市场。
    #
    # 避开盘中：15:05 的 eod 与 09:15–15:10 的
    # tick 才是主链路。除权数据不是实时数据，晚几小时无所谓，所以只在
    # 非交易时段（开盘前 + 收盘后 + 全天周末）推进，把白天的限频额度留给行情。
    # **盘中禁区 09:15–15:10**：`minute="*/20"` 会把 15:00 也算进去（落在禁区内
    # 且紧贴 15:05 的 eod），所以小时段只留 6–8 点与 16–23 点。
    #
    # **间隔从 20 分钟压到 2 分钟**（v0.2.70）：实测单轮只花 1.2 秒（4 批 × 10 只），
    # 而 20 分钟一轮意味着一天只有 31 轮、全市场 5583 只要跑 4.5 天。
    # 逐级加压实测（同一轮里连发不同批数）：
    #   批数 4 → 1.2 秒收到 24 只；批数 6/8/10 → 触发限频、退避 90 秒后只收到 13/46/30 只
    # 也就是说**加大每轮批数反而慢 40 倍**，真正的瓶颈是"多久跑一次"。
    # 2 分钟一轮 = 一天约 310 轮，全市场约 7 小时跑完一圈（单轮 1.2 秒，占用极低）。
    # 开盘前（09:00、09:10）与收盘后（15:20、15:40）用独立的分钟级触发补上。
    sched.add_job(actions_refresh_job,
                    CronTrigger(hour="6-8,16-23", minute="*/2", day_of_week="mon-fri",
                                timezone=SH),
                    id="actions_refresh", **JOB_DEFAULTS)
    sched.add_job(actions_refresh_job,
                    CronTrigger(hour=9, minute="0,10", day_of_week="mon-fri", timezone=SH),
                    id="actions_refresh_premarket", **JOB_DEFAULTS)
    sched.add_job(actions_refresh_job,
                    CronTrigger(hour=15, minute="20,40", day_of_week="mon-fri", timezone=SH),
                    id="actions_refresh_postclose", **JOB_DEFAULTS)
    # 周末同样避开 09:20–15:00（虽然没行情，但保持同一套口径、也少打扰用户）
    sched.add_job(actions_refresh_job,
                    CronTrigger(hour="6-8,16-23", minute="*/2", day_of_week="sat,sun",
                                timezone=SH),
                    id="actions_refresh_weekend", **JOB_DEFAULTS)
    sched.add_job(actions_refresh_job,
                    CronTrigger(hour="9", minute="0,10", day_of_week="sat,sun", timezone=SH),
                    id="actions_refresh_weekend_am", **JOB_DEFAULTS)
    sched.add_job(actions_refresh_job,
                    CronTrigger(hour="15", minute="20,40", day_of_week="sat,sun", timezone=SH),
                    id="actions_refresh_weekend_pm", **JOB_DEFAULTS)
    state["arm_startup_renew"] = arm_startup_renew
    return sched, state


def self_check(cfg, conn, clock, reg=None, http=None, reasons=None) -> dict[str, bool]:
    """08:55 自检四项：上游快照 / ntfy / 池子 / LLM。键固定，心跳与告警共用这一份。

    `reasons`（可选）：失败项的原因写进来（`{"llm": "HTTP 401"}`），供告警文案用。
    2026-12-16 08:55:10 那条 P1「自检失败：llm」就是这个信息缺口：异常被下面的
    `except` 吞成 False、进程日志又随容器重建清空，事后只能靠「告警正好落在
    第 10 秒」反推是探针超时——401（密钥）、429（额度）、超时三件事处置完全不同。
    """
    out = {"upstream": False, "ntfy": False, "pool": False, "llm": False}
    why = reasons if reasons is not None else {}

    def _fail(key: str, reason: str) -> None:
        out[key] = False
        why[key] = reason

    try:
        if reg is not None:
            quotes, _ = reg.snapshot(["sh000001"])
            out["upstream"] = bool(quotes)
    except Exception as exc:                       # noqa: BLE001
        _fail("upstream", type(exc).__name__)
    try:
        import httpx

        resp = httpx.get(f"{cfg.notify.ntfy_url}/v1/health", timeout=10,
                    trust_env=not _direct_http())
        out["ntfy"] = resp.status_code == 200 and (resp.json() or {}).get("healthy") is True
        if not out["ntfy"] and resp.status_code != 200:
            _fail("ntfy", f"HTTP {resp.status_code}")
    except Exception as exc:                       # noqa: BLE001
        _fail("ntfy", type(exc).__name__)
    try:
        cal = TradingCalendar(conn)
        prev = cal.prev(clock.today())
        out["pool"] = conn.execute(
            "SELECT 1 FROM pool WHERE trade_date = ? LIMIT 1", (prev,)).fetchone() is not None
        if not out["pool"]:
            _fail("pool", f"{prev} 无池子")
    except Exception as exc:                       # noqa: BLE001
        _fail("pool", type(exc).__name__)
    try:
        out["llm"] = _llm_probe(cfg, reasons=why)
    except Exception as exc:                       # noqa: BLE001
        _fail("llm", type(exc).__name__)
    return out


#: LLM 自检探针的默认超时（秒）。
#:
#: **不能给 10 秒**：`config/llm.yaml` 记着同一站点的实测——中转站繁忙时段单次
#: 调用 23–31 秒（连只回 1 个 token 的也是，网关排队），真回合因此配的是
#: `agent_call_s: 0`（不设上限）+ 3 次重试。探针用 10 秒硬超时等于拿比业务
#: 更严的尺子去量业务：2026-12-16 08:55:00 起第 10 秒推的那条 P1
#: 「自检失败：llm」就是探针自己的 `timeout=10`，而 09:17:12 起当天 589 次
#: 调用全部正常。站点显式配了正数的 `agent_call_s` 时按配置走（同一个口径）。
LLM_PROBE_TIMEOUT_S = 45


def _llm_probe(cfg, timeout_s: float | None = None,
               reasons: dict | None = None) -> bool:   # pragma: no cover - 网络，单独单测
    """发一次最小补全，判断 LLM 链路是否可用。

    四条口径（每条都对应一次真实误判）：

    1. **url 从 yaml 或环境变量取**：`config/llm.env` 这个文件从来就不存在
       （密钥在 `~/.config/stock-screener/llm.env`，由 compose `env_file` 注入成
       环境变量）。旧实现读那个路径永远读不到 → `llm` 恒 False → 每天 08:55
       误报 P1，把真故障淹掉。
    2. **必须带密钥**：不带 Authorization 时服务端返 401。
    3. **401/403 是故障，不是健康**：旧判据 `status_code < 500` 把鉴权失败当正常，
       密钥过期时自检照样报绿——最该告警的情况恰好不告警。
    4. **超时按业务口径**（v0.2.252）：见 `LLM_PROBE_TIMEOUT_S`。失败时往
       `reasons["llm"]` 写一行原因（异常类名或 `HTTP <status>`），写进告警正文。
    """
    import os

    import httpx

    # **环境变量优先**，与 `llm/client.py` 的覆盖顺序一致：
    # 演练要用 `LLM_BASE_URL=http://blackhole:1` 把链路指走，
    # 探测若反着取（yaml 优先）就永远探不到真实配置，演练也失效。
    url = (os.environ.get("LLM_BASE_URL")
            or getattr(getattr(cfg, "llm", None), "base_url", None) or "").strip()
    if not url:
        if reasons is not None:
            reasons["llm"] = "未配置 LLM_BASE_URL"
        return False
    key_env = str(getattr(getattr(cfg, "llm", None), "api_key_env", "") or "LLM_API_KEY")
    api_key = os.environ.get("LLM_API_KEY") or os.environ.get(key_env, "")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    # **必须用配置里的真实模型名**：写死 "probe" 时，凡是"正常调用可用、
    # 但不存在叫 probe 的模型"的端点（很常见）都会被自检判成故障，
    # 08:55 那次自检就会推一条假告警。
    model = (os.environ.get("LLM_MODEL")
                or getattr(getattr(cfg, "llm", None), "model", None) or "").strip()
    if not model:
        if reasons is not None:
            reasons["llm"] = "未配置模型名"
        return False
    if timeout_s is None:
        configured = float(getattr(getattr(getattr(cfg, "llm", None), "timeouts", None),
                                   "agent_call_s", 0) or 0)
        timeout_s = configured if configured > 0 else LLM_PROBE_TIMEOUT_S
    try:
        resp = httpx.post(f"{url.rstrip('/')}/chat/completions", timeout=timeout_s,
                trust_env=not _direct_http(),
                        headers=headers,
                        json={"model": model, "messages": [{"role": "user", "content": "ping"}],
                            # **预算不能给 1**（v0.2.239）：deepseek-flash 先输出
                            # 思考标记再给正文，1 个 token 会返回 finish_reason=length、
                            # content 为空。生产实测 2026-12-15 08:55 自检报「LLM 故障」，
                            # 而 09:17 的第一个回合就成功了——是探针自己在误报。
                            # 探针只关心"链路通不通"，多出这几十个 token 的预扣可以忽略。
                            "max_tokens": 64})
    except Exception as exc:                       # noqa: BLE001
        if reasons is not None:
            reasons["llm"] = type(exc).__name__
        return False
    # 4xx 一律不算健康：401/403 是密钥问题，404/400 是路径或参数问题，
    # 这些正是自检该报出来的；只有 2xx/3xx 才说明链路通。
    if resp.status_code >= 400:
        if reasons is not None:
            reasons["llm"] = f"HTTP {resp.status_code}"
        return False
    return True




def _install_stack_dump() -> None:                  # pragma: no cover - 排障用
    """收到 `SIGUSR1` 时把所有线程的调用栈打到 stderr。

    容器里没有 gdb / py-spy，进程卡住时只能靠这个。日志管道不通时，
    `/proc/<pid>/fd/2` 仍能直接读到这段输出。
    """
    import faulthandler
    import signal

    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True)
        log.info("已注册 SIGUSR1 栈转储（kill -USR1 <pid>）")
    except (AttributeError, ValueError):
        pass


def _trace_path() -> Path:
    """trace 文件路径（测试可以 monkeypatch 掉）。"""
    return Path("/tmp/actions_refresh.trace")


#: `_trace()` 的互斥锁。滚动任务和启动恢复会并发调用它，而"读-改-写"
#: 三步不是原子的：不加锁会互相覆盖，丢行。
_TRACE_LOCK = threading.Lock()


def _trace(msg: str) -> None:                       # pragma: no cover - 排障用
    """往 `/tmp/actions_refresh.trace` 追加一行（保留最近 200 行）。

    容器 stdout 在部分宿主机上不落 `docker logs`（实测 `logger.info` 也进不去），
    定时任务"到底跑没跑"就只能靠这条文件痕迹，否则排障只能猜。
    """
    from datetime import datetime

    path = _trace_path()
    try:
        with _TRACE_LOCK:
            lines = (path.read_text(encoding="utf-8").splitlines()[-200:]
                        if path.exists() else [])
            lines.append(f"{datetime.now(SH):%Y-%m-%d %H:%M:%S} {msg}")
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def _run_eod_with_retry(run_eod, cfg, reg, conn, clock, log):
    """跑 EOD；撞写锁就退避重试。返回 `(report, failed_exc)`，二者恰有一个非 None。

    **为什么要重试**（v0.2.192，生产事故 2026-12-01）：15:05 的 EOD 抛
    `sqlite3.OperationalError: database is locked`——不是"任务坏了"，而是
    "这一刻没抢到写锁"（某个备份/回填/自愈正在跑）。整轮回滚后当天没有 bar、
    没有选股池，只能等人工重启容器走 `startup_recovery` 补跑。

    两道防线缺一不可：
      · **独立连接**（`_own_connection`，busy_timeout=60s）：共享连接只有 5 秒，
        且上面可能压着别的线程未提交的事务——EOD 一开大事务必输。
      · **退避重试**：60 秒还不够的极端情形（备份拷 1.3G）留给这一层。

    重试只在**锁冲突**时进行；逻辑错误立刻返回，不浪费时间也不掩盖问题。
    """
    last = None
    for attempt in range(EOD_LOCK_RETRIES + 1):
        if attempt:
            delay = EOD_LOCK_RETRY_DELAY_S * attempt
            log.warning("EOD 撞锁，%d 秒后重试（第 %d/%d 次）",
                        delay, attempt, EOD_LOCK_RETRIES)
            time.sleep(delay)
        try:
            return run_eod(cfg, reg, _own_connection(conn), clock), None
        except Exception as exc:                   # noqa: BLE001
            last = exc
            if "locked" not in str(exc).lower():
                log.exception("EOD 失败（非锁冲突，不重试）")
                return None, exc
            log.warning("EOD 第 %d 次尝试撞锁：%s", attempt + 1, exc)
    log.error("EOD 锁冲突重试 %d 次后仍失败", EOD_LOCK_RETRIES)
    return None, last


def _sector_snapshot_codes(conn) -> list[str]:
    """从板块快照里取板块代码（含 `gn_*`）。读不到就返回空列表，不抛。"""
    try:
        row = conn.execute(
            "SELECT payload FROM snapshot_cache WHERE scope = 'sector'").fetchone()
        if not row or not row[0]:
            return []
        payload = _json_load(row[0]) or {}
        return [r.get("code") for r in payload.get("rows", []) if r.get("code")]
    except Exception:                              # noqa: BLE001 —— 读不到就不补，别拖垮刷新
        # **必须留痕**（v0.2.194）：静默返回空列表会让"概念板块永远补不上"
        # 变成一个没人看得见的状态——轮转每天照跑、一个板块都不补，日志一行没有。
        log.warning("读不到板块快照，本次跳过概念板块补齐", exc_info=True)
        return []


def _own_connection(conn):
    """给启动恢复的 EOD 补跑开一份**独立连接**。

    共享连接是 `check_same_thread=False`，多个线程可以在它上面调用，
    但它们**共享同一个事务状态**：一个线程 `with conn` 提交时，
    会把另一个线程还没写完的事务一起提交掉（实测能留下半条 EOD 数据）。
    EOD 补跑是一个跨表长事务，必须与快照线程隔离。
    """
    import sqlite3

    row = conn.execute("PRAGMA database_list").fetchone()
    path = row[2] if row and row[2] else None
    if not path:
        return conn                          # 内存库（测试）：无法隔离，退回共享连接
    own = sqlite3.connect(path, check_same_thread=False)
    own.row_factory = sqlite3.Row
    own.execute("PRAGMA journal_mode = WAL")
    # **要比共享连接的 5 秒长得多**：EOD 一个事务要写几千行、跑 1～3 分钟，
    # 期间快照线程会在另一条连接上要写锁。5 秒一过就 `database is locked`，
    # 而 EOD 一旦中途失败会整轮回滚、重跑一遍又是同样结果。
    # 给足 60 秒，让 SQLite 自己排队等，而不是让 EOD 输掉这场竞争。
    own.execute("PRAGMA busy_timeout = 60000")
    own.execute("PRAGMA foreign_keys = ON")
    return own


def _call_with_lock(fn, lock):
    """回调声明了参数就传 `lock`，否则原样调用。

    除权/停牌回调需要一把共享锁才能安全写库；但零参回调（早期测试桩）也不该因此
    报错。用 `inspect` 判一次，不做 try/except TypeError 那种会吞掉内部错误的写法。
    """
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return fn()
    # 只有存在"能接收一个位置参数"的形参时才传 lock。
    # 光看"参数列表非空"会把 `*args` 形式的包装回调也算进去，
    # 于是 lock 被塞进它的 args 里——那个回调拿到的是一把锁而不是自己想要的参数。
    accepts_positional = any(
        p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params)
    return fn(lock) if accepts_positional else fn()


def startup_recovery(cfg, conn, clock, *, reg, tick=None, dispatcher=None, loops=None,
                        refresh_actions=None, refresh_suspensions=None, run_eod=None,
    data_dir="data") -> dict:
    """D10 启动恢复：盘中立即起循环；跨日补跑 eod；除权刷新按「距上次 ≥7 天」补。"""
    out = {"loops_started": False, "eod_days": [], "eod_ran": [], "eod_skipped": [],
            "eod_failed": [], "refresh_actions": False, "backup_catch_up": None}
    now = clock.now()
    today = clock.today()

    # **无条件起循环**：只在「启动那一刻正在盘中」才起的话，09:14 前重启的容器
    # 当天就再也不会抓快照（容器重启、VM 重启都落在这个坑里）。
    # 请求频率与时段由循环内部的 `_in_session` / 交易日闸控制。
    if tick is not None:
        tick.detector.seed_today()
    if loops is not None:
        loops.start()
        out["loops_started"] = True
    # **起了循环之后就有并发写者了**：`loops.start()` 立刻拉起快照线程，
    # 它们经 `_write_cache` 写共享连接。所以下面凡是要写**共享连接**的地方
    # （marker、除权/停牌回调的写库）都走 `write_lock`。
    # 例外是 EOD 补跑：它跑在自己的连接上（见 `_own_connection`），
    # 事务与共享连接天然隔离，因此不持这把锁、也不会被快照线程打断。
    # （无 loops 时是 nullcontext，单测里照常可跑。）
    import contextlib

    write_lock = loops.lock if loops is not None else contextlib.nullcontext()

    # **节假日表过期要主动喊**：`builtin_holidays` 是硬编码的（只覆盖到 2027-10-07），
    # 过期后每个工作日都会被当成交易日。这本身不致命——EOD 会被上游快照的日期闸
    # 挡成 `skipped`，而 `skipped` 立即 `break`、不会反复刷请求——但**没人会注意到
    # 表已经过期**，直到某天在节假日里看到莫名其妙的重试。
    # v0.2.243 起 `calendar_stale_reason()` 用的是「内置表 + config/holidays.yaml」
    # 合并后的最大值，判据只有一份（原来是这里另外用 max(builtin_holidays) 再算一遍，
    # 于是运维往配置里补了假、这里照样喊过期）。
    from core.clock import calendar_stale_reason

    reason = calendar_stale_reason(SystemClock().now())
    if reason:
        log.warning("交易日历：%s", reason)

    # 跨日缺口：从「最后一次成功的 eod」之后逐日补跑（最多 5 天，避免一次开机跑一整天）
    cal = TradingCalendar(conn)
    # **按「有没有 marker」选候选，而不是「大于最后一个 marker」**
    # （2026-11-30，P1）。后者有个空洞：若 marker 是 10-28 和 10-30、
    # 缺 10-29，则 `done = 1030`，候选变成「大于 1030」——**10-29 永远不再补**，
    # 而它缺的那根 bar 会让次日 EOD 的 `prev_day` 直接跨过去。
    #
    # 换成集合差：所有没有 marker 的交易日都是候选（下面仍只取最后 5 天）。
    _done_markers = {
        int(str(r[0]).split(".", 1)[1])
        for r in conn.execute("SELECT name FROM job_state WHERE name LIKE 'eod.%'")
        if str(r[0]).split(".", 1)[1].isdigit()
    }
    closed = [d for d in sorted(cal.days)
              if d < _ymd(today) and d not in _done_markers]

    # **当天也要补**：cron 的 misfire_grace_time 只有 5 分钟，进程只要恰好在
    # 15:05–15:10 之间不在（部署、重启、崩溃），当天 EOD 就永远不跑——
    # 而候选原本只有 `d < today`，重启也救不回来。缺了当天的 bar，
    # 次日 EOD 的 `prev_day` 会直接跨过这一天。
    #
    # 但收盘前不能补：那时 bar 还没定盘，写进去就是错的。
    # 判据用与 `eod_job` 同一个 `close_time + CLOSE_BUFFER_MIN`，不另立一套字面量。
    # **不能用 `today_ymd in cal.days`**：交易日历来自 `sh000300` 的 bar，
    # 而今天那根 bar 正是 EOD 写进去的。EOD 从没跑过时日历必然不含今天，
    # 于是「今天该补跑」这个条件恰好在最需要它的时候不成立（鸡生蛋）。
    # `is_trading_day` 对超出日历最大日期的日期按工作日 + 内置节假日判定。
    today_ymd = _ymd(today)
    if cal.is_trading_day(today_ymd):
        close_time = cal.close_time(today_ymd) or str(cfg.markets.session.close_time)
        from jobs.eod import _minutes, CLOSE_BUFFER_MIN

        # **门槛必须对齐 EOD cron 的时刻，不能只对齐"收盘+缓冲"**
        # （2026-11-30，P0）。`config/markets.yaml` 的 `close_time` 是
        # "14:57"（集合竞价开始），`CLOSE_BUFFER_MIN=5` 得出 **15:02**，
        # 而 `eod_job` 的 cron 是 **15:05** —— 中间 3 分钟是空档。
        #
        # 容器若在 15:02–15:05 之间重启（部署、崩溃重启），这里就会认为
        # "今天已经过了 EOD 时间"，拿**盘中快照**跑完 EOD 并写 marker；
        # 15:05 的 cron 看到 marker 已存在就跳过。当天因此永久落在
        # 一个未定盘的 bar 上，而选股池是用它算的。
        #
        # 判据改成 `max(收盘+缓冲, eod cron 时刻)`：cron 之前一律不补，
        # 让 15:05 那次正常跑。
        _eod_cron_min = _minutes(_EOD_CRON_HM)
        if _minutes(clock.now().time()) >= max(
                _minutes(close_time) + CLOSE_BUFFER_MIN, _eod_cron_min):
            marker = conn.execute("SELECT 1 FROM job_state WHERE name = ?",
                                    (f"eod.{today_ymd}",)).fetchone()
            if marker is None:
                closed.append(today_ymd)

    # **启动时补一次备份健康检查**（评审 M2）：`backup_job`的
    # `misfire_grace_time`只在「调度器在跑但被阻塞」时生效——进程在23:30
    #不在，那次备份就**永久丢了**；陈旧检查挂在08:55的单次 cron上，
    #容器若恰好那时不在，当天的检查也丢。启动补一次，代价接近零。
    # **补备份，不只是检查**：上面这段注释说"永久丢了"，但当时只加了检查，
    # 于是 2026-11-24 那次部署（23:30:14）真的把当晚备份弄丢了，
    # 46 小时内没有任何自愈动作，只在次日 08:55 报了一条 backup_stale。
    # `catch_up_missed_backup` 判断"今天该备但没备"就立刻补一份。
    try:
        # **补备也要按磁盘水位收缩份数**（v0.2.194，评审指出）：这里原来用默认
        # `keep=5`，于是"磁盘 80%+ 时部署重启"——恰恰是最常见的情形——补一份备份
        # 就又把份数轮回到 5，把上一处刚省下的空间还回去。
        try:
            from jobs.cleanup import disk_used_pct

            _pct = disk_used_pct(data_dir)
        except Exception:                          # noqa: BLE001 —— 读不到就按默认值
            _pct = None
        # **备份停用时不补备、也不做陈旧检查**（v0.2.218）：备份不跑，
        # 陈旧检查每天都会报一条"备份过期"的 P0，那是必然的误报。
        if _backup_enabled():
            made = catch_up_missed_backup(conn, data_dir, clock,
                                          keep=effective_keep(disk_pct=_pct))
            if made is not None:
                out["backup_catch_up"] = str(made)
                log.warning("启动补备完成：%s", made)
    except Exception: # noqa: BLE001 ——补备失败不能拖死启动恢复
        log.warning("启动补备失败", exc_info=True)
    if _backup_enabled():
        try:
            with write_lock:
                check_backup_freshness(conn, data_dir, now=now, dispatcher=dispatcher)
        except Exception: # noqa: BLE001 ——启动恢复不能被它拖死
            log.warning("启动时备份陈旧检查失败", exc_info=True)
    
    out["eod_days"] = closed[-5:]
    runner = run_eod
    if runner is None:
        from jobs.eod import run_eod as _run_eod

        runner = _run_eod
    # **EOD 补跑用独立连接，不持写锁**。
    #
    # 两个约束同时成立：
    # ① 不能持锁——`run_eod` 会取全市场快照、还可能回填缺口，一个交易日
    #    十几秒到几十秒，持锁期间每秒的 tick 全被堵死。
    # ② 不能用**共享连接**——`check_same_thread=False` 只允许跨线程调用，
    #    WAL 也不会为同一连接的不同线程开独立事务。`run_eod` 有一个跨表长事务，
    #    期间若快照线程在同一连接上 `with conn` 提交，会把 EOD 的**半成品事务
    #    一起提交掉**（实测：第一根 bar 残留、第二根回滚、adj 表为空）。
    #
    # 独立连接让两边的事务彻底隔离；WAL 下双方照常并发，写冲突由
    # `busy_timeout` 和 SQLite 自身的写锁串行化。
    eod_conn = _own_connection(conn)
    for day in out["eod_days"]:
        try:
            # 用钉在该日的时钟：run_eod 只认 clock.today()，快照日期闸保证不会写错日
            report = runner(cfg, reg, eod_conn, _DayClock(clock, day))
        except Exception as exc:               # noqa: BLE001 —— 补跑失败要留痕
            out["eod_failed"].append({"date": day, "error": repr(exc)})
            # **同样不能 break**：某一天的上游异常不该让当天也放弃。
            log.warning("EOD 补跑 %s 失败：%r，继续补后续日期", day, exc)
            continue
        if getattr(report, "skipped", False):
            # **不能 break**（2026-11-30，P0）。原先的注释说"后续日期必然
            # 同样跳过"，那个理由不成立：`skipped` 的成因不只有"快照停在
            # 上个交易日"，还有"宇宙未回填"（eod.py 的 `if not codes`）。
            # 这两种都不保证后面几天也跳过。
            #
            # 实测：10-28 因故没跑、10-29 也缺、10-30 收盘后进程才起来 →
            # 候选是 [1028, 1029, 1030]，1028 一 skipped 就 break，
            # **当天（1030）的 bar 一条都没写**，而没有任何日志或告警。
            # 循环是按日期升序的，"最旧的那天坏了"不该连累最新那天。
            #
            # 不写 marker 是对的（那天确实没跑成），但必须**留痕**：
            # 用户看到的是"今天没有池子"，而这里知道是因为哪一天卡住了。
            out["eod_skipped"].append(day)
            log.warning("EOD 补跑跳过 %s（快照日期不符/宇宙未回填），继续补后续日期", day)
            continue
        # marker 走共享连接，由共享写锁保护
        with write_lock, conn:
            conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, 'done')",
                            (f"eod.{day}",))
        out["eod_ran"].append(day)

    # refresh_actions：键不存在或距上次 ≥7 天就补跑（周日不是交易日，不能用 contains 判）
    row = conn.execute("SELECT value FROM job_state WHERE name='refresh_actions.last'").fetchone()
    last_refresh = int(row[0]) if row and str(row[0]).isdigit() else None
    # **必须按日期差**：YYYYMMDD 当整数减，20261101-20261031 = 70，跨月会被误判成「满 7 天」
    due = last_refresh is None or _days_between(_ymd(today), last_refresh) >= 7
    if due and refresh_actions is not None:
        # **这里不能先 `with write_lock` 再调回调**：回调遵循 `f(lock=None)` 契约，
        # 会在**写库那一步**自己取这把锁；而生产锁是 `threading.Lock()`（不可重入），
        # 同线程二次取得就死锁——`sched.start()` 在恢复之后，主线程一卡，
        # 调度器永远起不来，快照线程也跟着等锁。
        #
        # 正确做法：把锁**传进**去，由回调自己在写库时持有（取数仍在锁外）。
        # **`None` = 取数失败，`0` = 查到了但确实没有**。
        # 两者必须分开：停牌返回 0 行是正常的（今天没人停牌），
        # 而"取数失败"如果被当成成功，就会按「距上次 ≥7 天」把重试推到下周
        # ——0.2.33 上线时正是这样，`corporate_actions` 官方行一直是 0。
        # **先停牌后分红**：停牌只要 1 个请求，分红要 100 多个。
        # 反过来的话，等分红那一百多个请求打完，停牌请求正好撞上上游
        # 「服务限频」返回 isError，于是整次刷新被判失败、时间戳不盖、
        # 下次启动从头再来一遍——实测就是这么卡住的。
        # **停牌失败不连坐除权**：停牌只有 1 个请求，撞上个限频很容易；
        # 若因此判定整次刷新失败、不盖时间戳，分红那边已经写进去的数据
        # 每次启动都要重拉一遍，反而持续消耗配额、持续撞限频。
        # 所以：除权失败才不盖戳；停牌单独记失败，下次启动再试。
        susp = (_call_with_lock(refresh_suspensions, write_lock)
                if refresh_suspensions is not None else None)
        wrote = _call_with_lock(refresh_actions, write_lock)
        failed = wrote is None
        if refresh_suspensions is not None and susp is None:
            log.warning("停牌刷新取数失败（不连坐除权；除权本次写入 %s 行）", wrote)
        # **一条都没写就不要盖时间戳**：盖了会按「距上次 ≥7 天」把重试推到下周，
        # 而失败（取数空、账号没配、上游改结构）通常不会抛异常——0.2.33 上线时
        # 就是这样：写入 0 行、时间戳照样落下，之后一周都不会再试一次。
        # 不盖的话每次启动都会重试，日志里也看得出来。
        if not failed:
            # **盖戳本身也是写库**，必须和回调的写库串行（快照线程在用同一个 conn）
            with write_lock, conn:
                conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value)"
                    " VALUES ('refresh_actions.last', ?)", (str(_ymd(today)),))
            out["refresh_actions"] = True
        else:
            log.warning("除权/停牌刷新取数失败（除权=%s，停牌=%s），不盖时间戳（下次启动重试）",
                        wrote, susp)
    return out


def maintenance_on(conn, clock=None) -> bool:
    """维护模式是否生效（**带 TTL**，判定统一在 `core/maintenance.py`）。

    v0.2.209：原来只看 `flag == '1'`，置位后忘清就是无限期静默；现在没有
    `until` 的老标记会被补一个 6 小时 TTL，到期自动恢复告警。
    """
    from core.maintenance import is_on
    if clock is None:
        from core.clock import SystemClock
        clock = SystemClock()
    return is_on(conn, clock)


def _warn_if_placeholder_config(cfg) -> None:  # pragma: no cover - 进程入口
    """占位域名/默认口令要在启动时喊出来，别让用户以为「跑起来了」。

    `public_host: stock.example.com` 出厂占位时，`api/routes.py` 的同源校验
    （`Origin == https://{public_host}`）会拒绝所有写操作——而健康检查、选盘、推送
    都正常，用户只会看到「网页按钮点了没反应」。同理 `SS_WEB_PASS` 未配置时网页不鉴权，
    公网部署等于裸奔。
    """
    from core.config import is_placeholder_host

    host = getattr(getattr(cfg, "notify", None), "public_host", None)
    if is_placeholder_host(host):
        log.warning("public_host 仍是占位值 %s：同源校验会拒绝所有写操作"
                    "（网页按钮点了没反应）。改 config/notify.yaml 与 deploy/ntfy/server.yml",
                    host)
    # **口令只在 api 侧检查**：`web.env` 按 compose 只挂给 api（agent/jobs 不对外），
    # jobs 里永远读不到 SS_WEB_PASS，在这里查只会产生一条恒真的误报告警。

    # westock 登录态是**单文件 bind mount**：宿主机上文件不存在时 docker 会建一个
    # 同名**目录**顶替，之后脚本写它直接 EISDIR。这个坑只在别人机器上出现
    # （作者本机文件早就有），所以必须在启动时明确说出来，而不是让人去翻容器日志。
    for path in ("/host-config/wb_client.json", "/host-config/wb_session.json"):
        p = Path(path)
        if p.exists() and p.is_dir():
            log.error("%s 是**目录**而不是文件：单文件 bind mount 在宿主机对应路径"
                        "不存在时会建空目录顶替。处理：在宿主机删掉该目录后 "
                        "`touch` 同名文件（见 README 快速开始第 1 步）", path)
        elif not p.exists():
            log.warning("%s 不存在：westock 续期会要求重新扫码（扫码需要人工）", path)


def _setup_logging() -> None:
    """把 INFO 日志打到 stdout。

    **不加这一步，生产容器 `docker logs` 是空的**：全仓只有 `getLogger()`，
    没有 `basicConfig`，根 logger 无 handler 且默认级别 WARNING，
    INFO（抓取限速、EOD 结果、回合决策）全部被丢弃，故障时只能翻数据库。
    """
    import logging
    import sys

    logging.basicConfig(
        stream=sys.stdout, level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)
    # **APScheduler 每秒一条 INFO 会把有用日志淹掉**（实测 1 秒 2 行）：
    # 调到 WARNING，只在真出错时出声。
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    # **httpx 的 INFO 会把每个请求的完整 URL 打出来**（含几百个股票代码），
    # 实测一份 20 分钟的日志几乎全是这种行，`docker logs` 没法用。
    # 只在真出错（4xx/5xx 的 warning/error 由业务层记）时出声。
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _warn_if_llm_config(cfg) -> None:
    """**LLM 没配好别等到第一次调模型才炸**（v0.2.170）。"""
    from core.config import llm_config_problems

    for why in llm_config_problems(cfg):
        log.warning("LLM 配置：%s", why)


def _warn_if_calendar_stale() -> None:
    """**内置交易日历过期不报错、只静默跑错**（v0.2.170）。

    `is_trading_day()` 判据是「周一至周五 且 不在 `builtin_holidays` 里」，
    而表只填到 2027 年。2028 年起，元旦/春节这些**落在工作日的假**会被当成
    正常交易日：开盘扫描、EOD、agent 回合全部照跑，推出来的是空转，
    日志里一个字都不提。启动时吼一声，别让它悄悄发生。
    """
    from core.clock import calendar_stale_reason

    reason = calendar_stale_reason(SystemClock().now())
    if reason:
        logging.getLogger("jobs").warning("交易日历：%s", reason)


class _DeferredLock:
    """**延迟绑定**的锁转发器：`with` 时才去取真正的锁。

    记账钩子在 `Http` 构造时就要给定，而 `SnapshotLoops`（锁的持有者）
    在那之后才创建。传 `None` 会让记账绕过锁——生产已经因此丢过一整轮
    `members` 记账。这个转发器在锁还没就绪时退化成"不加锁"，
    就绪后与直接传锁完全等价。
    """

    def __init__(self, box: list):
        self._box = box

    def __enter__(self):
        lock = self._box[0] if self._box else None
        self._lock = lock
        if lock is not None:
            lock.acquire()
        else:
            # **无锁退化必须出声**（v0.2.189，codex 评审）：仓库的硬约定是
            # "共享连接的所有访问都串行"。锁还没绑定时静默地不加锁，
            # 就等于让记账绕过约定——正是它要修的那个问题。
            # 这段时间只覆盖 `SnapshotLoops` 创建到 `_lock_box` 回填之间，
            # 但"短暂违规"和"没违规"必须在日志里分得开。
            log.warning("记账锁尚未绑定，本次记账无锁执行（应只在启动瞬间发生）")
        return self

    def __exit__(self, *exc):
        lock = getattr(self, "_lock", None)
        if lock is not None:
            lock.release()
        return False


def main() -> int:                                  # pragma: no cover - 进程入口
    from core.config import load_config
    from core.db import connect, migrate
    from core.datasource.registry import SourceRegistry
    from core.datasource.sina import SinaSource
    from core.datasource.tencent import TencentSource
    from core.http import Http, RateLimiter
    from core.intraday.detector import EventDetector

    _setup_logging()
    _install_stack_dump()
    cfg = load_config(Path("config"))
    _warn_if_placeholder_config(cfg)
    _warn_if_llm_config(cfg)
    _warn_if_calendar_stale()
    conn = connect()
    migrate(conn)
    clock = SystemClock()
    from jobs.snapshot import make_recorder

    # 唯一出口带记账钩子：eod / members / backfill / auction 的 scope 才不会再恒为 0
    #
    # **锁要延迟绑定**：`loops` 在 `http` 之后才创建，而记账必须与其它共享连接访问
    # 走同一把锁（否则这条 INSERT 会搭上别的线程的半条事务，回滚时一起消失——
    # 生产 2026-11-30 08:50 的 members 记账就是这么全丢的）。
    # 用一个转发器拿到"稍后才存在的锁"，`SnapshotLoops` 建好后填进去。
    _lock_box: list = []

    http = Http({"tencent": RateLimiter(0.3), "sina": RateLimiter(0.3)},
                on_request=make_recorder(conn, clock, lock=_DeferredLock(_lock_box)))
    reg = SourceRegistry(TencentSource(http), SinaSource(http))

    def _alert_locked(loops_obj, disp, kind, text, level="P0"):
        """持写锁发告警——和本文件其它 alert 调用点保持同一约定。

        `_write_lock()` 是 `make_scheduler` 里的局部函数，这里用不到；
        直接取 `loops_obj.lock`（就是 `tick.lock`，两种写法等价）。
        """
        with loops_obj.lock:
            return disp.alert(kind, text, level)

    detector = EventDetector(conn, clock, cfg)
    detector.seed_today()
    dispatcher = _make_dispatcher(conn, cfg, clock)
    tick = IntradayTick(cfg, conn, detector, dispatcher, clock)
    loops = SnapshotLoops(
        cfg, reg, conn, clock,
        on_pool=tick.on_pool, on_sector=tick.on_sector,
        # 不接这行，「数据源连续失败 60 秒发 P0」永远不触发（告警只写在纸面上）
        #
        # **必须和其它 alert 调用点一样持写锁**（v0.2.208，审查发现）：
        # 这是全文件唯一一个不持锁就写 `push_log` 的调用点。快照线程抛错时
        # 从这里进 `dispatcher.alert()`，而它内部第一步就是 `BEGIN IMMEDIATE`；
        # 此刻别的线程（tick / 心跳）很可能正握着未提交事务（两者共用同一个 conn），
        # 于是抛 `cannot start a transaction within a transaction`——
        # 「上游连续失败 60 秒」这条 P0 告警**一条都发不出去**，异常还会继续冒到
        # `_run_scope` 的 except 再撞一次，快照线程就可能直接退出。
        #
        # `loops` 在下一行才赋值：lambda 取的是闭包，调用时才解析，安全。
        on_alert=lambda kind, text, level="P0": _alert_locked(
            loops, dispatcher, kind, text, level),
        lock=tick.lock)

    # 锁就绪后交给记账钩子（上面那个转发器从此指向真锁）
    _lock_box[:] = [loops.lock]

    # 09:00 自选股导入读的是 `/state/westock.env`（D13 的可写挂载）
    _westock = _make_westock()
    # **hooks 必须在 make_scheduler 之前建**（v0.2.196）：调度器里要挂一个
    # 每日滚动刷新的 job，而以前只有 `startup_recovery` 拿得到这两个回调。
    # 后果是生产实测 `refresh_actions.last` 停在 20261117——除权数据 15 天没刷新，
    # 而"只在启动时推进、每次只推进 40 只"意味着全市场需要约 140 次重启才滚完一圈。
    sched, state = make_scheduler(cfg, conn, clock, loops=loops, tick=tick,
                                    dispatcher=dispatcher, reg=reg, mcp=_westock)
    # `startup_recovery` **自己管理锁**：它先 `loops.start()` 拉起快照线程，
    # 之后凡写共享连接的动作（marker、除权/停牌回调）都在 `loops.lock` 内；
    # 只有 EOD 补跑例外——它用独立连接，事务与共享连接隔离。
    # 早先这里写过「调度器没起来就没有并发写者」，那是错的——漏了 `loops.start()`
    # 拉起的快照线程（Codex 用 LockSpy 观测到 lock_enters=0 且线程已启动）。
    # **心跳线程必须在启动恢复之前起**：`startup_recovery` 可能要拉几分钟的
    # 除权数据（滚动刷新），而容器 healthcheck 判的是「/tmp/jobs_healthy 2 分钟内
    # 被 touch 过」、`start_period` 只有 300 秒。放在恢复之后会导致容器在恢复
    # 期间被判 unhealthy（实测 Up 13 分钟 unhealthy，FailingStreak=9）。
    threading.Thread(target=_touch_loop, args=(state,), daemon=True).start()

    refine_actions, refine_susp = make_refresh_hooks(_westock, cfg, conn, clock)
    startup_recovery(cfg, conn, clock, reg=reg, tick=tick, dispatcher=dispatcher, loops=loops,
                        refresh_actions=refine_actions, refresh_suspensions=refine_susp)
    # **必须在 startup_recovery 之后再算一次**：它可能耗时数十分钟，
    # 而补跑任务的 run_date 是在 make_scheduler 里基于那时的 now 算的。
    state["arm_startup_renew"]()

    def _graceful(*_):
        sched.shutdown(wait=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)

    sched.start()                                   # 阻塞主线程直到进程被杀
    return 0


def _make_dispatcher(conn, cfg, clock):
    """真实派发层：token 只从 env `NTFY_TOKEN` 读（密钥不进 yaml）。"""
    import os

    from notify.dispatcher import Dispatcher
    from notify.ntfy import NtfyClient

    ntfy = NtfyClient(cfg.notify.ntfy_url, cfg.notify.topic, os.environ.get("NTFY_TOKEN"))
    return Dispatcher(conn, ntfy, cfg, clock)


def _make_westock():                                   # pragma: no cover - 进程入口
    """`/state/westock.env` 是可写挂载点（D13）；token 缺失时整个封装降级、不抛。"""
    from mcp.westock import WestockMcp

    return WestockMcp(env_path=Path("/state/westock.env"))


def make_refresh_hooks(mcp, cfg, conn, clock=None):
    """返回 `(refresh_actions, refresh_suspensions)`；客户端不支持时返回 `(None, None)`。

    **这两个刷新从来没有真正跑过**：`startup_recovery` 有「键缺失或距上次 ≥7 天就补跑」
    的分支，但 `main()` 一直没把回调传进去（参数默认 None）。生产库的证据：
    `corporate_actions` 27 行**全部**是 `snapshot_implied`（快照反推），
    `suspension_calendar` 0 行，`refresh_actions.last` 从未写入。
    而 `jobs/eod.py::refresh_actions` 需要的 `westock.batch_dividend()` /
    `westock.suspension()` 在 `mcp/westock.py::WestockMcp` 上**并不存在**
    （测试用的是 `FakeWestockCli`，那个 CLI 客户端没实现）。

    现在 `WestockMcp` 已实现 `batch_dividend()` / `suspension()`（真实数据源是
    MCP 的 `data_dividend` / `data_suspension`），所以正常路径会返回真回调。
    能力缺失时仍然返回 `(None, None)` 并打 warning——**不假装接上了**。
    """
    missing = [m for m in ("batch_dividend", "suspension") if not hasattr(mcp, m)]
    if missing:
        log.warning("除权/停牌周刷新未接线：westock 客户端缺少 %s；"
                    "`corporate_actions` 只会来自快照反推、`suspension_calendar` 会一直是空表",
                    "、".join(missing))
        return None, None

    from jobs.eod import (
        ACTIONS_MAX_REQUESTS,
        actions_cursor,
        advance_actions_cursor,
        store_suspensions,
    )

    all_codes = [r[0] for r in conn.execute("SELECT code FROM stock_meta ORDER BY code")]

    def _actions(lock=None, now=None):
        # **`now` 不能留空**：游标绕圈完成时的"完成戳"必须与调度/回放用同一个时钟。
        # 原来加了个没人传的可选参，结果这个键在生产里永远不更新（评审指出）。
        if now is None and clock is not None:
            now = clock.now()
        """取一段、写库、前移游标。

        `lock` 给定时**取数在锁外、写库在锁内**：取数要发 4 个请求还带退避，
        放进写锁里会把每秒的 tick 堵住（`test_members_job_does_not_fetch_inside_the_lock`
        记录过这类故障）。
        """
        from contextlib import nullcontext

        from jobs.eod import fetch_actions, store_actions

        # 一轮只拉游标之后的一小段（上游限频决定了一次拉不完），下一轮接着走
        tail = actions_cursor(conn, all_codes)
        batch = tail[: ACTIONS_MAX_REQUESTS * 10]
        actions, done, answered = fetch_actions(
            mcp, batch, max_requests=ACTIONS_MAX_REQUESTS)
        if actions is None:
            # **整批都没拿到响应**（上游故障/限频）：游标原地不动才是对的——
            # 一个字节都没收到时，"前移"等于把没确认的票静默跳过。
            # 这里**不做"绕回"**（v0.2.198 评审后改）：能走到这里说明上游整体无响应，
            # 那是瞬时故障，正确反应是原地等；绕回会丢掉已推进的位置，
            # 一整圈 140 轮 × 4 请求 ≈ 560 次请求白花，占当日预算的 1/5。
            # 真正的死锁是"答了空"那条路径，已由 `answered` 覆盖集解决。
            return None                      # 报失败，调用方按天去重告警
        # **只把"确实收到响应"的代码算作已处理**（v0.2.198，评审指出）：
        # `answered` 由 `batch_dividend` 按**分块**给出——某个 chunk 回包了就把它
        # 请求过的票整块算进来（空包也是答案），而**完全没回包的 chunk 一个都不算**。
        # 原来用 `done if done else set(batch)` 兜底，会把"整块没响应"的票也前移，
        # 那正是旧注释要防的静默跳过——修死锁不能靠猜。
        with (lock if lock is not None else nullcontext()):
            written = store_actions(conn, actions)
            advance_actions_cursor(conn, all_codes, set(answered) or done,
                                    start=batch[0] if batch else None,
                                    now=now)
        return written

    def _suspensions(lock=None):
        """取数在锁外、写库在锁内（与 `_actions` 同一套理由）。"""
        from contextlib import nullcontext

        from jobs.eod import fetch_suspensions

        rows = fetch_suspensions(mcp)
        if rows is None:
            return None
        from core.clock import TradingCalendar

        # **必须传交易日历**：`suspension()` 给的是复牌日，而 `end_date` 的契约是
        # 「最后一个停牌日」。不传 cal 就会退化成"复牌日 - 1 天"的自然日近似，
        # 周一复牌会落成周日，`resume_dates()` 的 `end_date == 上一交易日`
        # 永远对不上，`resume_cooldown` 迟一天（节后首日迟得更多）。
        cal = TradingCalendar(conn)
        with (lock if lock is not None else nullcontext()):
            return store_suspensions(conn, rows, cal=cal, codes=all_codes)

    return _actions, _suspensions


#: 启动宽限：`startup_recovery` 实测最长 13 分钟（要拉除权数据），
#: 而 healthcheck 的 `start_period` 只有 300 秒。这段时间里 tick 可能还没跑，
#: 无条件 touch，避免把"正在恢复"误判成"挂了"。
BOOT_GRACE_S = 900
#: EOD 定时任务的触发时刻（`eod_job` 的 cron 是 15:05），HH:MM。
#: 启动补跑的时间门必须与它对齐：只对齐"收盘+缓冲"会在两者之间的空档
#: 用盘中快照跑完 EOD（2026-11-30 修的 P0）。
#: 存成字符串是为了用 `_minutes()` 比较 —— 这里 `time` 已被 `import time`
#: 占住（模块名），`time(15,5)` 会炸。
_EOD_CRON_HM = "15:05"

#: 超过这个秒数没有 tick，就认为调度已经停了。
TICK_STALE_S = 120
#: 进程启动时刻（模块级，import 时定一次）。
_BOOT_AT = time.time()


def _touch_loop(state) -> None:                     # pragma: no cover
    """健康心跳：**只有在调度真的在跑时才更新**（2026-11-29，P1）。

    原先无条件每 30 秒 `touch` 一次。那个文件是容器 healthcheck 的唯一判据：

        test -n "$$(find /tmp/jobs_healthy -mmin -2 2>/dev/null)"

    于是启动恢复卡死、调度器停了、数据库写不进去 —— 容器**一直是 healthy**。
    健康检查检查的是"这个线程还活着"，而那个线程活着的唯一意义就是
    告诉 Docker 它活着：**体检本身在骗人，比没有体检更糟**，
    因为它会让人相信已经在监控了。

    改为看 `tick_last_epoch`（调度器每秒 tick 时写入）：
    超过 `TICK_STALE_S` 没动就不再更新心跳文件，healthcheck 会在 2 分钟后
    判 unhealthy。

    注意 Docker 的 `restart: unless-stopped` **不会**因为 unhealthy 重启容器，
    所以这里只是让状态"可见"，不负责"自愈"。要自愈得另加看门狗 ——
    但先让故障能被看见，是更靠前的一步。
    """
    while True:
        if heartbeat_is_fresh(state):
            Path("/tmp/jobs_healthy").touch()
        time.sleep(30)


def heartbeat_is_fresh(state, now: float | None = None) -> bool:
    """本次是否该更新健康文件。抽成函数是为了能直接测判据
    （`_touch_loop` 是死循环，测不了）。

    · 启动宽限内：无条件真（`startup_recovery` 合法耗时，别误判成挂了）
    · 之后：必须 `tick_last_epoch` 在 `TICK_STALE_S` 内 —— 调度停了就不碰，
      healthcheck 自然在 2 分钟后判 unhealthy
    """
    t = time.time() if now is None else now
    if t - _BOOT_AT < BOOT_GRACE_S:
        return True
    last = state.get("tick_last_epoch")
    return isinstance(last, (int, float)) and (t - last) < TICK_STALE_S


def _in_session(now: datetime) -> bool:
    hm = now.strftime("%H:%M")
    return "09:15" <= hm <= "15:05"


def _ymd(d) -> int:
    return int(d.strftime("%Y%m%d")) if hasattr(d, "strftime") else int(d)


def _days_between(a: int, b: int) -> int:
    """两个 YYYYMMDD 之间的**自然日**差（不是整数差）。"""
    return (datetime.strptime(str(a), "%Y%m%d") - datetime.strptime(str(b), "%Y%m%d")).days


class _DayClock:
    """把补跑钉在某个交易日：`run_eod` 只接受 `Clock`，且只看 `today()`。"""

    def __init__(self, clock, day: int):
        self._clock = clock
        self._day = day

    def today(self) -> int:
        return self._day

    def now(self) -> datetime:
        return datetime.strptime(str(self._day), "%Y%m%d").replace(
            hour=15, minute=30, tzinfo=self._clock.now().tzinfo)


def _cached_quotes(conn, scope: str) -> dict:
    """从 `snapshot_cache` 读出该 scope 的报价（`Quote` 的属性形状）。"""
    row = conn.execute("SELECT payload FROM snapshot_cache WHERE scope = ?", (scope,)).fetchone()
    if not row:
        return {}
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    out = {}
    for item in payload.get("rows") or []:
        ts = item.get("ts")
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts)
            except ValueError:
                ts = None
        code = item.get("code")
        if not code:
            continue
        out[code] = SimpleNamespace(
            code=code, name=item.get("name"), price=item.get("price"),
            prev_close=item.get("prev_close"), volume=item.get("volume"),
            amount=item.get("amount"), ts=ts)
    return out


def _auction_baselines(conn, today: int, cfg) -> dict[str, list[float]]:
    """每只票最近 N 个交易日的竞价量（股），供 `eval_auction` 算量能异动。

    **0 不算一个观测**：0 量的日子要么当天没撮合到，要么是采集时缓存还没撮合
    （v0.2.260 之前的常态——实测 12-11 ~ 12-18 有 5 天全市场都是 0）。把 0 算进
    均量会把基线压到真值的零头，下一天只要有真值就整片误报 `auction_vol`
    （12-15 / 12-16 两天各 1200+ 条）。凑不满 `baseline_days` 个真实观测时
    `eval_auction` 自己会跳过量能判定，这是它原本的行为，不是新加的静默。
    """
    days = int(cfg.strategy.intraday.auction.baseline_days)
    out: dict[str, list[float]] = {}
    for code, vol in conn.execute(
            "SELECT code, auction_vol FROM auction_daily WHERE trade_date < ? "
            "ORDER BY trade_date DESC", (today,)):
        if vol is None or float(vol) <= 0:
            continue
        values = out.setdefault(code, [])
        if len(values) < days:
            values.append(float(vol))
    return out


def _last_eod_date(conn) -> int | None:
    rows = [str(r[0]) for r in conn.execute("SELECT name FROM job_state WHERE name LIKE 'eod.%'")]
    days = [int(r.split(".", 1)[1]) for r in rows if r.split(".", 1)[1].isdigit()]
    return max(days) if days else None


def _json_load(raw) -> dict:
    """心跳 detail 的读侧；坏 JSON 视为空（旧版本行没有该键）。"""
    if not raw:
        return {}
    try:
        return json.loads(raw) or {}
    except ValueError:
        return {}


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":                           # pragma: no cover
    sys.exit(main())
