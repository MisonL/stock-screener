"""agent 主进程：交易时段内的四类唤醒（计划 Task 11）。

**record 只由主循环调用**：`asyncio.wait_for` 取消后 `run_turn` 里走不到写日志，
超时回合会零日志、事件永远滞留 `escalated`。

四种唤醒必须都入队——事件 / 心跳 / 闹钟 / 开盘简报第二段。缺一种就永久静默
（尤其是 `open`：没有它，开盘简报永远只有第一段）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import closing
from datetime import datetime, timedelta

from agent.attention import AttentionLayer
from agent.heartbeat import Heartbeat
from agent.journal import record as journal_record
from agent.loop import (BUDGET_EXHAUSTED_WHY, BUDGET_TOO_LARGE_WHY,
                        MIN_TURN_EST_IN, QUOTA_EXHAUSTED_WHY, ROUNDS_EXHAUSTED_WHY,
                     _max_out,
                        Deps, Trigger, render_trigger, run_with_deadline)
from agent.schedule import (after_alarm, due_alarms, next_heartbeat, release_alarm, review_room,
                            schedule_alarm, schedule_day, set_fired_turn)
from core.clock import SH, SystemClock, TradingCalendar
from notify.policy import channel_b_morning_cap, channel_b_window_cap

SLEEP_OUT_OF_SESSION_S = 60
LOOP_EVERY_S = 2
#: **上游额度用尽后的暂停时长（秒）**（v0.2.259）。
#:
#: 上游中转站的免费额度是「每天（北京时区）最多 N 积分」，用尽后返回 429 并写明
#: 重置时刻——**重试到天荒地老也等不到恢复**。生产实测 2026-12-17 / 12-18 上午
#: 09:20-09:47：连续 23 个回合死在同一个 429 上（单次 attempt 24~285 秒），
#: 开盘段整个被卡住 27 分钟，7 条事件直到收盘都没处理（`gave_up`）。
#:
#: 暂停期间**不调模型**：事件保持 `new`（不会被标成 escalated 后回收成 gave_up），
#: 闹钟不认领、开盘回合不消耗尝试次数，循环本身照常跑（家务、收盘清扫、
#: 告警都还在）。5 分钟探一次：额度恢复后立刻恢复工作，额度没恢复也只是
#: 多等 5 分钟——比开盘段被卡死 27 分钟好得多。
QUOTA_PAUSE_S = 300
# **回合预算：轮数是主界，deadline 是可选的业务上限（`0` = 不设）。**
#
# 默认不设业务上限是一次生产故障换来的：上游网关排队时段**每轮要 23–31 秒**，
# 任何固定的 deadline 迟早会被正常回合超过去，然后整天的回合全部报废
# （实盘：一天 21/21 个回合 timeout）。
#
# 但 `0` **不等于完全没有上限**：`agent/loop.py` 会给一个兜底的
# `SAFETY_DEADLINE_S`（10 分钟），只有"上游彻底不回包"才会撞上。
# 那个值刻意小于 watchdog 的判死阈值（15 分钟），让回合自己收尾记 `timeout`，
# 而不是被外部判定成"进程卡死"。
#
# 要收紧时长时把这里改成正数；一条铁律不变：**若设了单次调用上限，
# deadline 必须 ≥ 该上限 × 2**——一个回合至少要两次 LLM 调用
# （先决定查什么、拿到工具结果后再出决策）。
# 下面两组是**兜底默认值**（配置文件缺键时用）。真正生效的值从
# `config/agent.yaml` 的 `event` / `heartbeat_turn` 读（见 `_turn_budget`）——
# 否则"改成可配置参数"就是空话：改 YAML 不会改变运行时行为。
EVENT_ROUNDS_BUDGET, EVENT_DEADLINE_S = 3, 0
OTHER_ROUNDS_BUDGET, OTHER_DEADLINE_S = 6, 0
#: 一组多事件回合可额外补几轮（v0.2.247）。
#: 实测 2026-12-17：事件回合 117 个里 43 个 `timeout`（37%），跑到 `rounds=3` 的有
#: 78 个——3 轮只够查两三次数据，弱信号合批后一组可能有 5 条事件（要查 5 只票），
#: 回合必然「轮数用尽」：白烧三轮 LLM，事件最后 `gave_up`（当天 38 条自选股事件
#: 从未送达）。按事件数补轮数，同时设上限，防止一组几十条把额度烧穿。
EVENT_EXTRA_ROUNDS_MAX = 3


def event_rounds(base: int, n_events: int) -> int:
    """事件回合的轮数上限：`base + min(EVENT_EXTRA_ROUNDS_MAX, 事件数 − 1)`。"""
    try:
        n = max(1, int(n_events or 1))
    except (TypeError, ValueError):
        n = 1
    try:
        b = int(base)
    except (TypeError, ValueError):
        b = EVENT_ROUNDS_BUDGET
    if b <= 0:
        b = EVENT_ROUNDS_BUDGET
    return b + min(EVENT_EXTRA_ROUNDS_MAX, n - 1)

ESCALATED_RECYCLE_MIN = 30
CONFIRM_EXPIRE_H = 24
#: 作废扫描的最小间隔（秒）。每轮 `_once()`（2 秒）都扫一次没必要，
#: 但也不能像原来那样"一天只扫一次"——那样同日积压扫不到。
ALARM_SWEEP_EVERY_S = 60
#: 单轮 `_once()` 最多跑几个闹钟回合。宕机后积压十几条同时到期时，
#: 一口气串行跑完会连着烧掉上百轮 LLM；每轮限 2 条，积压照样被消化。
ALARM_MAX_PER_ONCE = 2
#: 闹钟最多允许迟到多少分钟（v0.2.255）。
#:
#: 生产实测（56 条已触发的闹钟）：中位迟到 **202 分钟**，`> 60 分钟` 的 35 条
#: 吃掉 1,600,001 输入 token——占全部闹钟回合 token 的 70%。成因不是宕机，是
#: 通道 B 的额度闸门：上午 8 条名额 09:35 用满后闹钟一律不认领（"额度一满必被
#: 丢弃，跑了也是浪费"），到 13:00 / 14:00 窗口重开才放行，于是「开盘 6 分钟后
#: 看…」这种问题在下午 2 点被回答，用的还是下午的数据。
#:
#: 120 分钟这个界线是照着两个**必须保住**的场景取的（见
#: `test_sweep_keeps_todays_alarms_even_if_late`，v0.2.90）：进程 10:30 才拉起、
#: 09:20 的回访迟到 70 分钟；盘中短暂重启、09:30 的回访 10:40 恢复迟到 70 分钟。
#: 两类都远小于 120；而额度闸门积压的实测分布 p50 就是 202 分钟。
#:
#: **不认领、不取消**：迟到超过这个线只是本轮不跑，闹钟留在 `pending`，
#: 15:05 收盘清扫的 `_answer_missed_alarms` 会用真实收盘数据把它们答一遍
#: （它只查 `status='pending'`），用户照样收到回访结论，只是不再拿下午的数据
#: 去回答开盘的问题，也不再为它烧一整个回合。
ALARM_MAX_LATE_MIN = 120
OPEN_TURN_AT = (9, 26)
#: 开盘回合每天最多试几次（防"日志写不出来 → 每 2 秒重跑一次"）
OPEN_TURN_MAX_ATTEMPTS = 3
SHADOW_WHY = "只记录不升级"
HEARTBEAT_SERVICE_DEFAULT = "agent"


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


def shadow_enabled(cfg) -> bool:
    """本次进程是否处于影子模式（spec §10：上线头两周「只记录不升级」）。

    **缺省按 True**：配置里漏了 `agent.attention.shadow_mode` 时安全方向是「不发」——
    宁可少说两句，也不能在观测期让手机响起来。与 `attention.py` 的判定同一口径。
    """
    attention = getattr(getattr(cfg, "agent", None), "attention", None)
    return getattr(attention, "shadow_mode", True) is not False


#: 预算配速的默认值。**必须与 `core/config.py::_EMPTY_AGENT` 一致**：
#: `agent.yaml` 是站点保留文件，旧站点没有这个键，读取方用 getattr 兜底。
PACE_TOLERANCE_DEFAULT = 0.15
#: 开盘后的"免配速"地板：刚开盘允许先把开场的事情做完，不能因为它还没花时间就禁言。
PACE_FLOOR_DEFAULT = 0.35

#: 预算耗尽通知的**发送失败退避**（秒）。
#:
#: `budget_exhausted` 分支挂在 2 秒一轮的 `_once()` 上：发送失败时不退避，
#: 就是每 2 秒撞一次 ntfy（一次阻塞 10 秒），通知通道本身会被拖垮。
BUDGET_NOTICE_RETRY_S = 300

#: 交易时段（分钟数合计 260）：09:15–11:30 与 13:00–15:05。
_SESSIONS = ((9 * 60 + 15, 11 * 60 + 30), (13 * 60, 15 * 60 + 5))


def session_elapsed_fraction(now) -> float:
    """交易时段已过去的比例（0~1）。

    **只看这两段窗口**：盘前算 0、盘后算 1。用 `now` 的上海时区时刻，
    不依赖 `clock.today()`，所以纯函数、易测。
    """
    hm = now.hour * 60 + now.minute
    total = sum(b - a for a, b in _SESSIONS)
    done = 0
    for start, end in _SESSIONS:
        if hm >= end:
            done += end - start
        elif hm > start:
            done += hm - start
    return max(0.0, min(1.0, done / total))


def heartbeat_service() -> str:
    """心跳服务名：`HEARTBEAT_SERVICE` 覆盖，缺省 `agent`（RUNBOOK §11 演练用）。"""
    return (os.environ.get("HEARTBEAT_SERVICE") or "").strip() or HEARTBEAT_SERVICE_DEFAULT
def in_session(now: datetime) -> bool:
    """盘中时段。**午休（11:30–13:00）不算**：11:30–13:00 与 15:05 后都休眠到下一个
    时段起点，否则午休期间每 2 秒白跑一次主循环（每轮都要查库、判闹钟、判开盘回合）。"""
    hm = now.astimezone(SH).strftime("%H:%M")
    if "11:30" <= hm < "13:00":
        return False
    return "09:15" <= hm <= "15:05"


def should_wake(conn, now: datetime) -> bool:
    """今天该不该醒。用 `is_trading_day`，不是 `contains`——当日 bar 15:05 才 append。"""
    if not in_session(now):
        return False
    try:
        return TradingCalendar(conn).is_trading_day(int(now.astimezone(SH).strftime("%Y%m%d")))
    except (LookupError, ValueError):
        return False


def _give_up_decision(reason: str, n: int, dropped_events: int = 0):
    """放弃回访的合并通知正文。"""
    from agent.decision import TurnDecision

    if reason == "额度不足":
        tail = "今天额度用完了，这些回访不会补跑——需要的话明天开盘重新安排。"
        if dropped_events > 0:
            # **事件被静默丢弃必须说出来**（Codex 实测）：跳过 poll 之后事件保持
            # `new`，下一交易日由 housekeeping 标 `expired`。不会有永久残留，
            # 但用户完全看不到这些盘中信号被丢了。
            tail += f"另外有 {dropped_events} 条盘中信号因额度不足没有处理。"
    else:
        tail = "模型在轮数上限内没得出结论，重试也会同样用尽，所以没再跑。"
    return TurnDecision(
        kind="speak", speak=True, level="P2",
        body=f"有 {n} 条回访被放弃（{reason}）。{tail}")


def _first_target(trigger):
    """事件回合的标的：拿组内第一个带 target 的事件。"""
    for ev in getattr(trigger, "events", None) or []:
        if getattr(ev, "target", None):
            return ev.target
    return None


def _default_market(conn, cfg) -> str:
    row = conn.execute(
        "SELECT market FROM event_log ORDER BY id DESC LIMIT 1").fetchone()
    if row and row[0]:
        return row[0]
    enabled = cfg.enabled_markets()
    return enabled[0] if enabled else "cn_main"


def _turn_budget(cfg, section: str, rounds_default: int, deadline_default: float
                 ) -> tuple[int, float]:
    """从 `config/agent.yaml` 读一组回合预算：`(rounds, deadline_s)`。

    **必须真读配置**：这两段以前是死配置（`core/config.py` 只做校验），
    写死在 `agent/main.py` 的常量里——运维改 YAML 完全不会有任何效果，
    而故障排查时第一反应恰恰是去查 YAML。

    缺键/非法值一律回落到兜底默认，不让一个笔误把 agent 挡在启动之外。
    """
    try:
        block = getattr(getattr(cfg, "agent", None), section)
    except (AttributeError, TypeError):
        return rounds_default, deadline_default
    rounds = getattr(block, "rounds", None)
    deadline = getattr(block, "deadline_s", None)
    try:
        rounds = int(rounds) if rounds is not None else rounds_default
    except (TypeError, ValueError):
        rounds = rounds_default
    try:
        deadline = float(deadline) if deadline is not None else deadline_default
    except (TypeError, ValueError):
        deadline = deadline_default
    # 轮数必须为正：0 轮等于"永不开口"，让它回落到默认
    if rounds <= 0:
        rounds = rounds_default
    # deadline < 0 无意义（0 合法 = 不设业务上限），负数当笔误
    if deadline < 0:
        deadline = deadline_default
    return rounds, deadline


class AgentMain:
    #: 通道 B 已满时的计数**最多每 60 秒落库一次**（v0.2.213）。
    #:
    #: 闹钟是 2 秒轮询：额度满时每轮都会调 `_record_cap_skip`。原来每次都
    #: 单独 UPSERT + commit，实测 **2.31 ms/次**，全天约 10800 次 = **25 秒**
    #: 的共享写锁时间，外加一万个事务。2026-12-07 实测没撞锁，但这是纯浪费：
    #: 这个计数唯一的消费者只需要"被挡过"和粗粒度次数，不需要 2 秒精度。
    CAP_FLUSH_S = 60
    #: 攒够这么多次也立刻落库（不必等 60 秒）：保证"被挡过"这件事在
    #: 连续被挡时也能尽快反映到库，同时把写入量从"每次一条"降到"每 20 条一条"。
    #:
    #: 代价是**计数不再逐次精确**（最多 19 次还在内存里没落库）。这是有意的：
    #: 这个键唯一的消费者是回访文案里的"被额度挡住"，它只需要"被挡过"和
    #: 量级，不需要 2 秒精度。首调用仍立即写一次，所以"是否被挡"永远马上可见。
    CAP_FLUSH_COUNT = 20
    #: 收盘清扫失败后的重试间隔（秒）。`_once()` 是 2 秒一轮，15:00 日线还没
    #: 落库时原来每轮都重查、重拼正文、重试推送；退避到 60 秒足够等到 EOD
    #: （15:05），也不会让"数据一直没到"变成静默（v0.2.227，评审 P2）。
    CLOSE_RETRY_S = 60

    def __init__(self, deps, clock=None):
        self.deps = deps
        # 攒够或超时再落库（key -> 待写增量 / 上次落库时刻）
        self._cap_buf: dict[str, int] = {}
        self._cap_last: dict[str, datetime] = {}
        self.clock = clock or SystemClock()
        self.attention = AttentionLayer(deps.conn, deps.cfg, self.clock)
        # 进程启动时集中读一次；运行中改 YAML 不会偷偷切换「是否允许花钱/推送」。
        self.shadow_mode = shadow_enabled(deps.cfg)
        # 影子期心跳的留痕水位（= 已经审计过的那个到期时刻）：容器重启后
        # `next_heartbeat_at` 是 None，重新排出的「同一跳」若再记一遍就会重复；
        # 水位取自库里的行，进程重启也幂等。
        row = deps.conn.execute(
            "SELECT context_digest FROM agent_turn WHERE wake_kind = 'heartbeat'"
            " AND decision = 'shadow' ORDER BY id DESC LIMIT 1").fetchone()
        digest = (row[0] or "") if row is not None else ""
        self._shadow_beat_at = (digest.split("due_at=", 1)[1].strip()
                                if "due_at=" in digest else None)
        # 回合预算从配置读一次（运行中改 YAML 不生效，与 shadow_mode 同一口径）
        self.event_rounds, self.event_deadline = _turn_budget(
            deps.cfg, "event", EVENT_ROUNDS_BUDGET, EVENT_DEADLINE_S)
        self.other_rounds, self.other_deadline = _turn_budget(
            deps.cfg, "heartbeat_turn", OTHER_ROUNDS_BUDGET, OTHER_DEADLINE_S)
        self.next_heartbeat_at = None
        # **`budget_exhausted` 不再有任何内存 latch**（v0.2.100，第 7 次假绿）。
        #
        # 原来它是 `_quota_exhausted`（内存）+ 连续失败计数的组合。评审实测：
        # 进程重启后两个都丢，而**每次盘中部署都会重启**——于是重启后第一轮
        # `_once()` 照常 poll 出事件组、每组跑一个回合、各写一行
        # `rounds=0, latency_ms=0, decision=error`（实测 8 行）。
        # v0.2.99 的 poll 门控因此形同虚设。
        #
        # 现在它**完全由数据库推导**（`_budget_exhausted_now()`），
        # 跨进程重启自动重建，不依赖谁记得置位或复位。
        self.budget_exhausted = False
        # 今天被放弃的闹钟数，按原因分开计（各自合并成一条通知，
        # 见 `_flush_give_up`）。**合并的理由**：`channel_b_daily_cap` 只有 15，
        # 逐条推会大面积被压，而被压时 `_audit_cap()` 还会再写一行 `agent_turn`。
        self._budget_cancels = 0
        self._rounds_cancels = 0
        # 心跳节奏：**真实来源是 `config/agent.yaml::heartbeat`**（v0.2.105）。
        # 此前那五个键全仓零读取、真值写死在 `agent/schedule.py`，而数值恰好相等
        # —— 改配置不生效却完全看不出来。`next_heartbeat(now, self._hb)` 用它。
        self._hb = getattr(getattr(deps, "cfg", None), "agent", None)
        self._hb = getattr(self._hb, "heartbeat", None)
        self._last_day = self.clock.today()
        # 上一次扫过期闹钟的时刻（见 `_once()` 里的闹钟循环）
        self._alarm_swept_at = None
        # 今天试过几次开盘回合（见 `_once()` 尾部的次数上限）
        self._open_attempts = 0

    def _trigger(self, wake_kind, *, group=None, events=None, rounds, deadline, alarm_id=None,
                 target=None, note=""):
        market = None
        if group is not None and getattr(group, "market", None):
            market = group.market
        else:
            row = self.deps.conn.execute(
                "SELECT market FROM event_log WHERE trade_date = ? ORDER BY id DESC LIMIT 1",
                (self.clock.today(),)).fetchone()
            market = row[0] if row and row[0] else _default_market(self.deps.conn, self.deps.cfg)
        channel = getattr(group, "channel", None) if group is not None else None
        if target is None:
            ev = next((e for e in (events or []) if getattr(e, "target", None)), None)
            target = getattr(ev, "target", None) if ev is not None else None
        trig = Trigger(wake_kind=wake_kind, group=group,
                       events=list(events or []), channel=channel, market=market,
                       rounds_budget=rounds, deadline_s=deadline, alarm_id=alarm_id)
        # 闹钟唤醒要带回标的与备注，否则「排了闹钟」的回访没有上下文
        trig.target = target
        trig.note = note
        return trig

    async def _run(self, trigger):
        try:
            result = await run_with_deadline(trigger, self.deps)
            # **上游额度用尽 → 进入暂停窗口**（v0.2.259）：这个回合本身已经失败，
            # 但后面 5 分钟内的其它回合不必再撞同一堵墙。事件/闹钟在 `_once` 的
            # 门控里保持 `new`/`pending`，额度恢复后照常处理。
            if str(getattr(result, "why", "") or "").startswith(QUOTA_EXHAUSTED_WHY):
                self._quota_paused_until = self.clock.now() + timedelta(
                    seconds=QUOTA_PAUSE_S)
                logging.getLogger("agent").warning(
                    "上游 LLM 日额度用尽，暂停调用 %d 秒（事件保持 new，闹钟不认领）",
                    QUOTA_PAUSE_S)
        except BaseException:
            # **抛异常时也要把闹钟退回去**。`run_with_deadline` 只把
            # `asyncio.TimeoutError` 转成结果，其它异常（LLM 客户端炸了、
            # 磁盘写满、协程被取消）会直接往上抛——那条路径上 `journal_record`
            # 与 `release_alarm` 都不会执行，而闹钟在 `after_alarm` 里已经被
            # 认领成 `fired` 了，于是这次回访永久丢失，连一行日志都没有。
            if trigger.alarm_id is not None:
                release_alarm(self.deps.conn, trigger.alarm_id, now=self.clock.now())
            raise
        # **记账与回写也必须包在 try 里**（v0.2.177，审查发现）：上面那段只保护了
        # `run_with_deadline`，而 `journal_record` 写两张表、`set_fired_turn` 再写一张，
        # 撞上 SQLite 写锁/磁盘满时同样会抛。那时闹钟已经是 `status='fired'` 且
        # `fired_turn IS NULL`，三条补偿路径（`release_alarm` 只在 `_run` 里调、
        # `sweep_stale_alarms` 与 `_answer_missed_alarms` 都只扫 `pending`）
        # **全都看不到它**，3 天后被 cleanup 直接 DELETE——用户等的那次回访
        # 连一行日志都没有。
        try:
            turn_id = journal_record(self.deps.conn, trigger, result, self.clock)
        except BaseException:
            if trigger.alarm_id is not None:
                release_alarm(self.deps.conn, trigger.alarm_id, now=self.clock.now())
            raise
        if trigger.alarm_id is not None:
            try:
                set_fired_turn(self.deps.conn, trigger.alarm_id, turn_id)
            except BaseException:
                release_alarm(self.deps.conn, trigger.alarm_id, now=self.clock.now())
                raise
            # **回合失败要把闹钟退回去**：`after_alarm` 在跑之前就认领成 `fired`，
            # 而 LLM 挂掉/预算耗尽/超时都会让这一轮白跑。不放回 `pending` 的话，
            # 模型说的"我 30 分钟后回来看"就静默作废（清理任务只处理 3 天前的
            # pending，不会补跑）。超时不算失败——它已经花掉预算跑过了。
            # **预算耗尽时不要退回**：当天不可能恢复了，退回只会变成
            # 「每 2 秒重跑一次失败回合」的死循环（生产实测一天 17885 行空转）。
            # 直接转 cancelled，把这次回访算作放弃，而不是无限重试。
            # **`timeout` 也要退回**（v0.2.90 修的 L2）。原来只有 `error`/`invalid`
            # 会退回，超时回合把闹钟永久留在 `fired` —— 模型说的"我 30 分钟后
            # 回来看"静默作废，与最初那个"失败即永久丢失"是同一个毛病
            # （`release_alarm` 的 docstring 里本来就写了"LLM 挂掉/预算耗尽/超时"，
            # 实现只覆盖了前两种）。现在它有 60 秒退避与 3 次上限，退回不会成环。
            # **"轮数用尽"不退回**（v0.2.93 修的 M-c）。它和"回合超时"是两种
            # 完全不同的失败：超时是外部慢，重试有意义；轮数用尽是**模型自己
            # 在 6 轮内没有收敛**，隔 60 秒再跑一遍必然同样用尽——评审实测
            # 3 次重试 ≈ 18 轮 LLM 调用全烧在同一条没有收敛的闹钟上，
            # 最后一次转 cancelled 且**无任何通知**，用户以为"30 分钟后回来看"
            # 实际静默丢了。
            # 直接 cancelled，把这次回访明确记为放弃。
            rounds_exhausted = getattr(result, "why", "") == ROUNDS_EXHAUSTED_WHY
            if rounds_exhausted:
                cancelled = self._cancel_alarm(trigger.alarm_id, "轮数用尽（模型未收敛）")
                # **必须让用户知道这次回访没发生**（v0.2.96，评审建议）。
                # 闹钟是用户看得见的承诺（「我 30 分钟后回来看」），
                # `agent_turn` 里的 `decision=timeout, why=轮数用尽` 只有运维在看。
                # 不推的话，用户以为 30 分钟后会有结论，实际静默丢了——
                # 和「静默 pending 再烧 18 轮」是同一个毛病，只是这次省了钱。
                if cancelled:
                    self._rounds_cancels += 1
            elif getattr(result, "why", "") == BUDGET_TOO_LARGE_WHY:
                # **"本次请求超出剩余额度"不能退回重试**（v0.2.97，生产实测回归）。
                #
                # v0.2.96 为了修「差 1 个 token 就锁死整天」，把它和"额度真用完"
                # 分开了——但退回重试是错的处理：额度**只会更少**，同一条闹钟
                # 隔 60 秒再跑必然还是太大。
                #
                # 实测代价（11-20 13:20–13:40，额度剩 9056 / 5.5M）：35 条闹钟
                # 各退回 3 次，写了 **105 行 `rounds=0, latency_ms=0, decision=error`**
                # 的空转记录——正是 11-19 事故的记录形状，只是有 3 次上限兜着，
                # 不会无限转。但 10 分钟 105 行照样把日志冲垮、把 churn 快线顶到 114。
                #
                # 正确处理：**这条闹钟今天跑不动了，直接取消并记原因**。
                # 不 latch 整天（心跳/事件可能更小、还跑得动），也不重试。
                if self._cancel_alarm(trigger.alarm_id,
                                      "额度不足（请求超出剩余额度）"):
                    self._budget_cancels += 1
            elif result.decision.kind in ("error", "invalid", "timeout"):
                exhausted = getattr(result, "why", "") == BUDGET_EXHAUSTED_WHY
                if exhausted:
                    if self._cancel_alarm(trigger.alarm_id, "预算耗尽"):
                        self._budget_cancels += 1
                else:
                    release_alarm(self.deps.conn, trigger.alarm_id, now=self.clock.now())
        if result.decision.pending_action and self.deps.pusher is not None:
            # **把理由带进卡里**：沉默回合（`speak=false`）不推正文，确认卡是用户
            # 唯一看到的东西。只给一行"加入自选 sh600519"的话，用户不知道该不该点。
            # `why_silent` 是沉默回合的必填理由（见 `agent/decision.py`），
            # `body`/`grounded.text` 覆盖说话回合。
            reason = (result.decision.why_silent or result.decision.body
                      or getattr(result.grounded, "text", "") or "")
            self.deps.pusher.confirm_card(turn_id, result.decision.pending_action,
                                          result.grounded, reason=reason)
        if result.decision.schedule_next:
            due = self.clock.now() + timedelta(minutes=result.decision.schedule_next)
            if self._alarm_room(due):
                # **标的必须传**：target 为 NULL 的闹钟醒来后无从知道要回访哪只票
                schedule_alarm(self.deps.conn, turn_id, due.isoformat(),
                               trigger.market or "cn_main",
                               getattr(trigger, "target", None) or _first_target(trigger),
                               result.decision.schedule_note or "",
                               now=self.clock.now())
            else:
                # **队列满了就不再排**（v0.2.224）：2026-12-07/08 实测每天排
                # 74/81 条回访、只跑到 18/30 条，其余次日静默作废，收盘还要
                # confess 一次「51 条没跑成」。这不是额度不够，是**排期超过产能**：
                # 通道 B 一天只有 15 个名额，排 80 条注定有 60 多条是空头承诺。
                # 宁可少排、让模型在排期时做取舍，也不要每天欠一屁股还不完的账。
                self._note_schedule_refused()
        # **这里刻意不写任何预算状态**（v0.2.100）：判定只在
        # `_once()` 开头由 `_budget_exhausted_now()` 从库里重算一次。
        # 回合结束再写一遍是冗余且测不到的（第四轮评审实测：删掉照样全绿）。
        return turn_id

    def _cancel_alarm(self, alarm_id: int, reason: str) -> bool:
        """把已认领的闹钟转 `cancelled`，并记下原因（见 008 迁移）。

        **返回是否真的改到了行**（第五轮评审 D.2）：通知只在"这次取消确实生效"
        时发，否则将来一旦出现重入/补跑，同一条闹钟会被重复推送。
        "只推一次"应该靠取消的原子性保证，而不是靠"现在正好不会重入"。
        """
        cur = self.deps.conn.execute(
            "UPDATE agent_schedule SET status = 'cancelled', fired_turn = NULL,"
            " cancelled_reason = ? WHERE id = ? AND status = 'fired'",
            (reason, alarm_id))
        self.deps.conn.commit()
        return bool(cur.rowcount)

    def _dropped_events(self) -> int:
        """当天还没处理、且因为额度不会再处理的盘中信号数。

        跳过了 `poll()` 之后事件保持 `new`，下一交易日由 housekeeping 标 `expired`
        ——不会有永久残留，但**用户完全看不到这些信号被丢了**。
        合并通知里带上这个数，至少让用户知道"今天有 N 条信号没看"。
        """
        try:
            row = self.deps.conn.execute(
                "SELECT count(*) FROM event_log WHERE trade_date = ?"
                " AND agent_status IN ('new','pending_retry')",
                (self.clock.today(),)).fetchone()
            return int(row[0]) if row else 0
        except Exception:                                  # noqa: BLE001
            return 0

    def _flush_give_up(self) -> None:
        """把"今天放弃了哪些回访"**合并成至多两条**通知推给用户。

        为什么合并：`channel_b_daily_cap` 只有 15 条、`notify.daily_cap` 60 条。
        11-20 那天因额度取消 35 条，逐条推会有 20 条被压掉，而被压时
        `_audit_cap()` 还会再写一行 `agent_turn` —— 通知失败又制造噪声，
        还会挤占真正重要的行情提醒的额度。

        合并成每个原因一条、每天最多两条：既不吵，也把上限留给 P1。
        具体是哪些闹钟，`agent_schedule.cancelled_reason` + `target` 都记着，
        日志页可查。
        """
        items = (("额度不足", self._budget_cancels),
                 ("模型未收敛", self._rounds_cancels))
        if not any(n for _, n in items):
            return
        pusher = getattr(self.deps, "pusher", None)
        if pusher is None:
            return
        for reason, n in items:
            if n <= 0:
                continue
            key = f"alarm_give_up.{reason}.{self.clock.today()}"
            try:
                if self.deps.conn.execute("SELECT 1 FROM job_state WHERE name = ?",
                                          (key,)).fetchone() is not None:
                    continue                # 今天这个原因已经推过，只累计不再吵
                # **必须看返回值**（v0.2.177，审查发现）：`agent_note` 在
                # 「通道 B 日上限/间隔压制」和「真发送失败」两种情况下**都返回 None**，
                # 原来这里完全不看返回值就写下幂等键 → 通知没发出去、库里却记成
                # "今天推过了"，当天再攒多少条都不再重试。而最容易被吞掉的时机
                # 恰恰是暴跌日：通道 B 的 15 条额度早就打满。
                # 同一文件里的 `_answer_missed_alarms` 写的是正确版本，照抄即可。
                seq = pusher.agent_note(
                    _give_up_decision(reason, n, self._dropped_events() if reason == "额度不足" else 0),
                    None, None, None, exempt_from_total_cap=True,
                exempt_from_channel_b_cap=True,
                critical=True)
                if not seq:
                    continue                # 没发出去：不写键，下一轮重试
                self.deps.conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                    (key,))
                self.deps.conn.commit()
            except Exception:                              # noqa: BLE001
                logging.getLogger("agent").warning(
                    "%s的合并通知失败", reason, exc_info=True)
        # **清零放在这里**：原来在循环之前就清零，一旦推送被压制/失败，这批计数
        # 就永久消失了——用户既收不到通知，也永远等不到重试。
        if all(self.deps.conn.execute("SELECT 1 FROM job_state WHERE name = ?",
                                      (f"alarm_give_up.{r}.{self.clock.today()}",)).fetchone()
               for r, n in items if n > 0):
            self._budget_cancels = 0
            self._rounds_cancels = 0


    def _maybe_probe_budget(self) -> bool:
        """记账标志置位时先探一次活；返回是否**本次真的探过**。

        **抽成独立方法是为了可测**（v0.2.177）：原来这段内联在 `_once()` 里，
        而 `_once()` 要整个依赖图才能跑，测试只能退化成"源码里有没有这个字符串"——
        注释掉真调用、包进永不执行的 lambda、改名，三种失效方式全都抓不住。
        """
        if not self._budget_unavailable():
            return False
        try:
            self.deps.budget.probe_recovery()
        except Exception:                              # noqa: BLE001 —— 探活不能拖垮主循环
            logging.getLogger("agent").warning("预算记账探活异常", exc_info=True)
        return True

    def _budget_unavailable(self, conn=None) -> bool:
        """**记账写库坏了**：只看数据库标志，每轮重读。

        `llm/budget.py::_try_deduct` 成功扣减时会删掉这个键，于是这里下一轮
        就自动复位——不需要谁记得去清。
        读不到时 fail-closed 返回 True（宁可少跑几轮回访，不要反复撞锁）。

        `conn`：在**别的连接**上读。心跳线程必须传（见 `beat_detail`）。
        """
        try:
            row = (conn if conn is not None else self.deps.conn).execute(
                "SELECT value FROM job_state WHERE name = 'budget.write_failed:agent'"
            ).fetchone()
            return bool(row and row[0])
        except Exception:                                  # noqa: BLE001
            return True

    def budget_gap_note(self) -> str:
        """「预扣口径已满 / 真实只用了多少」的一句话诊断。

        **这是本项目最贵的一条设计取舍**：`Budget.deduct()` 扣的是保守预扣
        （字符×0.7 + `max_tokens`）且**不退不补**，所以额度总会比真实花费先用完。
        设计上接受这个代价（"从机制上排除花超"），但**差距有多大必须让人看见**——
        否则现象只有一个：「下午 agent 忽然不说话」，而没人知道真实才用了一半。

        生产 2026-11-30 实测：预扣 5,499,142 / 5,500,000 = 100%，真实 3,221,507 = 58.6%，
        agent 从 14:22 起就没再产出回合，而当天真实额度还剩 41%。
        """
        try:
            # **不限预算时没有"提前耗尽"这回事**（v0.2.256）：上限配 0，
            # 这段诊断（预扣 vs 真实差几倍）没有对象，出空串。
            if getattr(self.deps.budget, "unlimited", False):
                return ""
            limit_in = max(1, int(self.deps.budget.limit_in))
            limit_out = max(1, int(self.deps.budget.limit_out))
            used_in, used_out = self.deps.budget._used()      # noqa: SLF001
        except Exception:                                     # noqa: BLE001
            return ""
        real = self._real_used()
        reserved = max(used_in / limit_in, used_out / limit_out)
        if real is None:
            return f"预扣已用 {reserved:.0%}（无真实用量可对照）"
        real_pct = max(real[0] / limit_in, real[1] / limit_out)
        note = f"预扣已用 {reserved:.0%}、真实只用 {real_pct:.0%}"
        if reserved >= 0.9 and real_pct < 0.75:
            # 按这个倍率反推：要让**真实**跑满当前上限，配置上限该设多大。
            # 两个维度分别算——把它们加在一起再乘倍率会把建议值放大约 13%。
            ratio = (reserved / real_pct) if real_pct > 0 else 0
            if ratio:
                def _ceil_thousand(x: float) -> int:
                    return int(x / 1000 + 0.999) * 1000
                note += (f"。**预扣与真实差 {ratio:.1f} 倍**，额度提前耗尽；"
                         f"如要真实跑满全天，可把 llm.budget.agent 从 "
                         f"[{limit_in}, {limit_out}] 上调到约 "
                         f"[{_ceil_thousand(limit_in * ratio)}, "
                         f"{_ceil_thousand(limit_out * ratio)}]")
        return note

    def _notify_budget_exhausted(self, now) -> None:
        """预扣额度用尽时推一条运维通知（**每个自然日一条**）。

        为什么这条必须有（2026-12-16 / 12-17 生产实测）：`_once()` 一读到
        `budget_exhausted` 就 `polled = []`、心跳/闹钟/开盘回合全部分支跳过，
        于是当天剩下的时间**一条回合都不再产出**——

            | 日期  | 预扣（输入 / 输出）              | 最后一条回合 | 之后 expired 的事件 |
            |-------|---------------------------------|--------------|---------------------|
            | 12-16 | 8,687,169/10.5M ; 1,100,000 顶满 | 14:40:19     | 5                   |
            | 12-17 | 10,496,238/10.5M ; 1,079,000    | 14:29:29     | 7                   |
            | 正常日 | 3.5-4.1M/10.5M ; 0.39-0.54M     | 14:58-15:02  | 0                   |

        当天真实用量只有限额的 52% / 41%（输入）与 18% / 26%（输出）——先用完的是
        保守预扣。而此前唯一的痕迹是 `budget_gap_note()` 那一行容器日志：
        标记 `_gap_noted_day` 在内存里，容器一重启（= 每次盘中部署）就丢，日志也随
        容器销毁一起没了；`api/watchdog.py` 又按设计因 `budget_exhausted` 静音
        `agent_stalled` / `llm_down`。结果是手机上什么都不收到，现象只有一个
        「尾盘忽然不说话」——与 `test_budget_gap_note` 想根治的正是同一件事，
        只差把诊断从日志搬到推送。

        口径与 `_notify_cap_exhausted` 一致：走豁免通道（`agent_note_ops`，
        不占行情额度、也不被通道 B 上限挡住——最需要它的时候正好是额度满的时候），
        **只有真的发出去才写幂等键**（v0.2.177 的坑：先发标记后发消息，
        库里记着"通知过"而用户没收到）。发送失败按 `BUDGET_NOTICE_RETRY_S` 退避，
        因为本方法在 2 秒一轮的循环里。
        """
        try:
            day = self.clock.today()
            key = f"agent.budget_notice.{day}"
            if self.deps.conn.execute(
                    "SELECT 1 FROM job_state WHERE name = ?", (key,)).fetchone() is not None:
                return                            # 今天已经通知过
            last = getattr(self, "_budget_notice_try", None)
            if last is not None and (now - last).total_seconds() < BUDGET_NOTICE_RETRY_S:
                return                            # 退避窗口内，别每 2 秒撞一次 ntfy
            self._budget_notice_try = now
            pusher = getattr(self.deps, "pusher", None)
            if pusher is None:
                return                            # 影子期/测试没有推送通道：不写键
            note = self.budget_gap_note()
            if not note:
                return                            # 诊断算不出来就别推空话，下轮重试
            from agent.decision import TurnDecision

            body = (f"今日 agent 额度已按预扣口径用尽，"
                    f"{now.astimezone(SH):%H:%M} 起不再产出行情回合，明天开盘恢复。"
                    f"{note.replace('**', '')}。")
            decision = TurnDecision(kind="speak", speak=True, level="P2", body=body)
            seq = pusher.agent_note(decision, None, None, None,
                                    exempt_from_total_cap=True,
                                    exempt_from_channel_b_cap=True,
                                    critical=True)
            if not seq:
                return                            # 没发出去：不写键，退避后重试
            with self.deps.conn:
                self.deps.conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')", (key,))
        except Exception:                          # noqa: BLE001 —— 通知失败绝不能影响主循环
            logging.getLogger("agent").warning("预算耗尽通知失败", exc_info=True)

    def beat_detail(self) -> dict:
        """心跳线程的 `detail`（`service_heartbeat.detail` 的内容）。

        **绝不能读主循环的共享连接**（`deps.conn` / `deps.budget.conn`）：
        心跳是独立 OS 线程（`agent/heartbeat.py`），而 SQLite 连接的
        `check_same_thread=False` 只是关掉了同线程检查，并没有把连接变成线程
        安全的——主循环线程与 `asyncio.to_thread` 工作线程都在用它时，心跳线程
        的查询会撞出 `sqlite3.InterfaceError: bad parameter or other API misuse`
        （生产实测 2026-12-18 11:28:16）。后果不是"少一条日志"：读失败
        fail-closed 报 `budget_exhausted: true`，而 `api/watchdog.py` 正是用这个
        字段**静音** `agent_stalled` 与 `llm_down`——一次偶发竞态就能把「真卡死」
        的告警关掉 30 秒。

        所以这里自己开一条短命连接（与 `run()` 里的 `conn_tmp` 同一口径），
        用完即关。开连接都失败时**抛出去**：`Heartbeat.beat` 兜住并写空 detail，
        空 detail 读成"没耗尽"，告警照常（宁可多报，不要替卡死静音）。
        """
        try:
            conn = self.deps.conn_factory()
        except Exception:                                  # noqa: BLE001
            logging.getLogger("agent").warning(
                "心跳取 detail 时开连接失败（本轮 detail 留空）", exc_info=True)
            raise
        with closing(conn):
            return {
                # **只报"额度用完"，不报"记账写库坏了"**（第四轮评审的轻微项）：
                # 记账坏了单独可观测（运维能查），不影响告警；额度用完才是预期停止。
                "budget_exhausted": self._budget_exhausted_now(conn),
                "budget_write_failed": self._budget_unavailable(conn),
            }

    def _budget_on(self, conn):
        """主循环那个 `Budget`，或在 `conn` 上另建一个同配置的（心跳线程用）。"""
        if conn is None or conn is self.deps.conn:
            return self.deps.budget
        from llm.budget import Budget

        b = self.deps.budget
        return Budget(conn, b.pool, (b.limit_in, b.limit_out), clock=self.clock)

    def _budget_exhausted_now(self, conn=None) -> bool:
        """**预算现在跑不动了吗**——从 `llm_budget` 直接推导，可跨进程重建。

        两个来源：
          · 今天剩余额度连最小回合（`MIN_TURN_EST_IN`）都放不下 → 真没了
          · 记账写库坏了（`budget.write_failed:agent`）→ 暂时不可用（会自愈）

        **为什么必须从库推导，而不是记在内存里**（v0.2.100，第 7 次假绿）：
        内存 latch 在进程重启后清零，而每次盘中部署都会重启。评审实测：
        重启后第一轮 `_once()` 照常 poll 出 8 个事件组、各写一行空转。
        库里 `llm_budget` 是权威且持久的，读一次就是真相。

        `conn`：在**这条连接**上读。心跳线程必须传自己的连接（见 `beat_detail`），
        不传就是用主循环的共享连接（同线程，安全）。
        """
        try:
            rem_in, rem_out = self._budget_on(conn).remaining()
            # **输出侧要跟配置走**（v0.2.106，Codex 复核）：这里曾写死 `MAX_TOKENS`，
            # 而实际发请求用的是 `_max_out(deps)`（读 `llm.max_tokens.tools`）。
            # 配置改成 1000、余额剩 1500 时，真实请求发得出去，
            # 却被这道门判成"额度耗尽"而停摆——门控与实发量脱钩。
            if rem_in < MIN_TURN_EST_IN or rem_out < _max_out(self.deps):
                return True
        except Exception:                                  # noqa: BLE001
            logging.getLogger("agent").warning(
                "读预算余额失败（本轮按不可用处理）", exc_info=True)
            return True
        return self._budget_unavailable(conn)

    def _channel_b_full(self) -> bool:
        """**通道 B 便签额度已满吗**——满了就不要再调模型（v0.2.190）。

        为什么必须在**调模型之前**判断：`agent_note` 的日上限（`channel_b_daily_cap`
        =15）是在生成完文本之后才检查的。而**没有事件的**心跳/闹钟回合，其便签
        **恒为 `critical=False`**（`_finalize` 里 `trigger.events` 为空时
        `_is_critical(None)` 恒为 False），所以额度一满，它们每一次都是
        "花钱生成、立刻丢掉"。

        **带 `retry` 事件的心跳回合不算在内**——它有事件，可能被判为 extreme、
        从而有资格用 `channel_b_critical_extra`。调用点用 `not retry` 把它排除在
        这道闸门之外，是有意的（codex 评审确认过这个分支会打破"心跳恒非 critical"
        的表述，所以措辞必须限定在"没有事件时"）。

        生产实测（2026-12-01）：174 个开口回合只有 16 条落地；
        第 16 条发出后仍有 **93 个**开口回合（45 心跳 + 40 闹钟 + 8 事件）在空转，
        每次约 14.4k 输入 + 312 输出 token——当天真正的浪费。

        **按当前时间窗口取上限**（`channel_b_window_cap`）：上午封顶
        `channel_b_morning_cap`（v0.2.215）、13:00-14:00 再封顶到
        上午 + `channel_b_reopen_cap`（v0.2.242，给尾盘留额度）；不含 `critical_extra`：
        心跳/闹钟拿不到 critical，所以额外额度对它们无意义；事件回合不走这道门
        （它们可能是极端行情）。读不到配置就**不拦**（宁可多花，也不能因为
        读配置失败把盯盘关掉）。
        """
        try:
            cap = int(self.deps.cfg.agent.channel_b_daily_cap)
            from notify.policy import channel_b_today
            used = channel_b_today(self.deps.conn, self.clock.today())
            # 窗口（上午 8 / 13:00-14:00 累计 11 / 14:00 后 15）见
            # `notify.policy.channel_b_window_cap`（v0.2.242）：三处调用同一份。
            cap = channel_b_window_cap(
                self.deps.cfg.agent, cap, self.clock.now().astimezone(SH).hour)
        except Exception:                              # noqa: BLE001
            return False
        return used >= cap

    def _group_critical(self, group) -> bool:
        """这组事件里有没有**极端行情**（显著度 >= `salience_critical`）。

        与 `agent/loop.py::_is_critical` 同一判据。口径差异要说清楚：
        推送侧（`_finalize`）只按 `trigger.events[0]` 一条判 critical，
        这里按**整组**判——组内任何一条够极端就放行。偏宽是故意的：
        闸门多放一组，代价是多花一个注定被丢的回合；闸门错拦一组，
        代价是极端行情一条不落地重演（2026-11-27「涨停破 250」正是这样丢的）。
        宁可多花，不可漏发。

        读不到配置时返回 False（保守）：宁可多跑几个被丢的回合，
        也不能因为配置读失败把极端行情压掉。
        """
        try:
            threshold = float(self.deps.cfg.strategy.attention.salience_critical)
        except (AttributeError, TypeError, ValueError):
            return False
        try:
            return any(float(getattr(e, "salience", 0) or 0) >= threshold
                       for e in (group.events or []))
        except (TypeError, ValueError):                # noqa: BLE001
            return False

    def _record_event_cap_skip(self, now, group) -> None:
        """事件组被通道 B 额度闸门拦下：**一个事务**里留痕、计数、收尾事件。

        三件事必须一起做：
        1. **留痕行**用 `wake_kind='suppressed'`（与 `AgentPusher._audit_cap`
           同形）：`_history_block` 会排除它（见 `agent/context.py`），
           不会让模型以为自己发过一条实际被丢的提醒；`decision='suppressed'`
           也不刷新 `llm_down` 的 `last_ok`。
        2. **`push.dropped.<day>.通道 B 日上限` 计数照旧累加**：加闸门前这些组
           会生成便签、被推送层丢弃、计 1；加闸门后在这里计 1。收盘摘要
           「通道额度已满，丢弃 N 条发言」的数字与历史口径保持可比。
           `agent.cap_skip.event.<day>` 另记"省下的模型回合数"——
           两者语义不同（一条被丢的便签 vs 一个没跑的回合），不能混。
        3. **事件显式收尾成 `suppressed`**：poll() 已标 `escalated`，不收尾会
           在 30 分钟后被 `heartbeat_housekeeping` 回收成 `pending_retry`、
           交给心跳重跑一遍——又回到浪费的老路，还带着 `escalated` 半截状态。
        """
        day = self.clock.today()
        try:
            events = list(getattr(group, "events", None) or [])
            with self.deps.conn:
                self.deps.conn.execute(
                    "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
                    " why, fallback, market) VALUES (?,?,?,?,?,?,?,?)",
                    (now.isoformat(), "suppressed",
                     f"通道B被压 事件组={getattr(group, 'id', '?')} 事件={len(events)}",
                     0, "suppressed", "超通道 B 日上限（事件回合未跑，不调模型）", 0,
                     str(getattr(group, "market", None) or "cn_main")))
                for key in (f"push.dropped.{day}.通道 B 日上限",
                            f"agent.cap_skip.event.{day}"):
                    self.deps.conn.execute(
                        "INSERT INTO job_state(name, value) VALUES (?, '1')"
                        " ON CONFLICT(name) DO UPDATE SET"
                        " value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)", (key,))
                for e in events:
                    self.deps.conn.execute(
                        "UPDATE event_log SET agent_status = 'suppressed'"
                        " WHERE id = ? AND agent_status = 'escalated'", (e.id,))
        except Exception:                              # noqa: BLE001
            logging.getLogger("agent").warning(
                "事件组额度拦下记账失败（回合已跳过，事件留待心跳回收）", exc_info=True)
        # **额度刚满时立刻说一声**（与心跳同一套幂等键）：把"下午没消息"
        # 变成"已知状态"。含推送，本方法只在工作线程里调用。
        self._notify_cap_exhausted(now)

    def _morning_cap(self, total: int) -> int:
        """上午（13:00 前）可用的通道 B 条数。

        默认取 `channel_b_daily_cap` 的一半多一点（15 → 8），但**永远不超过总量**，
        且读不到配置就退回总量（宁可多发，也不能因为配置读失败把盯盘关掉）。
        配 `channel_b_morning_cap: 0` 表示不预留，退回老行为。

        **缺键与读失败是两件事**（v0.2.229）：缺键用 `default_morning_cap()`
        （15 → 8，站点 `agent.yaml` 是保留文件、没有这个键）；读失败才退回总量。

        判断本身抽到了 `notify.policy.channel_b_morning_cap`（v0.2.230），
        整个窗口（上午/午后/尾盘）由 `channel_b_window_cap` 统一（v0.2.242）：
        闸门、`agent/push.py::agent_note` 与喂模型的容量提示都按同一个数走，
        分家时的表现是"告诉模型还能排、推送侧把它丢掉"。
        """
        return channel_b_morning_cap(self.deps.cfg.agent, total)

    def _notify_cap_exhausted(self, now) -> None:
        """通道 B 当天第一次满额时发一条提示（**每个自然日至多一次**）。

        走豁免通道（`exempt_from_total_cap=True, critical=True`）：它必须在额度已满
        的情况下仍能发出去，否则等于没加。同文件 `_flush_give_up` 已是这个用法。

        **必须看返回值**：`agent_note` 在"额度满/发送失败"时都返回 `None`。
        没发出去就不写幂等键，下一次被挡时重试——否则库里记成"已经通知过"，
        用户却什么都没收到（v0.2.177 那次踩过的坑）。
        """
        try:
            from agent.decision import TurnDecision
            day = self.clock.today()
            # **上午和下午分别通知，键分开**（v0.2.226，评审 P1）：上午 13:00 前
            # 只花 `channel_b_morning_cap` 条（v0.2.215），那时说「今天 15 条用完」
            # 是假话——2026-12-08 09:52 就真发了这么一条，而当天 13:00 后又推了 6 条。
            # 更糟的是键写死，真正 15 条耗尽时**再也不会通知**。所以按窗口分键。
            # v0.2.242 起窗口变三段（上午 / 13:00-14:00 / 14:00 后）：午后开盘
            # 用掉第 11 条时若还说「今天 15 条已用完」，尾盘那 4 条就成了假话。
            hour = self.clock.now().astimezone(SH).hour
            bucket = "am" if hour < 13 else ("reopen" if hour < 14 else "pm")
            key = f"agent.cap_notice.{day}.{bucket}"
            if self.deps.conn.execute(
                    "SELECT 1 FROM job_state WHERE name = ?", (key,)).fetchone() is not None:
                return                            # 这个窗口已经通知过
            pusher = getattr(self.deps, "pusher", None)
            if pusher is None:
                return                            # 测试/影子期没有推送通道：不写键，将来能发就发
            cap = int(self.deps.cfg.agent.channel_b_daily_cap)
            if bucket == "am":
                used_cap = channel_b_morning_cap(self.deps.cfg.agent, cap)
                # 说清楚"上午的额度"，并明确下午还有多少——别让用户以为今天没戏了
                body = (f"上午通道 B 的 {used_cap} 条名额已用完，下午 13:00 后还有"
                        f" {cap - used_cap} 条。这不是故障，是给下午留额度的设计；"
                        f"要调整改 config/agent.yaml 的 channel_b_morning_cap。")
            elif bucket == "reopen":
                used_cap = channel_b_window_cap(self.deps.cfg.agent, cap, hour)
                body = (f"13:00-14:00 的通道 B 额度已用完（今天 {cap} 条里已用"
                        f" {used_cap} 条），14:00 后还有 {cap - used_cap} 条。"
                        f"这不是故障，是给尾盘留额度的设计；要调整改 config/agent.yaml 的"
                        f" channel_b_reopen_cap。")
            else:
                body = (f"今天通道 B 的 {cap} 条名额已用完，后续便签会压到明天。"
                        f"这不是故障，是防止刷屏的日上限；要调整改 config/agent.yaml 的"
                        f" channel_b_daily_cap。")
            decision = TurnDecision(kind="speak", speak=True, level="P2", body=body)
            seq = pusher.agent_note(decision, None, None, None,
                                    exempt_from_total_cap=True,
                exempt_from_channel_b_cap=True,
                critical=True)
            if not seq:
                return                            # 没发出去：不写键，下次被挡时再试
            with self.deps.conn:
                self.deps.conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')", (key,))
        except Exception:                          # noqa: BLE001 —— 通知失败绝不能影响主循环
            logging.getLogger("agent").warning("通道B满额通知失败", exc_info=True)

    def _alarm_room(self, due) -> bool:
        """当天还排得下新的回访吗——**排队量不许超过通道 B 的日上限**。

        `due` 是这次要排的到期时间；按它的**日期**分期计数：今天排今天的、
        明天排明天的，互不挤占。读不到配置就当有位置（宁可多排，也不能因为
        读配置失败把回访能力关掉）。

        **计数口径与上下文同源**（v0.2.230）：模型在回合里看到的「今日还能再排 N 条」
        由 `agent/context._review_room` 用同一个 `review_room()` 算出。原来闸门只闷头
        拒排、模型毫不知情，于是每轮照旧承诺「稍后回访」——生产实测每天 24/33 次排期
        被静默丢弃，全都是一句已经发出去、又不会兑现的话。
        """
        try:
            room = review_room(self.deps.conn, self.deps.cfg.agent.channel_b_daily_cap,
                               schedule_day(due))
        except Exception:                          # noqa: BLE001
            return True
        return room is None or room["left"] > 0

    def _note_schedule_refused(self) -> None:
        """记一行「想排但排不下」——不刷屏，按天累计，收盘说明里能查到。"""
        try:
            key = f"agent.schedule.refused.{self.clock.today()}"
            self.deps.conn.execute(
                "INSERT INTO job_state(name, value) VALUES (?, '1')"
                " ON CONFLICT(name) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
                (key,))
            self.deps.conn.commit()
        except Exception:                          # noqa: BLE001 —— 记账失败不影响主流程
            pass

    def _schedule_refused_today(self, today: int) -> int:
        """当天被排期拒绝的回访数（读不到就当 0，绝不影响收尾）。"""
        try:
            row = self.deps.conn.execute(
                "SELECT value FROM job_state WHERE name = ?",
                (f"agent.schedule.refused.{today}",)).fetchone()
        except Exception:                          # noqa: BLE001
            return 0
        if row is None or not str(row[0]).isdigit():
            return 0
        return int(row[0])

    def _report_schedule_refusals(self, today: int, n: int) -> str:
        """当天没有 pending 可补答、但有排期被拒时，单独说一声。

        **不能静默**（v0.2.227，评审 P1）：`_note_schedule_refused()` 原来只
        累计、没人读；模型正文里的"稍后回访"就这样变成了空头承诺。
        与补答同一套豁免通道：运维性通知不占行情额度。
        """
        conn = self.deps.conn
        key = f"review.schedule_refused.{today}"
        if conn.execute("SELECT 1 FROM job_state WHERE name = ?", (key,)).fetchone():
            return "done"
        pusher = getattr(self.deps, "pusher", None)
        if pusher is None:
            return "wait"
        from agent.decision import TurnDecision

        decision = TurnDecision(
            kind="speak", speak=True, level="P2",
            body=(f"今天有 {n} 条回访因为排期已满没有排上。"
                  f"如果之前的回复里答应过回访，那几条不会发生——"
                  f"这是通道 B 日上限的保护，不是漏发。"))
        seq = pusher.agent_note(decision, None, None, None,
                                exempt_from_total_cap=True,
                                exempt_from_channel_b_cap=True, critical=True)
        if not seq:
            return "wait"                # 没发出去：不写键，下一轮重试
        with conn:
            conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')", (key,))
        return "done"

    def _record_cap_skip(self, now, *, wake_kind: str, count_only: bool = False) -> None:
        """记一行「通道 B 已满，心跳/闹钟让路」——不调模型，只落库。

        **必须留痕**：否则"今天回合怎么变少了"没有任何依据，运维会以为卡死。

        **`count_only` 不是可选项，闹钟必须用它**（v0.2.190，codex 评审发现）：
        闹钟是每 2 秒轮询一次的，额度满时 `due_alarms()` 会一直返回同一批，
        如果每次都写一行 `agent_turn`，一小时就是 1800 行——
        而 `api/watchdog.py` 的 `AGENT_TURN_CHURN_PER_HOUR = 1000`，**分数倍超标**，
        会直接误报一条 P1 `agent_churn`（"回合数暴增 = 空转死循环"）。
        那正是这个仓库花大力气区分过的真故障，不能被我们自己的审计行触发。
        心跳有自己的节奏（分钟级），写明细没有这个问题。
        """
        day = self.clock.today()
        try:
            counter = ("agent.cap_skip.alarm_ticks" if count_only
                       else "agent.cap_skip.heartbeat")
            key = f"{counter}.{day}"
            # **计数攒着写**（v0.2.213）：见 CAP_FLUSH_S 那段注释。
            # 用 `getattr` 兜底：仓库里的测试用 `AgentMain.__new__` 造对象，
            # 不走 `__init__`，直接取属性会 AttributeError。
            buf = getattr(self, "_cap_buf", None)
            if buf is None:
                buf = self._cap_buf = {}
            stamps = getattr(self, "_cap_last", None)
            if stamps is None:
                stamps = self._cap_last = {}
            buf[key] = buf.get(key, 0) + 1
            # **额度刚满时立刻说一声**（v0.2.215）：原来要等到 15:05 收盘汇总里的
            # 「通道 B 日上限在盘中就已用满」，用户整个下午都以为只是"今天没消息"。
            # 这一天第一次被挡时发一条豁免推送，把"静默"变成"已知状态"。
            if buf[key] == 1:
                self._notify_cap_exhausted(now)
            last = stamps.get(key)
            if (last is not None
                    and buf[key] < self.CAP_FLUSH_COUNT
                    and (now - last).total_seconds() < self.CAP_FLUSH_S):
                return                    # 攒着，别 2 秒写一次共享连接
            delta = buf.pop(key)
            stamps[key] = now
            with self.deps.conn:
                if not count_only:
                    self.deps.conn.execute(
                        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
                        " why, fallback, market) VALUES (?,?,?,?,?,?,?,?)",
                        (now.isoformat(), wake_kind, "通道B已满：让路", 0, "silent",
                         "通道 B 日上限已满，心跳/闹钟便签必被丢弃，不调模型", 0, "cn_main"))
                # **两个计数必须分开命名**（v0.2.191）：心跳的一次跳过 = 省下一次
                # 模型调用；闹钟是 2 秒轮询，一次跳过只是"这一轮没跑"。
                # 混在一个键里会让人以为省了 200 多次调用，实际大部分是轮询次数。
                self.deps.conn.execute(
                    "INSERT INTO job_state(name, value) VALUES (?, ?)"
                    " ON CONFLICT(name) DO UPDATE SET"
                    " value = CAST(CAST(value AS INTEGER) + ? AS TEXT)",
                    (key, str(delta), delta))
        except Exception:                              # noqa: BLE001
            logging.getLogger("agent").warning("记录通道B已满跳过失败", exc_info=True)

    def _record_paced_skip(self, now, *, wake_kind: str = "heartbeat",
                           count_only: bool = False) -> None:
        """记一行「因预算配速让路」——**不调模型**，只落库。

        必须留痕：否则"今天心跳变少了"没有任何依据可查，运维会以为是卡死。
        计数写 `job_state: agent.paced_skip.<day>`，明细写 `agent_turn`。
        """
        day = self.clock.today()
        try:
            with self.deps.conn:
                if not count_only:
                    self.deps.conn.execute(
                        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
                        " why, fallback, market) VALUES (?,?,?,?,?,?,?,?)",
                        (now.isoformat(), wake_kind, "预算配速：让路", 0, "silent",
                         f"预算已用 {self._pace_used():.0%}，超过时间进度", 0, "cn_main"))
                self.deps.conn.execute(
                    "INSERT INTO job_state(name, value) VALUES (?, '1')"
                    " ON CONFLICT(name) DO UPDATE SET"
                    " value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
                    (f"agent.paced_skip.{day}",))
        except Exception:                              # noqa: BLE001
            logging.getLogger("agent").warning("记录预算配速跳过失败", exc_info=True)

    def _pace_config(self) -> tuple[bool, float, float]:
        """读配速配置：`(enabled, tolerance, floor)`，缺键时用默认值。

        `agent.yaml` 是**站点保留文件**，旧站点没有 `budget_pace` 段，
        所以不能用必填键，只能 getattr 兜底。
        """
        pace = getattr(getattr(self.deps.cfg, "agent", None), "budget_pace", None)
        if pace is None:
            return True, PACE_TOLERANCE_DEFAULT, PACE_FLOOR_DEFAULT
        enabled = bool(getattr(pace, "enabled", True))
        try:
            tol = float(getattr(pace, "tolerance", PACE_TOLERANCE_DEFAULT))
            floor = float(getattr(pace, "floor", PACE_FLOOR_DEFAULT))
        except (TypeError, ValueError):
            return enabled, PACE_TOLERANCE_DEFAULT, PACE_FLOOR_DEFAULT
        return enabled, tol, floor

    def _real_used(self) -> tuple[int, int] | None:
        """当天 agent 的**真实**用量（`token_audit`），读不到返回 None。

        `llm_budget` 记的是**保守预扣**（系数 0.7 token/字符，对实测最大值
        0.530 留 32% 余量），与真实花费差得很远——生产实测预扣是真实的 3.59 倍。
        """
        try:
            day = self.clock.now().strftime("%Y-%m-%d")
            row = self.deps.conn.execute(
                "SELECT sum(coalesce(real_in,0)), sum(coalesce(real_out,0))"
                " FROM token_audit WHERE pool = 'agent' AND substr(ts,1,10) = ?",
                (day,)).fetchone()
        except Exception:                               # noqa: BLE001 —— 读不到就走预扣口径
            return None
        if row is None or (not row[0] and not row[1]):
            return None                                 # 今天还没有审计行
        return int(row[0] or 0), int(row[1] or 0)

    def _pace_used(self) -> float:
        """当天 agent 预算已用比例（输入/输出两维取**较大**者）。

        取较大者而不是平均：任一维打满都会让 `deduct()` 直接失败，
        平均会把"输出先爆"的情况抹平。

        **按真实用量算，不是按预扣值**（v0.2.186，审查发现）：原来是拿
        `llm_budget` 的保守预扣值去比时间进度，而预扣对真实花费的倍率是 3.59 倍。
        生产 2026-11-30 实测：10:19 配速就把心跳**和全部闹钟**掐了，
        而当天真实输出只用了 14%——上午就哑火，下午真出事时反而没额度。
        这正是 `_paced_out` 当初想根治的"上午烧光、下午哑火"，被口径本身重新打开了。

        审计表没有当天行时（首日部署、写入失败）**退回预扣口径**：
        宁可保守一点少说话，也不能因为读不到审计就放开预算。
        """
        try:
            budget = self.deps.budget
            # **不限预算就没有配速这回事**（v0.2.256）：配速的目的是把一份固定额度
            # 摊到全天（见 `_paced_out`）；上限配 0 = 不限，没有额度可摊，
            # 不许再拿 "used / 0" 把心跳永远掐掉。
            if getattr(budget, "unlimited", False):
                return 0.0
            limit_in = max(1, int(budget.limit_in))
            limit_out = max(1, int(budget.limit_out))
        except Exception:                               # noqa: BLE001
            return 0.0                                  # 读不到就别拦
        # **取两个口径的较大者，不能只看真实用量**（v0.2.191，生产实测）：
        # 硬上限（`_budget_exhausted_now`）判的是**预扣**余额，而预扣对真实是
        # 1.47 倍（输入）／5.84 倍（输出）。只看真实用量时，配速会一路放行心跳，
        # 直到某刻预扣撞顶、硬上限把**所有**回合一刀切断——
        # 2026-12-01 实测就是这样：14:27 预扣 99.9% 而真实才 68%，
        # 收盘前 33 分钟彻底哑火。
        #
        # 用较大者之后：预扣是真正会耗尽的那一维，配速据此把额度摊到收盘；
        # 而真实用量若某天反超预扣（估算偏低），也会被这个 max 抓住。
        try:
            used_in, used_out = budget._used()          # noqa: SLF001 —— 同包内部读
        except Exception:                               # noqa: BLE001
            used_in = used_out = 0
        reserved = max(used_in / limit_in, used_out / limit_out)
        real = self._real_used()
        if real is None:
            return reserved
        return max(reserved, real[0] / limit_in, real[1] / limit_out)

    def _paced_out(self, now) -> bool:
        """**预算是否明显超前于时间进度** → 心跳回合该让路。

        起因（2026-11-27 实测）：`budget.agent: [5500000, 700000]` 只够约 400 次模型
        调用，而 agent 每小时想做 180+ 次。结果是**每天 10 点左右就把预算烧光**，
        之后全天闭嘴：

            11-26 首次「预算已用完」10:07     11-25 最后成功回合 10:08
            11-24 10:47                      11-23 10:09      11-20 09:53

        也就是说"下午最猛的行情收不到"，主因不是通道上限，是**agent 上午就死了**。

        配速不是"少花钱"，是**把同一份额度摊到全天**：上午闲聊把额度用完、
        下午真出事时哑火，是这笔预算最差的用法。

        **只拦心跳**：事件回合（真行情）永远放行——让路让的是心跳。
        """
        enabled, tol, floor = self._pace_config()
        if not enabled:
            return False
        allowed = max(session_elapsed_fraction(now), floor) + tol
        return self._pace_used() > allowed

    def heartbeat_housekeeping(self):
        conn = self.deps.conn
        now = self.clock.now()
        deadline = (now - timedelta(minutes=ESCALATED_RECYCLE_MIN)).isoformat()
        conn.execute("UPDATE event_log SET agent_status = 'pending_retry'"
                     " WHERE agent_status = 'escalated' AND escalated_at < ?", (deadline,))
        # **跨日沉底事件必须显式收尾**（v0.2.94）。
        # `poll()` 只查 `trade_date = 今天`，所以前一天剩下的 `new` 事件
        # **永远不会再被取出**——它们既不 `done` 也不 `suppressed`，
        # 就这样停在"待处理"上。`jobs/cleanup.py` 要 30 天后才删，
        # 期间任何按 `agent_status` 做的统计（比如"今天有多少事件没处理"）
        # 都会读到一批永远不会动的僵尸行。
        #
        # 生产实测：shadow 观测期（11-10~11-17）每天都能积下 1~63 条，
        # 因为 `poll()` 的 shadow 分支**只写 shadow 回合、不改事件状态**。
        # 11-18 关掉 shadow 之后残留归零，但先前那 142 条已经沉底。
        #
        # 标成 `expired` 而不是 `done`：它们**确实没被处理**，
        # 记成 done 会让"处理率"这类口径说谎。
        conn.execute("UPDATE event_log SET agent_status = 'expired'"
                     " WHERE agent_status = 'new' AND trade_date < ?",
                     (self.clock.today(),))
        cutoff = (now - timedelta(hours=CONFIRM_EXPIRE_H)).isoformat()
        conn.execute("UPDATE agent_turn SET pending_status = 'expired'"
                     " WHERE pending_status = 'pending' AND ts < ?", (cutoff,))
        # **这个 commit 是必须的**：抽 `sweep_stale_alarms()` 时顺手把它一起搬走了，
        # 于是上面两条 UPDATE 全部失效——escalated 事件永不回收、确认卡永不过期，
        # 而且没有任何报错（事务在连接关闭时被隐式回滚）。
        # 抽方法时"把 commit 跟着语句一起搬"是很容易踩的坑，加测试钉住。
        conn.commit()

    def sweep_stale_alarms(self, now: datetime) -> int:
        """作废**跨交易日**的 pending 闹钟，返回作废条数。

        闹钟的语义是"过 N 分钟回来看看这个价位"，价位语境当天有效。隔天再跑一遍
        昨天没跑成的回访，看到的是新一天的行情、回答的是昨天的问题——而且会
        **一次性全部到期**：agent 停摆半天后积累的十几条会在同一秒被
        `due_alarms()` 全部取出，连跑十几个回合烧光预算，再推一串过时判断给用户。
        清理任务（`jobs/cleanup.py`）只处理 3 天前的，救不了"昨天积压、今天开盘"
        这个最常见的情形。

        **必须独立于心跳**：放进 `heartbeat_housekeeping()` 里试过，但那个方法只在
        心跳到期时跑——进程在 09:15 启动时 `next_heartbeat` 给的下一跳是 09:17，
        于是最初 2 分钟里作废没发生、闹钟循环却每 2 秒都在跑，昨天的闹钟照样开跑。
        （实测复现：`next_heartbeat_at` 初始为 None → 设成 09:17 → 09:15 这一轮
        `now < next_heartbeat_at`，housekeeping 不执行，而 alarm 循环执行。）
        """
        # 判据是**日期**，不是"过期多久"：闹钟的语境是"哪一天的行情"。
        #   · `due_at` 属于更早的交易日 → 作废（隔天回答的是昨天的问题）
        #   · `due_at` 是今天（哪怕已经迟了一两个小时） → 保留
        #
        # **"迟太久就作废"的写法是错的**（v0.2.90 修）：它会把
        # 「昨天排的、今天 09:20 的回访」在进程 10:30 才拉起时一起杀掉——
        # 那条闹钟的日期是今天、语境完全有效，只是进程晚启动了 70 分钟。
        # 同样的误杀也发生在盘中短暂重启后：09:30 的正常回访在 10:40 恢复时被作废。
        # 那两类恰恰是**最该跑**的，不能和"昨天的陈货"一视同仁。
        #
        # 顺带说明：原来用 `max(当天零点, now - 1小时)` 做阈值时，盘中 `now - 1h`
        # 恒晚于零点，零点那个分支是**死代码**——写着两条判据，实际只有一条在跑。
        today_iso = now.date().isoformat()
        # **必须写原因**（2026-12-11）：生产 7 天内 103 条 `cancelled` 的
        # `cancelled_reason` 全是 NULL —— 能看出"这条没跑"，看不出"为什么"。
        # 作废是静默的（没有通知、没有回合），原因字段是唯一线索。
        cur = self.deps.conn.execute(
            "UPDATE agent_schedule SET status = 'cancelled',"
            " cancelled_reason = '跨交易日作废（到期日早于今天）'"
            " WHERE status = 'pending' AND substr(due_at, 1, 10) < ?", (today_iso,))
        self.deps.conn.commit()
        return cur.rowcount

    def _quota_paused(self, now) -> bool:
        """上游日额度用尽的暂停窗口还没过（v0.2.259）。

        只看进程内水位、不写库：这是"这个端点现在发不出请求"的短期状态，
        重启后自然清零（新的请求会重新遇到 429 并重新进入暂停）。
        """
        until = getattr(self, "_quota_paused_until", None)
        return until is not None and now < until

    def _eod_settled(self, today: int) -> bool:
        """当天的收盘数据**定盘了没**（v0.2.257）。

        原来的守门是 `SELECT 1 FROM daily_bars WHERE date = ? LIMIT 1`——
        「当天有任意一行 bar」。它能被盘中写进来的半成品满足：09:35 的
        gap_heal 回填把 tencent 日线里今天那根（收盘价 = 此刻价）落进
        `daily_bars`（回填侧 v0.2.257 起已不再写今天那根，但守门不能靠别人
        不犯错）。生产实测 2026-12-15 / 12-16：补答在 15:00:00 就发车，
        正文只有 14:40 的板块/广度、个股一个没答，还被标成「以上为收盘数据」。

        判据两条都要：
        ① `job_state['eod.<日>']` 存在 —— `jobs` 的 EOD（含出池）真跑完才写的
           （`eod_job` 与 `startup_recovery` 两条路径都会写）；
        ② 当天至少有一行 bar —— 防御「标记在、数据却空」的异常形态。
        """
        conn = self.deps.conn
        if conn.execute("SELECT 1 FROM job_state WHERE name = ?",
                        (f"eod.{today}",)).fetchone() is None:
            return False
        return conn.execute("SELECT 1 FROM daily_bars WHERE date = ? LIMIT 1",
                            (today,)).fetchone() is not None

    def _answer_missed_alarms(self, now, today: int) -> None:
        """把当天**没跑成**的闹钟，用真实收盘数据合成一条补答。

        2026-11-27：14:32 预算断粮后 19 个闹钟停在 `pending`，问的几乎都是
        "飞利信是否收在 3.9954 上方""涨停家数守没守住 300"——而答案 15:05
        就在库里了。原机制次日按日期作废，**永远没人回答**。

        **不调模型**：`agent/review.py` 直接从日线与快照拼事实清单。零成本、
        可复核，也不会把刚恢复的预算再烧一次。

        幂等：`job_state: review.missed_alarms.<day>` 记过就不再推。
        通道 B 豁免总日上限：这是收尾通知，不该挤占行情提醒的额度。
        """
        conn = self.deps.conn
        key = f"review.missed_alarms.{today}"
        if conn.execute("SELECT 1 FROM job_state WHERE name = ?", (key,)).fetchone():
            return "done"
        rows = conn.execute(
            "SELECT id, target, note FROM agent_schedule"
            " WHERE substr(due_at, 1, 10) = ? AND status = 'pending'"
            " ORDER BY due_at", (now.date().isoformat(),)).fetchall()
        refused = self._schedule_refused_today(today)
        # 已经单独通知过就不再在摘要里重复（v0.2.229 评审 Minor）：15:00-15:05
        # 窗口内两条分支可能先后走到，同一个数字会被用户收到两次。
        refused_unreported = bool(refused) and conn.execute(
            "SELECT 1 FROM job_state WHERE name = ?",
            (f"review.schedule_refused.{today}",)).fetchone() is None
        if not rows:
            # **被拒的回访不能静默**（v0.2.227，评审 P1）：没有 pending 时原来
            # 直接返回 done，而 `agent.schedule.refused.<日>` 全仓无人读取——
            # 模型可能在正文里已经答应"稍后回访"，用户却永远等不到。
            if refused:
                return self._report_schedule_refusals(today, refused)
            return "done"
        # **必须等当日收盘数据定盘**（v0.2.163 起，v0.2.257 收紧判据）：
        # `close_sweep` 在 15:00 就被 `now.hour >= 15` 触发，而 `run_eod` 的定时
        # 是 **15:05**。不等的话补答只能拿到快照广度、正文里一只票都没有，却会
        # 把当天所有闹钟关成"已用收盘数据补答"——用户拿到的是一句涨停家数，
        # 股票一个没答。
        #
        # 原来的守门是「当天有任意一行 bar」，它能被**盘中写进来的半成品**满足：
        # 09:35 的 gap_heal 回填把 tencent 日线里今天那根（收盘价 = 此刻价）落进了
        # `daily_bars`。生产实测 2026-12-15 / 12-16：补答在 15:00:00 就发车，
        # 正文只有 14:40 的板块与广度（还标成「以上为收盘数据」），个股一个没答，
        # `review.missed_alarms.<日>` 还被记成已完成、15:05 之后不再重试。
        # 判据改成 `eod.<日>` 完成标记——它由 `jobs` 的 EOD（含出池）真跑完才写。
        if not self._eod_settled(today):
            return "wait"
        from agent import review

        body, covered = review.build(conn, [r[2] for r in rows], today,
                                     targets=[r[1] for r in rows if r[1]])
        if not body:
            # 日线在、正文却空：数据形态异常，重试也不会变好，别空转。
            return "done"
        pusher = getattr(self.deps, "pusher", None)
        if pusher is None:
            return "wait"
        from agent.decision import TurnDecision

        # 措辞不能替用户下结论（v0.2.163）：没跑成可能是额度用尽，也可能是重启、
        # 上游故障。写死"额度用尽"是在编造原因。
        # **据实说明被什么挡住**（v0.2.198）：这里不能猜（v0.2.163 已明确禁止
        # 写死"额度用尽"——重启、上游故障也会导致没跑成）。但 `cap_skip` 的计数
        # 是**实测证据**：闹钟轮询每被通道 B 日上限挡一次就 +1。
        # 有这个计数才敢说"被额度挡住"，没有就不说——不编原因。
        why = ""
        try:
            cap_row = conn.execute(
                "SELECT value FROM job_state WHERE name = ?",
                (f"agent.cap_skip.alarm_ticks.{today}",)).fetchone()
            if cap_row is not None and str(cap_row[0]).isdigit() and int(cap_row[0]) > 0:
                why = "（通道 B 日上限在盘中就已用满，回访被暂缓）"
            # **被拦下的"无内容便签"也要报**（v0.2.202）：整条正文被校验失败
            # 冲干净时我们不发（那是拿通道 B 的名额推一句用户无从行动的话），
            # 但"没发"必须让用户知道，否则就是看不见的抑制。
            bad_row = conn.execute(
                "SELECT value FROM job_state WHERE name = ?",
                (f"agent.note.unverified.{today}",)).fetchone()
            if bad_row is not None and str(bad_row[0]).isdigit() and int(bad_row[0]) > 0:
                body = (f"{body}今日另有 {int(bad_row[0])} 条提醒因数据未通过校验没有推送"
                        f"（不是漏发，是校验后没剩下可读内容）。")
            # **被排期拒绝的回访也要报**（v0.2.227，评审 P1）：它们不占 pending，
            # 却可能是模型已经答应过的那几次回访。
            if refused_unreported:
                body = (f"{body}另有 {refused} 条回访因排期已满没有排上"
                        f"（模型可能已经答应过回访，这些不会发生）。")
        except Exception:                            # noqa: BLE001 —— 说明文字不该影响推送
            why = ""
        # **只关「确实被这条补答答到」的闹钟**（v0.2.163）：正文最多点名 6 只个股
        # + 3 个指数 + 3 个板块（v0.2.235 起），把 19 条全关会替没答到的那 13 条撒谎。
        # 无代码的闹钟（问广度/家数）只在正文确实带了广度时才算答到。
        covered_set = set(covered)
        has_breadth = "涨停" in body
        to_close = []
        left = []
        for rid, target, note in rows:
            codes_here = set(review.codes_in([note or ""]))
            if target:
                codes_here.add(target)
            if codes_here:
                if codes_here & covered_set:
                    to_close.append(rid)
                else:
                    left.append((rid, target, note))
            elif has_breadth:
                to_close.append(rid)
            else:
                left.append((rid, target, note))
        # **没答到的回访不能静默留到次日**（v0.2.257）：生产 12-15~12-18 每天
        # 3~11 条 pending 就这样被 `sweep_stale_alarms` 以「跨交易日作废」吞掉——
        # 用户既等不到答案，也收不到一句"没答上"。这里在摘要里点名，并在推送
        # 成功后以准确原因关掉（关闹钟必须在推送成功之后，见下）。
        if left:
            labels = []
            for _rid, target, note in left:
                code = target or next(iter(review.codes_in([note or ""])), "")
                if code:
                    labels.append(review.display_name(conn, today, code))
                else:
                    labels.append((note or "").strip()[:14] or "未写标题的回访")
            shown = "、".join(labels[:6])
            if len(labels) > 6:
                shown += f" 等 {len(labels)} 条"
            body = f"{body}\n另有 {len(left)} 条回访这次没能回答：{shown}。"
        decision = TurnDecision(
            kind="speak", speak=True, level="P2",
            body=f"今日有 {len(rows)} 条回访没跑成{why}。{body}")
        # **推送没成功就不能关闹钟**（v0.2.163，Codex 审查发现）：`agent_note`
        # 在通道 B 日上限、ntfy 失败等情况下返回 `None`。原来忽略返回值就把
        # 当天所有 pending 关掉——用户什么都没收到，库里却记成"已补答"。
        seq = pusher.agent_note(decision, None, None, None,
                                exempt_from_total_cap=True,
                exempt_from_channel_b_cap=True,
                critical=True)
        if not seq:
            return "wait"                # 保留 pending，下一轮重试
        with conn:
            if to_close:
                marks = ",".join("?" for _ in to_close)
                conn.execute(
                    f"UPDATE agent_schedule SET status = 'cancelled',"
                    f" cancelled_reason = ? WHERE id IN ({marks})"
                    f" AND status = 'pending'",
                    ("已用收盘数据补答", *to_close))
            if left:
                marks = ",".join("?" for _ in left)
                conn.execute(
                    f"UPDATE agent_schedule SET status = 'cancelled',"
                    f" cancelled_reason = ? WHERE id IN ({marks})"
                    f" AND status = 'pending'",
                    ("收盘补答未覆盖（已在摘要中说明）", *(r[0] for r in left)))
            conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                         (key,))
        return "done"

    def close_sweep(self) -> bool:
        """收盘清扫。**返回 True 才允许记「当天收尾已完成」**（v0.2.163）。

        补答要等当日日线落库，而 `eod` 在 15:05 才写——15:00 这一刻必然"还没好"。
        若此时就把 `agent_close.<日>` 记上，这一天再也不会重试，19 条回访就废了。
        """
        conn = self.deps.conn
        now = self.clock.now()
        today = self.clock.today()
        # **先把当天没跑成的闹钟补答掉**（v0.2.157）：它们问的多是"收盘价守没守 X"，
        # 而收盘数据此刻已经落地。不做的话，次日按日期作废，永远没人回答。
        # **初值必须是 `wait`，不是 `done`**（v0.2.177，审查发现）：原来先赋 `done`，
        # 只有 `_answer_missed_alarms` **正常返回**才被覆盖；它抛异常时 `ready` 仍是
        # `done` → `close_sweep()` 返回 True → `run()` 写下 `agent_close.<日>`，
        # 当天再也不会重试——那 19 条 `pending` 回访次日被静默 `cancelled`。
        # 这正是 v0.2.157 想根治的"永远没人回答"，被自己的初值重新打开了。
        ready = "wait"
        try:
            ready = self._answer_missed_alarms(now, today)
        except Exception:                              # noqa: BLE001
            ready = "wait"                             # 本轮不算完成，下轮重试
            logging.getLogger("agent").warning(
                "盘后回访补答失败（本轮不算完成，稍后重试）", exc_info=True)
        rows = conn.execute(
            "SELECT id FROM event_log WHERE agent_status = 'pending_retry'"
            " AND trade_date <= ?", (today,)).fetchall()
        for (eid,) in rows:
            conn.execute("UPDATE event_log SET agent_status = 'gave_up' WHERE id = ?", (eid,))
            with conn:
                conn.execute(
                    "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision,"
                    " why, fallback, market) VALUES (?,?,?,?,?,?,?,?)",
                    (now.isoformat(), "close", f"收盘清扫 事件={eid}", 0, "gave_up",
                     "收盘未接手", 0, "cn_main"))
        conn.commit()
        return ready == "done"

    def _open_turn_done(self, today_iso):
        return self.deps.conn.execute(
            "SELECT 1 FROM agent_turn WHERE wake_kind = 'open' AND ts >= ?"
            " ORDER BY id DESC LIMIT 1", (today_iso,)).fetchone() is not None

    def _shadow_knocked(self, source: str) -> bool:
        """heartbeat 的 `source` 是否就是**同一个到期时刻**（进程内直接比水位）。"""
        due_at = source.split("due_at=", 1)[-1].strip()
        return due_at == self._shadow_beat_at

    def _shadow_turn(self, wake_kind: str, source: str, *, market=None) -> int:
        """被拦下的非事件唤醒：只记日志，不进入 LLM/推送链路。

        `trigger_id` 只对应 event_log.id，非事件唤醒一律 NULL；来源（含 schedule.id）
        放 digest。幂等按 kind + source：heartbeat 的 source 含**该次到期时刻**，
        所以下一个真实心跳仍有自己的审计行，同一个到期时刻（含容器重启后重算出的
        同一跳）不会重复记账；open 的 source 含交易日。
        """
        conn = self.deps.conn
        digest = f"shadow {wake_kind} {source}"
        row = conn.execute(
            "SELECT id FROM agent_turn WHERE wake_kind = ? AND decision = 'shadow'"
            " AND context_digest = ? LIMIT 1", (wake_kind, digest)).fetchone()
        if row is not None:
            return row[0]
        with conn:
            cur = conn.execute(
                "INSERT INTO agent_turn(ts, wake_kind, trigger_id, context_digest, rounds,"
                " decision, why, fallback, market) VALUES (?,?,NULL,?,0,'shadow',?,0,?)",
                (self.clock.now().isoformat(), wake_kind, digest, SHADOW_WHY,
                 market or _default_market(conn, self.deps.cfg)))
        turn_id = cur.lastrowid
        if wake_kind == "heartbeat":
            self._shadow_beat_at = source.split("due_at=", 1)[-1].strip()
        return turn_id

    def _pending_retry(self):
        rows = self.deps.conn.execute(
            "SELECT id, ts, trade_date, market, kind, scope, target, payload, salience,"
            " escalated, turn_id, agent_status, escalated_at, dedupe_key FROM event_log"
            " WHERE trade_date = ? AND agent_status = 'pending_retry' ORDER BY id",
            (self.clock.today(),)).fetchall()
        from agent.attention import EventRow

        # **payload 不能丢**（v0.2.165）：原来这里写死 `payload={}`，连事件自己的
        # chg / sealed / reason 都没了，行业自然也无从谈起——重试路径上的合并与
        # 上下文渲染都会因此少材料。现在按原样解析，再补行业。
        from agent.attention import attach_industry

        out: list[EventRow] = []
        for r in rows:
            try:
                payload = json.loads(r[7]) if r[7] else {}
            except (TypeError, ValueError):
                payload = {}
            out.append(EventRow(id=r[0], ts=r[1], trade_date=r[2], market=r[3], kind=r[4],
                                scope=r[5], target=r[6], payload=payload,
                                salience=float(r[8]), escalated=int(r[9] or 0), turn_id=r[10],
                                agent_status=r[11], escalated_at=r[12],
                                dedupe_key=r[13] or ""))
        attach_industry(self.deps.conn, out)
        return out

    def _is_trading_day(self, now) -> bool:
        """今天是不是交易日。**读不到就当作"不是"**：宁可少跑一次收尾，
        也不要在周末白烧一轮预算、或往非交易日推消息。

        口径必须与上面的 `should_wake` 一致（`int` 的 `YYYYMMDD`），
        传 `date` 对象会被 `TradingCalendar` 当成别的东西。
        """
        try:
            ymd = int(now.astimezone(SH).strftime("%Y%m%d"))
            return bool(TradingCalendar(self.deps.conn).is_trading_day(ymd))
        except Exception:                              # noqa: BLE001 —— 判不了就是"不是"
            return False

    def _maybe_close_sweep(self, now) -> None:
        """该收尾就收尾——**在"醒着"和"睡着"两条路径上都要调**（v0.2.222）。

        2026-12-07 的生产现场：通道 B 在 09:2x 就用满，闹钟按设计**不认领**、
        留在 `pending`。收盘清扫只写在 `run()` 的「不醒」分支里，而
        `in_session` 到 15:05 才硬停——当时真正漏掉的是 15:00-15:05 这个
        仍在"醒着"的窗口（15:05 之后睡着的分支仍会走到清扫）。

        - 56 条当日闹钟全部停在 `pending`；
        - `review.missed_alarms.20261207` 没写，`agent_close.20261207` 没写；
        - 用户整个下午没有推送，也没有收到"这些回访没跑成"的说明。

        **更正（v0.2.227 评审 P2）**：原来的说明写成「`should_wake()` 看到
        "有到期闹钟"就一直返回 True」——这是错的。`should_wake()` 只看
        `in_session()` 与是否交易日，**根本不看闹钟**。代码本身无害
        （双路径调用 + 双键幂等），但按错误理解去改会改坏。

        所以把它提到两条路径都能走到的地方，并且和 `_close_done` 一样保持
        "没成功就下一轮重试"（失败退避 `CLOSE_RETRY_S`）。

        这个方法自己不抛：收盘清扫失败不该拖死主循环。
        """
        if now.hour < 15 or not self._is_trading_day(now) or self._close_done():
            return
        last = getattr(self, "_close_retry_at", None)
        if last is not None and (now - last).total_seconds() < self.CLOSE_RETRY_S:
            return
        try:
            if self.close_sweep():
                self._mark_close_done()
                self._close_retry_at = None
            else:
                self._close_retry_at = now
        except Exception:                          # noqa: BLE001 —— 下一轮重试
            self._close_retry_at = now
            logging.getLogger("agent").warning("收盘清扫失败（下一轮重试）", exc_info=True)

    def _close_done(self) -> bool:
        """今天收尾做完了没。**只读**，不再顺手把标记写上（v0.2.163）。

        原来是「检查即标记」：第一次问就写入 `agent_close.<日>` 再返回 False。
        于是 `close_sweep()` 里任何一步没成功（15:00 日线还没落库、推送失败、
        抛异常），当天都不会重试——标记已经在了。
        """
        return self.deps.conn.execute(
            "SELECT 1 FROM job_state WHERE name = ?",
            (f"agent_close.{self.clock.today()}",)).fetchone() is not None

    def _mark_close_done(self) -> None:
        self.deps.conn.execute(
            "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
            (f"agent_close.{self.clock.today()}",))
        self.deps.conn.commit()

    async def _once(self):
        now = self.clock.now()
        if self.clock.today() != self._last_day:
            self._last_day = self.clock.today()
            # 预算状态由库推导，跨日自然跟着 `llm_budget` 的 day 走，
            # 不需要在这里复位任何内存变量。
            self.budget_exhausted = False
            self._open_attempts = 0
        if self.next_heartbeat_at is None:
            self.next_heartbeat_at = next_heartbeat(now, self._hb)

        # **醒着也要检查收尾**（v0.2.222）：通道 B 满导致闹钟一直"到期未跑"时，
        # 主循环会永远停在醒着的分支，睡着的分支里的收盘清扫就再也走不到。
        # **放工作线程里跑**（v0.2.227）：清扫含推送，ntfy 默认 10 秒超时，
        # 不该在事件循环线程里做阻塞 I/O。注意 agent 主循环只有 `run()` 一个
        # 协程，`await to_thread` 期间这一轮仍会等它返回——收益是循环线程
        # 不被阻塞调用占住，不是"主循环不等待"（v0.2.228 评审更正）。
        await asyncio.to_thread(self._maybe_close_sweep, now)

        # **`poll()` 必须包住**（v0.2.95 修的 M2）：它排在心跳推进与闹钟循环**之前**，
        # 而且内部 `if not events: return []` 会提前返回。它一旦抛异常
        # （写锁超时/磁盘满，正是它要写 `suppressed`/`escalated` 的时候），
        # `_once()` 整体抛出、被 `run()` 吞掉 → 心跳、闹钟、开盘回合**全部停摆**。
        # 这与 v0.2.93 修的 housekeeping 是同一类错误，只是位置更早、后果更重。
        # 事件处理失败只该影响事件，不该影响调度。
        # **预算耗尽时连 poll 都不做**（v0.2.99，生产实测）。
        #
        # `poll()` 会把事件从 `new` 标成 `escalated`，然后下面每组跑一个回合。
        # 预算耗尽时那些回合必然在预检里返回 `rounds=0, latency_ms=0` 的 error——
        # 白写一行。实测 11-20 14:20:42 一轮 poll 返回 8 组，**同一秒写了 8 行**
        # 空转；这些事件又从 `escalated` 被回收到 `pending_retry`、再失败转
        # `gave_up`，一条事件最多折腾两轮。
        #
        # 更关键的是**状态污染**：跳过 `_run` 但已经标了 `escalated`，
        # 事件就卡在一个"已升级但没人跑"的中间态。不如不 poll——
        # 事件保持 `new`，跨日由 `heartbeat_housekeeping()` 标 `expired`，
        # 语义干净，也不会留下半截状态。
        # **预算判定必须在 poll 之前**（第五轮评审指出原来在 poll 之后，
        # 用的是上一轮的值——重启后第一轮就是 False，门控失效）。
        # **记账坏了要先探活，再决定整轮跳过**（v0.2.167，多代理审查发现）：
        # `_budget_unavailable()` 为真时整轮跳过 → `deduct()` 不被调用 →
        # 清除标志的路径不可达 → 一次写锁抖动就永久停摆，只有手工删键能救。
        # 这里主动探一次（内部按 WRITE_FAILED_PROBE_S 限频），恢复了就照常跑。
        self._maybe_probe_budget()
        self.budget_exhausted = self._budget_exhausted_now()
        # **上游额度用尽时也不 poll**（v0.2.259）：与"预算耗尽"同一条道理——
        # 事件保持 `new`（跨日由 housekeeping 标 expired），不留"已升级但没人跑"
        # 的半截状态；额度恢复后照常处理，不会像 12-18 那样 7 条事件直到收盘
        # 都被打成 gave_up。
        quota_paused = self._quota_paused(now)
        if quota_paused:
            polled = []
        elif self.budget_exhausted:
            # **推一条通知**（v0.2.254）：日志里的 `budget_gap_note` 只有看容器的人
            # 看得到，手机上一个字都收不到（2026-12-16 / 12-17 实测）。
            # 含 ntfy 推送，放工作线程（v0.2.227 同类约定）。
            await asyncio.to_thread(self._notify_budget_exhausted, now)
            # **额度一耗尽就把差距说清楚**（v0.2.186）：否则现象只有"下午忽然不
            # 说话"，而没人知道真实可能才用了一半。每天只喊一次，避免 2 秒一轮刷屏。
            today = self.clock.today()
            if getattr(self, "_gap_noted_day", None) != today:
                note = self.budget_gap_note()
                if note:
                    # **只有真的记下来才标记当天已报**（v0.2.189，codex 评审）：
                    # 原来先打标记再算 note，`budget_gap_note()` 读预算异常时
                    # 返回空串，标记却已经下了——当天的诊断被永久跳过，
                    # 而且异常本身也没有日志。这是典型的新增静默失败路径。
                    try:
                        logging.getLogger("agent").warning("预算额度耗尽：%s", note)
                    except Exception:                  # noqa: BLE001
                        logging.getLogger("agent").warning(
                            "预算诊断日志写入失败", exc_info=True)
                    else:
                        self._gap_noted_day = today
                else:
                    # 算不出诊断时**不记标记**，下一轮再试；但要说一句，
                    # 否则"没诊断"和"没耗尽"看起来一样。
                    logging.getLogger("agent").warning(
                        "预算额度已耗尽，但诊断信息生成失败（下一轮重试）")
            polled = []
        else:
            try:
                polled = self.attention.poll()
            except Exception:                              # noqa: BLE001
                logging.getLogger("agent").warning(
                    "attention.poll 失败（本轮跳过事件）", exc_info=True)
                polled = []
        for group in polled:
            events = sorted(group.events, key=lambda e: e.id)
            group.events = events
            if self.shadow_mode:
                # **与 alarm/open 同级的硬闸**：不能只靠 `poll()` 在 shadow 下返回
                # 空组来实现影子——那个内部实现一旦改动，或者协程被取消前状态已提交，
                # 这里就会真的 `await self._run(...)` 调模型花钱。
                self._shadow_turn(
                    "event", f"组={group.key} 事件={len(events)}",
                    market=getattr(group, "market", None))
                continue
            # **事件回合也过通道 B 额度闸门**（v0.2.248，2026-12-17 生产归因）：
            # `_channel_b_full()` 明确只覆盖心跳/闹钟——「事件回合不走这道门
            # （它们可能是极端行情）」。但生产数据否掉了这个例外的前提：
            # 当天 45 个被「通道 B 日上限」丢弃的事件回合（1.18M 输入 token，
            # 占真实用量 21.8%）**全部**非 critical（显著度 < 0.90），
            # 上午封顶 8 条 09:16 打满后，事件回合整个上午在"花钱生成、立刻丢掉"。
            # 两个真正的例外保留：通道 A（走 `second_segment`，不占 B 额度）与
            # critical 事件（显著度 >= `salience_critical`，拿得到
            # `channel_b_critical_extra`）必须放行。
            # **必须放线程里跑**：`_record_event_cap_skip` 含满额通知（ntfy 10 秒超时），
            # 不能占住事件循环（v0.2.227 同类约定）。
            # **闸门在 poll 之后判断是有意的**：poll 已把事件标成 `escalated`，
            # 拦下时由 `_record_event_cap_skip` 在同一事务里收尾成 `suppressed`，
            # 不留「已升级但没人跑」的半截状态；也不能像预算耗尽那样靠"不 poll"躲开——
            # 那样去重、合批、`effective_threshold()` 的疲劳读数就都拿不到今天的真实分布。
            if group.channel != "A" and not self._group_critical(group):
                full = await asyncio.to_thread(self._channel_b_full)
                if full:
                    await asyncio.to_thread(
                        self._record_event_cap_skip, now, group)
                    continue
            await self._run(self._trigger("event", group=group, events=events,
                                          rounds=event_rounds(self.event_rounds, len(events)),
                                          deadline=self.event_deadline))

        if now >= self.next_heartbeat_at:
            due_at = self.next_heartbeat_at
            # **下一跳最先推进，必须在任何可能抛异常的事之前**（v0.2.90/0.2.93）。
            #
            # `_run` 的顺序是「跑回合 → 记日志 → 推送/确认卡/排闹钟」，任何一步
            # 抛异常都会被 `run()` 吞掉（只发个 alert 继续循环）。原来
            # `self.next_heartbeat_at = nxt` 写在 `await self._run(...)` **之后**，
            # 于是只要日志写成功之后炸一次，下一跳就永远不推进——
            # `now >= next_heartbeat_at` 恒成立，**每 2 秒跑一次心跳回合**。
            # 这与 11-19 那 17998 行是完全相同的形状，只是触发器不同。
            #
            # v0.2.93 又把 `heartbeat_housekeeping()` 挪到它后面：那个方法要写两张表
            # 并 commit，正是"磁盘满/写锁超时"会炸的地方；它一炸，`_once()` 整体抛出，
            # 心跳/闹钟/开盘回合**全部停摆**（虽然不写垃圾行，但比写了更糟）。
            # 家务是"尽力而为"的维护，不该有能力让调度停摆。
            nxt = next_heartbeat(now, self._hb)
            self.next_heartbeat_at = nxt
            # 家务与「下一跳」与影子无关：不做的话影子期 escalated 永不回收、
            # 心跳停摆，两周观测拿到的就是一堆过期事件。
            # **它自己炸了也不能影响调度**：只记日志。
            try:
                self.heartbeat_housekeeping()
            except Exception:                              # noqa: BLE001
                logging.getLogger("agent").warning(
                    "heartbeat_housekeeping 失败（已忽略）", exc_info=True)
            if self.shadow_mode:
                # 影子期不排队 LLM 回合（pending_retry 的事件已被 poll() 拦在 shadow 行里）
                source = f"due_at={due_at.isoformat()}"
                if not self._shadow_knocked(source):
                    self._shadow_turn("heartbeat", source)
            else:
                retry = self._pending_retry()
                # 这些事件的第一次失败已经发生过（状态就是 pending_retry），
                # 本次接手再失败必须转 gave_up——见 journal.record 的注释
                for ev in retry:
                    ev.agent_status = "pending_retry"
                # **心跳回合同样要门控**（第五轮评审 M2）：latch 之后心跳照跑，
                # 每次在预检里立刻失败、写一行 `rounds=0, latency_ms=0`。
                # 按 5 分钟节奏，额度尾巴的两个小时能写 20 行。
                if not self.budget_exhausted and self._channel_b_full() and not retry:
                    # **通道 B 满了就别再调模型**：这次便签无论如何都会被日上限丢掉，
                    # 花钱生成一个注定丢弃的文本是最纯粹的浪费。
                    # 有 `retry` 事件时照跑（那是事件级，可能触发 critical 额外额度）。
                    # **满额通知含推送，放工作线程**（v0.2.227）：`agent_note`
                    # → `ntfy.publish` 默认 10 秒超时，不该在事件循环线程里做
                    # 阻塞 I/O。主循环是单协程，await 期间这一轮仍会等待
                    # （v0.2.228 评审更正；不要据此以为调度不会被延迟）。
                    await asyncio.to_thread(self._record_cap_skip, now,
                                            wake_kind="heartbeat")
                elif not self.budget_exhausted and self._paced_out(now) and not retry:
                    # **心跳让路**：额度花得比时间进度快时，上午的心跳不再消耗预算，
                    # 把额度留给下午的真行情。有 `retry` 事件时照跑（那是事件级）。
                    self._record_paced_skip(now)
                elif not self.budget_exhausted and not quota_paused:
                    await self._run(self._trigger("heartbeat", events=retry,
                                                  rounds=self.other_rounds,
                                                  deadline=self.other_deadline))
            # **回合跑完再按墙钟补正一次**（v0.2.93 修的 M-b）。
            # 上面那个 `nxt` 是用 `_once()` 开头的 `now` 算的，而回合可能跑几分钟
            # （上游慢时单轮 23–31 秒、6 轮回合 3 分钟是常态）。回合结束时 `nxt`
            # 往往已经过期，于是下一轮 `_once()` 立刻又是一次心跳——同一段墙钟里
            # 心跳回合数比原来多 37%~62%，全是白花的 token，还吃掉
            # `AGENT_TURN_CHURN_PER_HOUR` 的余量。
            # `next_heartbeat` 是纯函数、不抛异常，补这一次不会重新引入 S2。
            self.next_heartbeat_at = max(self.next_heartbeat_at,
                                         next_heartbeat(self.clock.now(), self._hb))
            nxt = self.next_heartbeat_at
            if (self.shadow_mode and nxt.isoformat() != self._shadow_beat_at
                    and nxt <= self.clock.now()):
                # **不能排出一个已经到期的下一跳**：盘后（>15:05）next_heartbeat 给的是
                # 次日 09:15，而 `run()` 在 15:06 之后就不再调 `_once()`，那天的结束心跳
                # 永远不到期。影子期这里补一次收尾心跳（同样只记账、不跑模型）。
                self._shadow_turn("heartbeat", f"due_at={nxt.isoformat()}")

        # **预算耗尽就跳过闹钟**：闹钟回合必然在 `run_with_deadline` 的预检里
        # 立刻返回 error（rounds=0、0 毫秒），既不调模型也不产生任何价值，
        # 只会在 `agent_turn` 里留下成千上万行空转记录。
        # 跳过而不是 cancel：闹钟本身是有效的，只是今天没法跑。
        #
        # **注意这里不能 `return`**：下面还有开盘回合的处理。用 early return
        # 会顺手把无关逻辑一起跳过——以后往函数尾部加东西就会踩到。
        # **扫一遍过期闹钟**（最多每 `ALARM_SWEEP_EVERY_S` 一次）。
        # 放在这里而不是 `heartbeat_housekeeping()`：后者只在心跳到期时跑，
        # 进程刚启动的头一两分钟不会执行，而闹钟循环每 2 秒都在跑——
        # 于是昨天的闹钟会先开跑（真实路径复现过）。
        if (self._alarm_swept_at is None
                or (now - self._alarm_swept_at).total_seconds() >= ALARM_SWEEP_EVERY_S):
            self.sweep_stale_alarms(now)
            self._alarm_swept_at = now
        # **每轮都重读一次预算标志**（v0.2.95 修的 S1 后半）。
        # 只在 `_run()` 里做镜像是**死锁**：预算不可用时闹钟循环被跳过、
        # 开盘回合当天已经跑过、心跳还没到期 —— 于是这一轮根本不会 `_run`，
        # 标志永远没机会复位。评审实测就是这个形状。
        # 放在这里（闹钟循环之前）才保证"每轮必然执行一次"。
        # **两个来源必须分开记，不能合成一个变量**（v0.2.95）。
        #  · `_quota_exhausted`：今天的**额度**用完了 —— 当天不可能恢复，
        #    只能跨日复位（`_once()` 开头那处）。
        #  · `_budget_unavailable()`：**记账写库坏了** —— 依赖 30 秒探测自愈，
        #    所以每轮都要重读，不能缓存。
        # 混成一个变量会二选一地出错：缓存它，"记账坏了"就永不复位（S1 的 latch）；
        # 每轮重读它，"额度用完"就会被清掉 —— **而额度用完正是 11-19 事故的成因**，
        # 清掉之后闹钟恢复空转，一天又是上万行。
        # **单轮最多跑 `ALARM_MAX_PER_ONCE` 个闹钟回合**（v0.2.93 修的 M-d）。
        # 按日期作废把"同日迟到"的闹钟都保住了（对：语境有效），但也失去了原来
        # "同日过期 1 小时"顺手提供的泄压：宕机到 13:00 恢复时，上午积压的
        # 十几条会**同一轮全部到期**，`due_alarms()` 的 LIMIT 10 会一口取出 10 条，
        # 单条闹钟回合上限 6 轮、墙钟上限 600 秒——串行 10 条最坏 100 分钟连续回合。
        # 这正是 `sweep_stale_alarms` docstring 里列为"要防的事故"那种形状。
        # 每轮只跑 2 条：积压仍会被消化（每 2 秒一轮），但不会一口气烧光预算。
        # **闹钟也要配速**（v0.2.156）：实测 alarm 回合是**最大的一笔开销**——
        # 近 3 日 275 个 alarm 回合吃掉 719 万 token，是心跳（154 万）的 4.7 倍；
        # 今日 63 个 alarm 回合 235 万 token，平均每个 3.33 轮。
        # 只掐心跳等于没掐：真正把额度烧光的是"自己给自己排的回访"。
        #
        # **不认领、不运行**：闹钟留在 `pending`，等时间进度追上来（`allowed` 随
        # elapsed 增长）自然恢复；到收盘仍未跑的由 `sweep_stale_alarms` 标 gave_up，
        # 用户能看到"今天这些回访没做"，而不是悄悄消失。
        paced = self._paced_out(now)
        # **通道 B 满了，闹钟回合同样是纯浪费**：闹钟便签也拿不到 critical，
        # 额度一满必被丢弃。闹钟本身不认领、不消耗，等明天或额度恢复再跑。
        cap_full = self._channel_b_full()
        # **迟太久（> `ALARM_MAX_LATE_MIN`）的闹钟不再补跑**（v0.2.255）。
        # 实测这是额度闸门的常态副作用：上午 8 条名额 09:35 用满 → 闹钟全被
        # 扣住 → 13:00 / 14:00 窗口重开才放行，56 条已触发闹钟里 35 条迟到
        # 超 2 小时（中位 202 分钟，160 万输入 token），「开盘 6 分钟后看…」
        # 在下午 2 点被回答。它们留在 pending，由 15:05 收盘清扫的
        # `_answer_missed_alarms` 用真实收盘数据补答。
        fresh_from = (now - timedelta(minutes=ALARM_MAX_LATE_MIN)).isoformat()
        due_now = due_alarms(self.deps.conn, now, min_due=fresh_from)
        if cap_full and due_now and not quota_paused:
            # **必须 count_only**：闹钟 2 秒轮询一次，写明细会在一小时内
            # 灌进 1800 行 `agent_turn`，直接越过 watchdog 的空转阈值（1000/小时）。
            # 同心跳：满额通知含推送，放线程里跑（v0.2.227）。
            await asyncio.to_thread(self._record_cap_skip, now,
                                    wake_kind="alarm", count_only=True)
        elif paced and due_now and not quota_paused:
            self._record_paced_skip(now, wake_kind="alarm", count_only=True)
        for alarm in ([] if (self.budget_exhausted or paced or cap_full or quota_paused)
                      else due_now[:ALARM_MAX_PER_ONCE]):
            # **先认领再跑**：不认领的话，60 秒的闹钟回合期间 2 秒后的下一轮会把同一个
            # 闹钟再取出一次，形成重复回合
            if not after_alarm(self.deps.conn, alarm["id"]):
                continue
            if self.shadow_mode:
                # 影子期也要**认领**（上面已认领）并补 fired_turn：否则这条闹钟每 2 秒
                # 到期一次、永远重排；fired_turn 指向 shadow 行，事后能对上号。
                turn_id = self._shadow_turn(
                    "alarm", f"alarm={alarm['id']} due_at={alarm.get('due_at')}",
                    market=alarm.get("market"))
                set_fired_turn(self.deps.conn, alarm["id"], turn_id)
                continue
            await self._run(self._trigger("alarm", rounds=self.other_rounds,
                                          deadline=self.other_deadline,
                                          alarm_id=alarm["id"],
                                          target=alarm.get("target"),
                                          note=alarm.get("note") or ""))

        # 额度不足取消的闹钟合并成一条通知（理由见 `_flush_budget_give_up`）
        # 该通知同样走 ntfy（10 秒超时），放线程里跑（v0.2.227，评审 P1 同类路径）。
        await asyncio.to_thread(self._flush_give_up)

        # **开盘回合也要有次数上限**（v0.2.90 的 S2 同源问题）：
        # `_open_turn_done()` 判断的是"当天有没有 open 行"，而回合若在
        # `journal_record` **之前**就抛异常，那一行永远写不出来 ——
        # `now >= OPEN_TURN_AT` 恒成立，于是每 2 秒重跑一次开盘回合。
        # 与心跳不同，这里没有"下一跳"可以推进，只能用当日尝试次数兜住。
        if ((now.hour, now.minute) >= OPEN_TURN_AT
                and not self._open_turn_done(now.date().isoformat())
                and self._open_attempts < OPEN_TURN_MAX_ATTEMPTS
                # **额度用尽期间不消耗开盘回合的尝试次数**（v0.2.259）：跳过就是
                # 「推迟」，额度恢复后照常跑；消耗掉次数等于把这一天的开盘简报
                # 永久判死。
                and not quota_paused):
            self._open_attempts += 1
            if self.budget_exhausted:
                # **开盘回合也要门控**（v0.2.100）：额度用完时它同样只会在预检里
                # 立刻失败、写一行 `rounds=0, latency_ms=0`。一次只有一行，
                # 但没有任何价值，而且正是这套记录形状。
                pass
            elif self.shadow_mode:
                self._shadow_turn("open", f"trade_date={now.date().isoformat()}")
            else:
                await self._run(self._trigger("open", rounds=self.other_rounds,
                                              deadline=self.other_deadline))

    async def run(self):
        while True:
            now = self.clock.now()
            # **唤醒判定撞上写锁不能让进程退出**（v0.2.246，2026-12-16 15:05 实测）：
            # `conn_factory()` 原来在 try 之外，EOD 长事务持锁超过 busy_timeout 时
            # `sqlite3.OperationalError: database is locked` 直接把进程带走、
            # 靠 docker restart 拉起（restarts=1）。瞬时锁冲突下一轮重试即可。
            try:
                with closing(self.deps.conn_factory()) as conn_tmp:
                    awake = should_wake(conn_tmp, now)
            except Exception:                              # noqa: BLE001
                logging.getLogger("agent").warning(
                    "唤醒判定失败（下一轮重试）", exc_info=True)
                await asyncio.sleep(LOOP_EVERY_S)
                continue
            if not awake:
                # **非交易日不做收盘收尾**（v0.2.180，生产审查）：判据原来只有
                # `now.hour >= 15`，于是周六周日也在跑 `close_sweep()` 并写下
                # `agent_close.<日>`——生产里 20261121/22/28/29 四个周末日全有标记，
                # 每次都在白烧一轮（`eod` 那边自己是按交易日跳过的，这里漏了）。
                # 一旦某个周末模型真的开口，就会在非交易日推送分析。
                # 清扫含推送，放线程里跑（v0.2.227，评审 P1）。
                await asyncio.to_thread(self._maybe_close_sweep, now)
                time.sleep(SLEEP_OUT_OF_SESSION_S)
                continue
            try:
                await self._once()
            except Exception as exc:                # noqa: BLE001 —— 主循环不能死
                if getattr(self.deps, "alert", None) is not None:
                    self.deps.alert("agent_main_crash", f"agent 主循环异常：{exc}", "P1")
            await asyncio.sleep(LOOP_EVERY_S)


def main(conn_factory=None, clock=None, every_s: int = 30) -> None:
    """agent 进程入口（批2 替换空壳）。"""
    import os as _os

    _setup_logging()
    # 交易日历过期不会报错，只会把"工作日的法定假日"当交易日空跑（v0.2.170）
    try:
        from core.clock import calendar_stale_reason as _stale

        _why = _stale((clock or SystemClock()).now())
        if _why:
            logging.getLogger("agent").warning("交易日历：%s", _why)
    except Exception:                                  # noqa: BLE001 —— 提醒不能挡住启动
        pass

    from core.db import make_conn_factory as _mcf
    from core.db import migrate as _migrate
    from core.config import load_config as _lc
    from llm.budget import Budget as _B
    from llm.client import LlmClient as _LC
    from llm.tools import ToolRegistry as _TR
    from notify.dispatcher import Dispatcher
    from notify.ntfy import NtfyClient

    # **迁移只在启动做一次**（v0.2.246，2026-12-16 15:05 崩溃的根因）：
    # `run()` 每 2 秒调一次 `conn_factory()`，之前用的是默认 `migrate_each=True`，
    # 每个 schema 文件都 `BEGIN IMMEDIATE`——EOD 长事务持锁超过 busy_timeout 时
    # 建连接直接抛 `database is locked`，把 agent 进程带走（restarts=1）。
    conn_factory = conn_factory or _mcf(migrate_each=False)
    clock = clock or SystemClock()
    conn = conn_factory()
    _migrate(conn)
    cfg = _lc()

    # **LLM 没配好别等到第一次调模型才炸**（v0.2.170）：放在 cfg 之后，
    # 否则 `_lc` 还没导入，异常会被 except 吞掉——看起来"加了检查"其实从不出声。
    try:
        from core.config import llm_config_problems as _llm_problems

        for _why in _llm_problems(cfg):
            logging.getLogger("agent").warning("LLM 配置：%s", _why)
    except Exception:                                  # noqa: BLE001 —— 提醒不能挡住启动
        pass

    from mcp.westock import WestockMcp

    westock = WestockMcp()                       # env 缺失时降级，工具照常返回 mcp_unavailable
    ntfy = NtfyClient(cfg.notify.ntfy_url, cfg.notify.topic, _os.environ["NTFY_TOKEN"])

    from agent.push import AgentPusher

    pusher = AgentPusher(conn, ntfy, cfg, clock)
    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=_LC(cfg),
                budget=_B(conn, "agent", cfg.llm.budget.agent, clock=clock),
                tools=_TR(conn, cfg, clock, mcp=westock),
                render=lambda t: render_trigger(t, conn, clock, cfg),
                pusher=pusher, westock=westock)
    deps.conn_factory = conn_factory
    deps.dispatcher = Dispatcher(conn, ntfy, cfg, clock)
    deps.alert = deps.dispatcher.alert
    # LLM 故障转移落账（与 api 同一份实现）：agent 才是真正跑模型的地方，
    # 只让 api 注册的话，凌晨/盘中 agent 静默切换时依然没人知道。
    from llm.client import set_failover_sink
    from llm.failover import record as _record_failover

    set_failover_sink(lambda info: _record_failover(
        conn, info, clock.today(), deps.dispatcher))

    boss = AgentMain(deps, clock)
    # **心跳必须有**：compose 跑的是 `python -m agent.main`。没有心跳线程，
    # watchdog 会在 120 秒后判 agent_down；而且首页「最后活动」与预算抑制都读它。
    Heartbeat(conn_factory, service=heartbeat_service(), every_s=every_s, clock=clock,
              detail_provider=boss.beat_detail).start()
    # **`run()` 是协程**：不 `asyncio.run` 的话这里只是建了个协程对象，
    # 进程立刻退出，容器反复重启，而所有单测都绿。
    asyncio.run(boss.run())


if __name__ == "__main__":
    main()
