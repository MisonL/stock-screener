"""watchdog：api 每 30 秒检查 `jobs` / `agent` 的心跳（§7.6.4、D9）。

四条容易写错的边界，逐条钉死：

1. **维护模式早退是第一条**：回填 / 备份 / 演练期间不判，否则每次维护都发 P0。
2. **只在盘中窗口 + 交易日判**：只判时刻不判交易日，周末与长假每天两次 P0
   「盘中监控已停止」，手机被自己刷爆。
3. **周期 30 秒**（不是 60）：验收承诺「stop 后 3 分钟内收到 P0」，60 秒周期 + 180 秒阈值
   的最坏时延是 239 秒，卡在临界点上。
4. **同类告警 30 分钟内只发一次，且只认 `accepted`**：把 failed 也算作「已告警」，
   ntfy 故障期间后续重试会全部跳过，组合故障下手机一条都收不到。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from core.clock import SH, TradingCalendar

AlertKind = Literal["agent_down", "jobs_down", "agent_stalled", "llm_down",
                    "agent_churn", "budget_under_reserved"]

STALE_S = 120                  # 心跳超过这么久没更新 → 判死
CHECK_EVERY_S = 30             # 与 api/main.py 的调度周期一致
REPEAT_S = 1800                # 同类告警 30 分钟内不重复
AGENT_TURN_STALE_S = 15 * 60   # agent_turn 超过 15 分钟没有新行 → 调度卡死（规则 3）
#: **非交易时段的判死阈值**（v0.2.209）。盘中用 STALE_S=120 秒，因为 tick 每秒在跑、
#: 心跳理应 30 秒一刷；夜里没有 tick，心跳仍是 30 秒一刷，但没必要用 2 分钟这么紧——
#: 放宽到 30 分钟，只回答一个问题：**jobs 这个容器还活着吗**。
#:
#: 为什么必须在非交易时段也看：2026-11-24 那次备份丢失、以及夜里的重启事故，
#: 全都发生在 `in_watch_window()` 之外。原来的行为是"非盘中直接 return []"，
#: 等于每天十几个小时里，唯一会喊的人（api）主动闭眼。
OFFHOURS_STALE_S = 30 * 60
#: 回合数暴增的判据：滚动一小时内超过这么多个回合就报（规则 5）。
#:
#: 这个值改过两次，两次都是**样本选错了**，记下来免得再犯：
#:
#: 第一版写 50。依据是 11-10~11-18 六个正常交易日（逐小时峰值 27~48、
#: 滚动一小时最大 50）。**50 就是正常日最忙那一小时本身**，等于拿踩线当阈值。
#:
#: 第二版写 200。看着有 4 倍余量——但只量了正常日。11-20 是暴跌日，
#: 下跌家数 5400+，模型每 2~6 分钟就排一条回访闹钟，45 分钟建了 96 条，
#: 实测滚动一小时 **169 个回合**，离 200 只剩 16% 余量，再忙一点就误报。
#: **暴跌日恰恰是模型最活跃、最该被监控的一天，不能在那天误报。**
#:
#: 现在取 1000：
#:   · 正常日峰值 50     → 20 倍余量
#:   · 暴跌日峰值 169    → 5.9 倍余量
#:   · 事故日 17998      → 1/18
#: 真实故障与合法忙碌之间隔着两个数量级，1000 落在中间，怎么抖都掉不到一起。
AGENT_TURN_CHURN_PER_HOUR = 1000

#: 短窗快线：最近 5 分钟超过这么多个回合就报（与上面的滚动一小时**并联**）。
#:
#: 为什么需要第二条判据：滚动一小时是**累计量**，低速 runaway 发现太晚。
#: 比如每分钟 20 个（≈4800/日，已是正常日 131 行的 **36 倍**），
#: 要跑满 **48 分钟**才越过 1000 线；而 `_alert` 还有 `REPEAT_S=1800` 去重，
#: 真正推出去可能已经一小时后。
#:
#: 实测基线（生产 11-20 暴跌日，每 5 分钟窗口）：**合法**峰值约 20 个回合
#: （正常日同一窗口 5~8 个）。取 120 = 合法峰值的 6 倍。
#:
#: **注意这个值确实被顶到过 114**——但那 114 里有 **105 个是 v0.2.96 的回归**：
#: 额度尾巴上"请求超出剩余额度"被当成可重试错误，35 条闹钟各退回 3 次。
#: v0.2.97 改成直接取消之后，这段噪声消失。也就是说 114 不是"合法忙碌逼近阈值"，
#: 而是**快线差点抓住一个真 bug**——留在这里作为阈值不该再调低的证据。
AGENT_TURN_CHURN_PER_5MIN = 120

#: 预扣预算相对**真实用量**的余量下限（v0.2.103）。
#:
#: 预算是硬上限：低估会让真实花费突破额度，而扣减没有退款路径。所以
#: `agent/loop.py::CHARS_TO_TOKENS` 是**实测校准**出来的（0.7，对 11-20 的
#: 实测最大 0.530 token/字符留 32% 余量），不是拍脑袋。
#:
#: 但样本之外永远可能更糟——中文密集的长段落 token/字符 会高于 JSON 密集的。
#: 这条规则就是这个风险的探针：取最近 N 次 attempt 的
#: `real_in / reserve_in` 中位值，超过本阈值就说明**预扣快不够了**，
#: 该把系数调高。它不会自动改系数（钱的事不自动决定），只负责别让它悄悄漂。
BUDGET_RESERVE_MARGIN_MIN = 0.85
BUDGET_MARGIN_WINDOW = 50


def in_watch_window(now: datetime) -> bool:
    """盘中窗口：09:15–11:30 与 13:00–15:05（午休不算）。"""
    hm = now.astimezone(SH).strftime("%H:%M")
    return "09:15" <= hm <= "11:30" or "13:00" <= hm <= "15:05"


def check(conn, clock, dispatcher, *, cfg=None, agent_turn_stale_min: int | None = None) -> list[str]:
    """返回本次判定出的告警种类（已发出）。顺序恒为 `agent_down` → `jobs_down`。"""
    # ① 维护模式：回填/备份/演练期间一律不判
    from core.maintenance import is_on as _maintenance_on
    if _maintenance_on(conn, clock):
        return []

    now = clock.now()
    if not in_watch_window(now):
        # **非盘中不再直接闭眼**（v0.2.209）：只做一条最粗的活性判断——
        # jobs 心跳还在不在。超时阈值放宽到 30 分钟，误报概率极低；
        # 而"整个容器夜里死了没人知道"是这个系统最贵的一种静默失败。
        fired: list[str] = []
        jobs_beat = _beat(conn, "jobs")
        jobs_age = _age_s(jobs_beat, now)
        if (jobs_age is not None and jobs_age > OFFHOURS_STALE_S
                and _alert(conn, clock, dispatcher, "jobs_down",
                           f"jobs 心跳已 {int(jobs_age // 60)} 分钟未更新（非交易时段）",
                           now)):
            fired.append("jobs_down")
        return fired
    try:
        if not TradingCalendar(conn).is_trading_day(clock.today()):
            return []
    except (LookupError, ValueError):
        return []

    fired: list[str] = []

    # **缺失心跳也算死**：原来 `age is None`（从没写过心跳）直接跳过——
    # 新库/首次部署时 agent 与 jobs 根本没有心跳行，watchdog 永远静默。
    # 但要给启动留宽限：首次检查只记时间戳，超过 STALE_S 仍无心跳才报，
    # 否则每次重启后的头两分钟都会误报。
    missing_ok = _grace_elapsed(conn, now)
    agent = _beat(conn, "agent")
    agent_age = _age_s(agent, now)
    if (agent_age is None and missing_ok) or (agent_age is not None and agent_age > STALE_S):
        if _alert(conn, clock, dispatcher, "agent_down", "agent 进程无响应", now):
            fired.append("agent_down")

    jobs = _beat(conn, "jobs")
    jobs_age = _age_s(jobs, now)
    # 规则 3（§7.6.4）：**agent 心跳正常但 `agent_turn` 15 分钟无新行** → 调度卡死。
    # 心跳还在、回合不出 = 最隐蔽的故障：进程活着，但从没说也没记。
    # **用 agent_age 判健康，不能用「本次是否发了告警」**：agent_down 可能因为
    # 30 分钟去重而没发出来，那不代表进程是活的——否则会对着一个死进程喊「心跳正常」。
    agent_healthy = agent_age is not None and agent_age <= STALE_S
    if agent_healthy and not _budget_exhausted(conn):
        turn_age = _last_turn_age(conn, now, first_check=_first_check(conn))
        if turn_age is not None and turn_age > AGENT_TURN_STALE_S:
            if _alert(conn, clock, dispatcher, "agent_stalled",
                      f"agent 心跳正常但 {int(turn_age // 60)} 分钟没有回合", now,
                      level="P1"):
                fired.append("agent_stalled")

    # 决定 B3：**连续 N 个回合都 timeout/error** → LLM 不可用（P0）。
    # 只看「连续」：中途成功一次就清零。放在这里而不是 agent 进程内，是因为
    # agent 自己挂掉时也需要有人（api）替它说出来。
    if _llm_down(conn, cfg, now) and not _budget_exhausted(conn):
        if _alert(conn, clock, dispatcher, "llm_down", "LLM 连续不可用", now):
            fired.append("llm_down")
    elif not _budget_exhausted(conn):
        # **恢复也要说一声**（v0.2.236）：报过 P0 却一直沉默，用户分不清
        # 「修好了但没消息」和「还坏着但没人管」。P2，不响铃。
        recovered_min = _llm_recovered(conn, now)
        if recovered_min is not None and _alert(
                conn, clock, dispatcher, "llm_recovered",
                f"此前报的「LLM 连续不可用」已恢复（距上次告警约 {recovered_min} 分钟）",
                now, level="P2"):
            fired.append("llm_recovered")

    # 规则 5：**回合数暴增 = 空转死循环**（v0.2.85）。
    #
    # 2026-11-19 实测：`release_alarm()` 把失败的闹钟退回 `pending`，而 `_once()`
    # 每 2 秒轮询一次、`due_alarms()` 返回所有 `due_at <= now` 的行——一条已过期的
    # 闹钟陷入「到期 → 认领 → 失败 → 退回 → 2 秒后又到期」的死循环，一直转到收盘。
    # 全天写了 **17998 行** `agent_turn`（正常日 78–131 行）。
    #
    # **为什么原有四条规则一条都没报**：`agent_down` 看心跳（进程活得好好的）、
    # `agent_stalled` 看"很久没有回合"（恰恰相反，回合多得离谱）、
    # `llm_down` 看连续失败（每个空转回合都是 `error`，确实"连续失败"——
    # 但它在 11:24 报过一次后进入 30 分钟去重，而空转是"看起来在干活"，
    # 从"连续失败"升级成"疯狂失败"没有任何人察觉）。
    #
    # 这类故障的特征是**量级异常**，所以判据也必须是量级。
    # **必须有上界 `ts <= now`**：没有它就不是"滚动一小时"，而是"这一小时之后的所有
    # 行"。实时运行时 `now` 就是当下，看不出区别；但只要 `now` 是注入的
    # （回放/干跑/测试用 `FixedClock`），统计量就会把"未来"算进来——实测干跑
    # 11-18 14:30 得到 18066，而正确的窗口值是 45。这种错在线上永远不触发，
    # 却会让所有离线排查得出相反结论。
    window_start = (now - timedelta(hours=1)).isoformat()
    recent = conn.execute(
        "SELECT count(*) FROM agent_turn WHERE ts > ? AND ts <= ?",
        (window_start, now.isoformat())).fetchone()[0]
    # **这里刻意不加 `_budget_exhausted(conn)` 的例外**——虽然另外两条规则都加了。
    # 理由反过来想就清楚：预算耗尽能解释「没有回合」「没有成功回合」，
    # 但它**解释不了「一小时内 18000 个回合」**。恰恰相反，这次事故的根因
    # 就是预算耗尽后闹钟无限重试：预检立刻返回 error → 回合记账 → 闹钟退回 →
    # 2 秒后再来。也就是说 `budget_exhausted` 是**这个故障的因**，不是免报的理由。
    # 加上这个 gate 就等于「最该报的那种空转恰好被永久静音」。
    if recent > AGENT_TURN_CHURN_PER_HOUR:
        if _alert(conn, clock, dispatcher, "agent_churn",
                  f"最近一小时内 {recent} 个回合（正常日约 50、暴跌日约 170，"
                  f"阈值 {AGENT_TURN_CHURN_PER_HOUR}），疑似空转死循环", now):
            fired.append("agent_churn")

    # **短窗快线**：累计量对低速 runaway 太迟钝，5 分钟窗口先报。
    short_start = (now - timedelta(minutes=5)).isoformat()
    burst = conn.execute(
        "SELECT count(*) FROM agent_turn WHERE ts > ? AND ts <= ?",
        (short_start, now.isoformat())).fetchone()[0]
    if burst > AGENT_TURN_CHURN_PER_5MIN:
        if _alert(conn, clock, dispatcher, "agent_churn",
                  f"最近 5 分钟 {burst} 个回合（正常日约 5~8、暴跌日峰值约 20，"
                  f"阈值 {AGENT_TURN_CHURN_PER_5MIN}），疑似空转死循环", now):
            fired.append("agent_churn")

    # **预扣余量探针**：真实用量逼近预扣值时报警（v0.2.103）。
    # 系数是按 11-20 的实测校准的；样本之外若出现中文更密集的回合，
    # `real_in / reserve_in` 会升高。中位值超过 BUDGET_RESERVE_MARGIN_MIN
    # 说明余量已经不足以覆盖波动，该调高 `CHARS_TO_TOKENS` 了。
    # **必须限定 `pool='agent'`**（第六轮评审 S1）：chat 池的 real/reserve 比
    # 与 agent 池不同（它历史更短、正文占比更高），混进来会把中位值往下拉，
    # 于是 agent 真的低估时反而报不出来——而这是这次改动**唯一**的运行时钱粮守卫。
    #
    # **`ts <= now` 上界**（评审 L1）：churn 规则当初就是踩了这个坑才加的注释。
    # 离线回放/干跑时有"未来"的行，不加会把复盘结论带偏。
    margin_rows = conn.execute(
        "SELECT real_in, reserve_in FROM token_audit"
        " WHERE pool = 'agent' AND real_in > 0 AND reserve_in > 0 AND ts <= ?"
        " ORDER BY id DESC LIMIT ?", (now.isoformat(), BUDGET_MARGIN_WINDOW)).fetchall()
    if len(margin_rows) >= BUDGET_MARGIN_WINDOW // 2:
        ratios = sorted(r[0] / r[1] for r in margin_rows)
        median_ratio = ratios[len(ratios) // 2]
        if median_ratio > BUDGET_RESERVE_MARGIN_MIN:
            if _alert(conn, clock, dispatcher, "budget_under_reserved",
                      f"最近 {len(ratios)} 次调用的真实用量已达预扣的 "
                      f"{median_ratio * 100:.0f}%（阈值 "
                      f"{BUDGET_RESERVE_MARGIN_MIN * 100:.0f}%），"
                      f"预算余量不足，请调高 agent/loop.py::CHARS_TO_TOKENS", now):
                fired.append("budget_under_reserved")

    # 心跳本身断了就只判心跳：心跳陈旧时 `loop_last_tick_at` 必然也旧，
    # 两个判据同时命中只会让文案在「进程死了」和「循环卡了」之间反复横跳。
    loop_at = _loop_ts(jobs, now) if jobs_age is not None and jobs_age <= STALE_S else None
    # **午休不算停摆**（v0.2.239）：快照循环在 11:30–13:00 不推进是正常的。
    # 2026-12-15 13:00:02 生产实测一条 `jobs_down（循环未推进）`：把上午 11:30
    # 的标记算成 90 分钟停摆，13:00:35 就恢复了——用户白挨一次 P0。
    # 与 `_last_turn_age` 同一条规矩：年龄从**本时段起点**算。
    loop_stalled = (loop_at is not None and loop_at > STALE_S
                    and (now - _session_start(now)).total_seconds() > STALE_S)
    if ((jobs_age is None and missing_ok) or (jobs_age is not None and jobs_age > STALE_S)
            or loop_stalled):
        why = "（无心跳）" if jobs_age is None else (
            "（循环未推进）" if loop_stalled else "")
        text = "盘中监控已停止" + why
        if _alert(conn, clock, dispatcher, "jobs_down", text, now):
            fired.append("jobs_down")

    return fired


def _budget_exhausted(conn) -> bool:
    """`agent` 心跳 detail 里的预算耗尽标志。

    **预算耗尽是预期停止，不是调度卡死**：不抑制的话，暴跌日下午每 30 分钟一条误报 P1，
    而正确行为（停下不花额度）看起来跟故障一模一样。
    """
    import json

    row = conn.execute("SELECT detail FROM service_heartbeat WHERE service = 'agent'").fetchone()
    if row is None or not row[0]:
        return False
    try:
        detail = json.loads(row[0]) or {}
    except (TypeError, ValueError):
        return False
    return detail.get("budget_exhausted") is True


def _first_check(conn) -> datetime | None:
    """本进程开始观察的时刻（给"从未产生过回合"这类基线用）。

    **必须也取 `max(持久值, _PROCESS_START)`**（v0.2.198，评审指出）：
    只修 `_grace_elapsed` 等于只修了一半——`_first_check` 仍返回很久以前的
    持久值，于是部署重启后 `agent_turn` 为空（新库/恢复库）时，
    `agent_stalled`（P1）会立刻误报。噪声只是从 `jobs_down` 挪到了隔壁规则。
    """
    row = conn.execute(
        "SELECT value FROM job_state WHERE name = 'watchdog.first_check'").fetchone()
    first = _aware(row[0]) if row and row[0] else None
    if first is None:
        return _PROCESS_START
    return max(first, _PROCESS_START)


def _session_start(now: datetime) -> datetime:
    """本时段起点：09:15 或 13:00（午休分界）。

    agent 在午休与隔夜**不唤醒**，所以「距上一回合多久」必须从**本时段起点**算，
    不能从昨天/上午的最后一回合算。
    """
    local = now.astimezone(SH)
    start_hm = (13, 0) if local.strftime("%H:%M") >= "13:00" else (9, 15)
    return local.replace(hour=start_hm[0], minute=start_hm[1], second=0, microsecond=0)


def _last_turn_age(conn, now: datetime, first_check: datetime | None = None) -> float | None:
    """`agent_turn` 最后一行的年龄，**下限是本时段起点**。

    **从未产生过回合时不能返回 None**：那样规则 3 永远不触发，而「心跳在、一次回合都
    没有」恰恰是最该报的情形。改用启动宽限起点算龄，与 `/api/status` 的
    `agent_turn_stale_min` 同一口径。

    **基线取 `max(最后一回合, 本时段起点)`**：agent 在 11:30–13:00 和隔夜休眠，
    直接用全表 `max(ts)` 会让每个交易日 13:00 首轮就报「100 分钟没有回合」——
    上午的最后一回合本来是正常的，误报会把真故障淹掉。
    """
    # **必须带 `ts <= now` 上界**（v0.2.212）：没有上界时，任何一条"未来"时间戳的
    # 行（容器间时钟偏移、回放/回填导入、手工插数据）都会让 `max(ts)` 指向未来，
    # `now - ts` 变负数 → "很久没有回合"永远不成立 → agent 真卡死了也不报。
    # 同文件 173/190 的 churn 查询早就写了上界，这里三处漏了。
    row = conn.execute("SELECT max(ts) FROM agent_turn WHERE ts <= ?",
                       (now.isoformat(),)).fetchone()
    if not row or not row[0]:
        # 从未产生过回合：用启动宽限起点（**不能**退回时段起点，否则启动 15 分钟后
        # 就报「一次回合都没有」，而那可能只是还没到第一个心跳）
        return None if first_check is None else (now - first_check).total_seconds()
    ts = _aware(row[0])
    if ts is None:
        return None
    # 有回合时基线是 `max(最后一回合, 本时段起点)`：午休/隔夜 agent 不唤醒，
    # 用昨天的最后一回合算龄会让每个交易日开盘首轮都误报。
    return (now - max(ts, _session_start(now))).total_seconds()


#: 这些 `why` 不属于 LLM 层故障，不能算进「连续不可用」（v0.2.236）。
#:
#: 生产实测（近 30 天 20 条 `llm_down` P0，逐条回看前 5 个回合）：
#: - 12-09 13:15:48、12-11 13:13:16 两次的前 5 个回合全是
#:   `decision=timeout, why=轮数用尽`——模型把工具轮数跑满了，回合是正常跑完的，
#:   和「连不上模型」是两件事；
#: - 11-18/11-20/11-27/12-02 的几条前 5 个回合是 `agent 日预算已用完` /
#:   `本次请求超出剩余额度`——本地额度，`_budget_exhausted` 管的是同一条线。
#:
#: `why` 为空时**算** LLM 故障：宁可多报一条真故障，也不把一次真实的连接中断洗白。
#:
#: **匹配必须整条相等，不能用子串**（2026-12-18 生产教训）：`_NON_LLM_WHY` 里的
#: `"额度"` 是模糊子串，而上游 429 的报错原文就带着「已达额度上限」——
#: 09:20:05–09:47:27 共 23 个回合 LLM 全停、7 条开盘板块异动 gave_up，
#: 却因为 why 里含「额度」三个字被当成"本地预算"，27 分钟没报一条 P0。
#: 本地失败写入 `agent_turn.why` 的就是上面前三个**完整文案**（`agent/loop.py` 的
#: `BUDGET_EXHAUSTED_WHY` / `BUDGET_TOO_LARGE_WHY` / `ROUNDS_EXHAUSTED_WHY`；
#: 近 30 天 timeout/error 回合的 why 全空间实测只有这三种短句 + 上游报错原文）。
#: 第四项「通道 B 日上限」是历史审计行的前缀，其行 decision 是 silent/suppressed，
#: 本就进不了 `_llm_failure`，留着只为防御将来有人把它写成 timeout。
#: 整条相等足以区分：上游报错原文（429/503/超时）不会恰好等于这几个短句。
_NON_LLM_WHY = ("轮数用尽", "agent 日预算已用完", "本次请求超出剩余额度", "通道 B 日上限")

#: 规则①的最小故障时长（秒）。1~2 分钟的连接抖动不该打断人。
#:
#: 生产实测（2026-12-14 13:00:39–13:02:30）：Connection error 连发 21 个回合、
#: 自己恢复了，却在 13:01:07 推了一条 P0。真实故障几乎都超过 3 分钟
#: （11-27 的 403 持续数小时、11-19 的回合超时 93 分钟），抖动则在一两分钟内自愈。
_DEFAULT_MIN_SPAN_S = 180


def _llm_failure(decision: str, why: str | None) -> bool:
    """这一回合的失败是否出在 LLM 层（见 `_NON_LLM_WHY`）。"""
    if decision not in ("timeout", "error"):
        return False
    text = (why or "").strip()
    # **整条相等**：本地失败写入的就是完整短句；上游 429 的原文里也可能带
    # 「额度 / 预算」这类词（2026-12-18 实测），子串匹配会把真故障洗白。
    return text not in _NON_LLM_WHY


def _llm_down(conn, cfg, now: datetime) -> bool:
    """LLM 连续不可用（决定 B3）。两个条件**任一成立**即报：

    1. 最近 `consecutive` 个回合**都是 LLM 层失败**，且这一轮故障已经持续
       至少 `min_span_s` 秒；
    2. **这一轮故障**已经持续 `minutes` 分钟：起点是最后一次成功之后的
       第一条 LLM 层失败，期间至少**两次**失败、没有任何成功回合，且最后一次
       尝试还在窗口内（说明仍在重试）。

    判据是「故障持续了多久」，**不是「距上次成功多久」**（2026-12-11）：
    后者会把「一次瞬时超时 + 一个正常的心跳间隔」算成 LLM 不可用——
    心跳 relaxed 档正好 10 分钟一跳，与 `minutes` 的默认值相同，于是任何一次
    超时都可能在下一跳之前凑满 10 分钟。12-11 13:13 的 P0 就是这么误报的：
    13:03:15 成功、13:06:59 部署重启后第一个回合超时、13:15:35 又成功，
    中间没有任何一次重试机会，却已经推了「LLM 连续不可用」。
    所以额外要求「至少两次失败」：一次孤立超时不构成"连续不可用"。

    **规则①原来只看 `decision in (timeout,error)`**（v0.2.236 改）：`轮数用尽`
    和额度类失败也是这两种 decision，于是 12-09/12-11 的 P0 报的是"模型没收敛"。
    现在两条规则都只数 `_llm_failure`；规则①还要求故障真的持续 `min_span_s`
    （默认 180 秒），2 分钟的连接抖动不再推 P0。

    只写第 1 条时，`minutes` 参数不生效：失败次数不够的门槛下，哪怕已经断了半小时
    也不会报。预算耗尽（`budget_exhausted`）不算——那是预期停止。
    """
    try:
        need = int(cfg.agent.llm_down.consecutive)
        span_min = int(cfg.agent.llm_down.minutes)
    except AttributeError:
        return False
    try:
        min_span = int(getattr(cfg.agent.llm_down, "min_span_s", _DEFAULT_MIN_SPAN_S))
    except (TypeError, ValueError):
        min_span = _DEFAULT_MIN_SPAN_S
    if min_span <= 0:
        min_span = _DEFAULT_MIN_SPAN_S
    # **配置笔误不能变成持续 P0**：`consecutive=0/负数` 时下面 `len(rows) < need`
    # 永不成立、`any()` 对空集为 False，会直接判定 LLM 不可用并一直报。
    if need <= 0 or span_min <= 0:
        return False
    last_ok = conn.execute(
        "SELECT max(ts) FROM agent_turn WHERE decision IN ('speak','silent')"
        " AND ts <= ?", (now.isoformat(),)).fetchone()
    last_ok_at = _aware(last_ok[0]) if last_ok and last_ok[0] else None
    # ② **故障起点** = 最近一次成功之后的第一条 LLM 层失败。`last_ok_at` 为 None
    # （从上线起一次都没成功、只零星失败了两次）时就是全部历史里的第一条失败。
    #
    # **基线必须是故障起点，不能是 `last_ok_at`**：用它时"没有尝试"和
    # "一直在失败"在判定上长得一样。也不能每轮从移动窗口里重挑最早失败——
    # 那样最早的失败滑出窗口后基线会跳、门槛重新计时，真故障里告警自己消失
    # （10:10 判 true、10:10:01 变回 false，实测过）。
    fails = conn.execute(
        "SELECT ts, decision, why FROM agent_turn WHERE decision IN ('timeout','error')"
        " AND ts >= ? AND ts <= ? ORDER BY ts",
        (last_ok_at.isoformat() if last_ok_at else "", now.isoformat())).fetchall()
    fails = [r for r in fails if _llm_failure(r[1], r[2])]
    base = _aware(fails[0][0]) if fails else None
    if base is None:
        return False                     # 最近一次成功之后没有 LLM 层失败
    # **基线还要截断到本时段起点**（2026-11-29，PR #6）：agent 在午休与隔夜
    # 不唤醒。若故障起点取到昨天 14:59，开盘后第一条 timeout 就立刻满足
    # 「距上次成功 >= N 分钟」-> 误报 P0，而这条误报会写进 push_log，
    # 随后把真正的那次告警去重压 30 分钟。
    base = max(base, _session_start(now))
    if (now - base).total_seconds() >= span_min * 60:
        # **"还在重试"才算当前故障**：最后一次尝试必须落在窗口内，否则这轮
        # 故障早就没人再试了（进程停了归 `agent_down`/`agent_stalled` 管），
        # 拿十天前的一对失败在重启后立刻报 P0 是另一种误报。
        last_turn = conn.execute(
            "SELECT max(ts) FROM agent_turn WHERE ts <= ?", (now.isoformat(),)).fetchone()
        last_turn_at = _aware(last_turn[0]) if last_turn and last_turn[0] else None
        fresh = (last_turn_at is not None
                 and (now - last_turn_at).total_seconds() <= span_min * 60)
        if len(fails) >= 2 and fresh:
            return True
    # ① 连续 LLM 层失败，且这一轮故障已经持续 `min_span`
    #
    # **时长用 `base`（这一轮故障的起点），不是最近 N 个回合的跨度**：
    # 连不上时重试很密（今天实测 21 个回合 111 秒），最近 5 个回合永远凑不满
    # 3 分钟，真故障要拖到规则②的 10 分钟才报；而按故障起点算，
    # 抖动（一两分钟就自愈）同样被挡住。
    if (now - base).total_seconds() < min_span:
        return False
    rows = conn.execute(
        "SELECT ts, decision, why FROM agent_turn WHERE ts <= ? ORDER BY id DESC LIMIT ?",
        (now.isoformat(), need)).fetchall()
    if len(rows) < need:
        return False
    if any(not _llm_failure(r[1], r[2]) for r in rows):
        return False
    return True


def _llm_recovered(conn, now: datetime) -> int | None:
    """刚报过 `llm_down`、之后又成功过 → 返回「中断约几分钟」，否则 None。

    P0 推出去之后用户只知道"断了"，不知道"什么时候好了"。生产实测
    （2026-12-14）：13:01 推 P0、13:02:30 自己恢复，从此再没有一条消息——
    在"沉默即故障"的系统里，恢复也该说一声。P2（ntfy priority 3）不响铃。
    """
    row = conn.execute(
        "SELECT max(ts) FROM push_log WHERE kind = 'llm_down'"
        " AND status = 'accepted'").fetchone()
    down_at = _aware(row[0]) if row and row[0] else None
    if down_at is None:
        return None
    elapsed = (now - down_at).total_seconds()
    # 隔夜的告警不再追（重启后补一条「8 小时前的故障已恢复」没有信息量）
    if elapsed < 0 or elapsed > 6 * 3600:
        return None
    done = conn.execute(
        "SELECT max(ts) FROM push_log WHERE kind = 'llm_recovered'").fetchone()
    done_at = _aware(done[0]) if done and done[0] else None
    if done_at is not None and done_at >= down_at:
        return None                       # 这一轮已经通知过恢复
    ok = conn.execute(
        "SELECT max(ts) FROM agent_turn WHERE decision IN ('speak','silent')"
        " AND ts <= ?", (now.isoformat(),)).fetchone()
    ok_at = _aware(ok[0]) if ok and ok[0] else None
    if ok_at is None or ok_at <= down_at:
        return None                       # 还没有成功回合
    return max(1, int(round((ok_at - down_at).total_seconds() / 60)))


#: **本进程的启动时刻**（v0.2.198）：宽限期必须按"这一个 api 进程起了多久"算。
#: 只用库里的 `watchdog.first_check` 时，它是**跨重启持久**的——api 每次部署都重启，
#: 而那个键停在很久以前，宽限期等于没有。于是每次部署都会误报一条
#: `jobs_down 盘中监控已停止`（P0，2026-12-02 14:54:34 实测），
#: 久而久之对这个 P0 脱敏——真正停摆时也就不当回事了。
_PROCESS_START = datetime.now(SH)


def _grace_elapsed(conn, now) -> bool:
    """首次检查记下时间戳；超过 STALE_S 仍无心跳行才算「真的没起」。

    没有这一步，全新库的第一次检查会立刻报两条 P0。

    **同时以本进程启动时刻为起点**（见 `_PROCESS_START`）：部署时 api 与 jobs
    一起重启，jobs 从"容器停"到"第一次心跳"要几十秒，而 api 的 watchdog 30 秒
    一轮——不重新计时就必然在部署期间误报。取两者中**较晚**的那个做起点，
    真正挂掉的进程在 api 起来 STALE_S 之后照样会被抓到。

    **已知取舍**（v0.2.198，codex 评审提出）：如果 api 自己每隔不到 `STALE_S`
    就崩一次，宽限期会被反复重置，jobs 停摆理论上可以一直漏报。接受这个取舍，
    因为那种情形下 api 已在崩溃循环——Docker healthcheck 会把 api 判 unhealthy，
    `scripts/deploy.py` 的验收和 `compose` 的 `restart` 策略都会先炸出来，
    不依赖这条 watchdog。反过来（不按进程计时）的代价是**每次部署都误报 P0**，
    那是每天都在发生的、确定会让人对告警脱敏的噪声。
    """
    row = conn.execute("SELECT value FROM job_state WHERE name = 'watchdog.first_check'").fetchone()
    if row is None:
        with conn:
            conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES"
                         " ('watchdog.first_check', ?)", (now.isoformat(),))
        return False
    first = _aware(row[0])
    if first is None:
        return True
    start = max(first, _PROCESS_START)
    return (now - start).total_seconds() > STALE_S


def _beat(conn, service: str):
    return conn.execute("SELECT last_beat_at, detail FROM service_heartbeat WHERE service = ?",
                        (service,)).fetchone()


def _aware(value: str | datetime) -> datetime | None:
    """解析成带时区的时刻。**naive 一律按上海时间理解**——naive 与 aware 相减会抛
    `TypeError`，而调用方（lifespan）用 `except Exception: pass` 兜住，结果是
    「心跳全停也不告警」的永久静默。"""
    try:
        ts = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return ts.replace(tzinfo=SH) if ts.tzinfo is None else ts.astimezone(SH)


def _age_s(row, now: datetime) -> float | None:
    if row is None or not row[0]:
        return None
    ts = _aware(row[0])
    return None if ts is None else (now - ts).total_seconds()


def _loop_ts(row, now: datetime) -> float | None:
    """`detail.loop_last_tick_at` 距今多久（秒）。它是 epoch 秒或 ISO 串两种写法都接受。"""
    if row is None or not row[1]:
        return None
    import json

    try:
        detail = json.loads(row[1]) or {}
    except ValueError:
        return None
    value = detail.get("loop_last_tick_at")
    if not value:
        return None                       # None / 0 / 空串 = 循环今天还没推进过，无从判「停滞」
    if isinstance(value, (int, float)):
        # epoch 秒；负值或明显越界（比 now 还晚一天以上）说明是脏数据/上一交易日的值
        age = now.timestamp() - float(value)
        return age if 0 <= age <= 86400 else None
    ts = _aware(value)
    if ts is None:
        return None
    age = (now - ts).total_seconds()
    return age if 0 <= age <= 86400 else None


def _alert(conn, clock, dispatcher, kind: str, text: str, now: datetime,
           level: str = "P0") -> bool:
    """返回是否真的发了（30 分钟内已成功告警 → False）。"""
    cutoff = (now - timedelta(seconds=REPEAT_S)).isoformat()
    recent = conn.execute(
        "SELECT 1 FROM push_log WHERE kind = ? AND status = 'accepted' AND ts > ? LIMIT 1",
        (kind, cutoff),
    ).fetchone()
    if recent is not None:
        return False                        # 30 分钟内已成功告警过，不重复
    # 告警直接由 api 发（§7.6.4）：jobs/agent 挂了还要靠它们转发的设计没有意义
    #
    # **必须看 dispatcher 的返回值**（2026-11-29，PR #6）：它的契约是
    # True = 真的发了一条；False = 被维护模式/去重跳过、**发布失败**（ntfy 挂了）
    # 或演练。原先无条件 `return True`，把"没送达"报告成"已发出" —— 而调用方
    # 按这个结果记录"已经告警过"，真正的故障会被下一次去重压掉。
    # 用 `is not False` 兼容测试里的假 dispatcher（返回 None）。
    return dispatcher.alert(kind, text, level=level) is not False
