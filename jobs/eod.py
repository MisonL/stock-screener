"""每日增量（15:05 快照 append）：把当日快照落成 raw 日线。

一天只做四件事，顺序固定：

1. **快照与入库**：按 600 只/请求拉抓取宇宙（`core.universe.active_codes`，退市股
   不再占位）快照 → 快照时间戳不是今天就整体跳过（非交易日/上游还停在上一个交易日）
   → 每只由快照组装当日 `Bar` → 过
   `Bar.is_placeholder` 的三重门（含时间门：当日 bar 只在 `close_time + 5min` 之后才定盘）。
2. **除权**：`f[4]`（快照前收）与库里上一根 raw 收盘差超过 `universe.price_eps` 即当日除权，
   当日没有 `westock_dividend` 记录时补一条 `source='snapshot_implied'`（**`INSERT OR IGNORE`**：
   Task 22 的盘中路径也写同一个 `(code, ex_date, source)`，两个写者同键值一致，先到者胜）。
3. **停牌与缺口**：当日量为 0 或时间戳停滞 = 停牌，不写 bar；最后一根 bar 早于上一交易日
   且不是停牌 = 缺口，单只 `kline_daily(code, 30)` 补拉。
4. **名称与复权**：名称前缀（`ST`/`*ST`/`S`/`SST`/`退`）变化时关闭旧 `stock_status_history`
   区间、开新区间；对改动过的代码 `rebuild_adj`（新增当日 bar 必须立刻能在 adj 里读到）。

**只 append 当日**，不补历史：历史回填是 `jobs/backfill.py` 的事，两者不同时运行（D18）。
"""
from __future__ import annotations

from bisect import bisect_right

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from core.adjust import rebuild_adj
from core.clock import SH, TradingCalendar, snapshot_is_today
from core.models import Bar
from core.universe import active_codes

# 快照 600 只/请求（§6.1.2.2 的运营值）
CHUNK = 600
# 缺口补拉只取最近 30 根：缺口是「最后一天没落库」，不是重放全历史
GAP_COUNT = 30
# 单次 eod 最多补拉多少只。**必须有上限**：某天 eod 没跑成时，次日
# `last_date != prev_day` 对全宇宙成立，5577 只 × 300ms ≈ 28 分钟，而且
# 这段时间独占 jobs 唯一的限速出口，三循环全部排队。上游被 WAF 封过一次
# （spec:2481「不是 60 秒能恢复的，代价是整条 K 线链路不可用」），
# 无上限补拉正好撞在这个雷上。超出的记 `gaps_deferred`，交给 backfill。
GAP_MAX = 200
# 当日 bar 只有到 close_time + 5min 才是收盘 bar（S-A13）
CLOSE_BUFFER_MIN = 5
# 决定 #8：首次部署按当时状态写一条从上线日（1990-01-01）起的区间
FIRST_DEPLOY_DATE = 19900101
# 停牌日历的回看窗口（D24：近 250 日）
SUSPENSION_DAYS = 250

# 名称前缀 → stock_status_history.st_status。**顺序不能换**（`*ST` 先于 `ST`，
# `SST`/`ST`/`S` 都是「特别处理」的历史写法，数字 F12）。
ST_PREFIXES: tuple[tuple[str, str], ...] = (
    ("退", "delisting"),
    ("*ST", "*ST"),
    ("SST", "ST"),
    ("ST", "ST"),
    ("S", "ST"),
)


@dataclass
class EodReport:
    skipped: bool = False       # 非交易日 / 错日快照 / 时间门未到，整体没做事
    appended: int = 0
    placeholders: int = 0
    exrights: int = 0
    gaps: int = 0
    gaps_deferred: int = 0      # 超过 `GAP_MAX` 被推迟的缺口票数（交给 backfill）
    reused_snapshot: bool = False   # 复用了盘中 market 快照（省掉 10 个请求）
    suspended: int = 0
    stale: int = 0              # 快照是今天的但早于收盘（15:05 拿到 10:00 那份）


def st_status_of(name: str) -> str:
    """名称 → `st_status`（`normal` / `ST` / `*ST` / `delisting`）。"""
    text = (name or "").strip()
    if not text:
        return "normal"
    for prefix, status in ST_PREFIXES:
        if text.startswith(prefix):
            return status
    return "normal"


def run_eod(cfg, reg, conn, clock) -> EodReport:
    """15:05 的每日增量。`reg` 是 `SourceRegistry`，`clock` 是 `Clock`。"""
    today = clock.today()
    report = EodReport()

    codes = active_codes(conn)
    if not codes:
        report.skipped = True                 # 宇宙还没回填，什么也没有可标的
        return report

    today_date = _as_date(today)

    cal = TradingCalendar(conn)
    close_time = cal.close_time(today) or str(cfg.markets.session.close_time)
    now = clock.now()
    if _minutes(now.time()) < _minutes(close_time) + CLOSE_BUFFER_MIN:
        report.skipped = True                 # 时间门：当日 bar 还没定盘
        return report

    # 快照放最后取：只有确定要出 bar 才花请求，且此时已知 close_time（复用判据要用）
    reused = _reuse_market_snapshot(conn, codes, today, close_time, now)
    if reused is not None:
        quotes, source_of = reused
        report.reused_snapshot = True
    else:
        quotes, source_of = _snapshot(reg, codes)

    # **交易日闸必须在拿到快照之后**：复用的缓存行和现拉的结果都要过这一关，
    # 否则非交易日（上游还停在上一交易日）会被当成当天出 bar。
    if not any(q.ts is not None and snapshot_is_today(q.ts, today_date) for q in quotes.values()):
        report.skipped = True
        return report

    prev_day = _prev(cal, today)
    eps = float(cfg.strategy.universe.price_eps)

    changed: set[str] = set()
    suspended: set[str] = set()
    filled: set[str] = set()
    # **两遍共用的尝试配额**：成功与失败都消耗，避免「第一遍没闸门、
    # 失败被两遍各拉一次」把限流保护绕过去（实测 205 只全失败会发 410 次）。
    attempted: set[str] = set()
    reported: set[str] = set()          # 本轮已补拉并计入 gaps 的票，第二遍不再重复补
    last_dates: dict[str, int | None] = {}

    # **联网的缺口补拉必须在写事务之前做完**：
    # `run_eod` 的事务要写几千行，本来就已经跑 1～3 分钟；再把 30 根 K 线的
    # HTTP 塞进事务里，会让 SQLite 的单写者锁被占住更久——并发写者
    # （快照线程、请求记账）等满 busy_timeout 就 `database is locked`，
    # 记账钩子还会把这种失败静默吞掉。
    #
    # 所以分两段：① 事务外判缺口 + 取数（`_fetch_gap_bars`）；
    # ② 事务内只写。判缺口需要「最后一根 bar」和「是否有缺口标记」，
    # 这里先只读地扫一遍，结果供第二段使用。
    # 配额 `GAP_MAX` 在两遍循环里是按 `attempted` 累计的，所以预扫描也要
    # 按同样的上限收集（且顺序一致），否则第二遍会用不到已经取好的数据。
    # **配额在这一步一次定完**，两遍循环只消费这份计划。
    # 早先的写法是预扫描按自己的顺序选前 GAP_MAX，循环里又按另一套条件
    # 重新认领配额——结果预取到的票被写入阶段的配额挡掉（数据白拿），
    # 而真正没请求到的票又没留下待补标记，默认 backfill 还会按旧 ok 跳过它。
    #
    # 优先级照旧：第一遍只处理"快照新鲜且缺口"的票，第二遍处理
    # "快照缺行/陈旧"的票。先按这个顺序排好候选，再按 GAP_MAX 截断。
    gap_plan: dict[str, list | None] = {}
    if prev_day is not None:
        first_pass: list[str] = []
        second_pass: list[str] = []
        for code in codes:
            quote = quotes.get(code)
            if quote is not None and _is_suspended(quote, today_date):
                continue                     # 停牌：今天不会有新 bar
            row = conn.execute(
                "SELECT date FROM daily_bars WHERE code = ? AND date < ? "
                "ORDER BY date DESC LIMIT 1", (code, today)).fetchone()
            last_date = row[0] if row else None
            if last_date is None or last_date >= prev_day:
                continue                     # 没有缺口
            # **停牌/未上市的那天不算缺口**（v0.2.177，审查发现）：这里只用
            # `last_date < prev_day` 判，没有问"这段日子里这只票有没有资格有 bar"。
            # 长期停牌、次新股（上市前）每天都会被记成缺口，吃掉 `GAP_MAX=200`
            # 的补拉配额，把真正需要补的票挤出去；`v0.2.173` 的停牌判定只加在
            # `_defer_gap`/`_clear_gap` 那侧，根因一直留在这里。
            if _suspended_on(conn, code, prev_day):
                continue
            usable_snapshot = (
                quote is not None
                and not _is_stale(quote, today_date, close_time, now))
            (first_pass if usable_snapshot else second_pass).append(code)
        for code in (first_pass + second_pass)[:GAP_MAX]:
            gap_plan[code] = _fetch_gap_bars(reg, code, now)

    with conn:                                # 跨表写入单事务
        for code in codes:
            # 只看到「今天之前」的最后一根：重复跑 eod 时昨天那根仍是除权比对的基准，
            # 拿今天自己的 bar 当天会天天误判一次除权。
            last = conn.execute(
                "SELECT date, close FROM daily_bars WHERE code = ? AND date < ? "
                "ORDER BY date DESC LIMIT 1",
                (code, today),
            ).fetchone()
            last_date, last_close = (last[0], last[1]) if last else (None, None)
            last_dates[code] = last_date

            # **已有缺口标记的票，缺口补上了就要把标记清掉**（v0.2.182，盘中实测）。
            # `_clear_gap` 原来只挂在 `if gapped:`（本遍刚补上 T-1）里面，而
            # `gapped` 只看"最后一根 bar 是否落后"——**中间的空洞永远走不到**。
            # 生产实测 3 条缺口都是中间缺一天（sz002122 缺 20261120、
            # sz002872 缺 20261123、sh603595 缺 20261125），
            # `max(date)` 却都已经是 20261127，所以：
            #   ① EOD 永远发现不了它们（判据只看最后一根）；
            #   ② 标记建立后再没有任何清算出口，`attempts` 也恒为 0；
            #   ③ 今天 16:00 的 cleanup 会以"最老 7 天"推 `gap_backlog`——
            #      这次**不是假告警**，缺口是真的，但系统既没补也没人知道该怎么补。
            if last_date is not None and _gap_repaired(conn, code):
                _clear_gap(conn, code)

            quote = quotes.get(code)
            if quote is None:
                _log(conn, code, 0, "empty", now)
                continue

            _sync_status(conn, code, quote.name, today, prev_day)
            _sync_name(conn, code, quote.name)

            if _is_suspended(quote, today_date):
                suspended.add(code)
                report.suspended += 1
                _log(conn, code, 0, "empty", now)
                continue

            if _is_stale(quote, today_date, close_time, now):
                # 陈旧快照（15:05 拿到 10:00 那份）：量只累计了半天，写成收盘 bar 会把
                # 量能压低、并让 C2 的折算基准永久偏小。记 stale 而不是 suspended——
                # 它今天可能是正常交易的，只是我们这份快照太旧。
                report.stale += 1
                _log(conn, code, 0, "error", now)
                continue

            # 判除权前先补昨日：缺 T-1 时 last_close 是 T-2 的收盘，拿它跟今天的 f[4] 比
            # 会把「正常涨跌 + 缺少一根」误判成除权，写出一个不存在的 snapshot_implied。
            if prev_day is not None and last_date is not None and last_date < prev_day:
                gapped = False
                # **只有第一遍真的会处理它时才消费**：`attempted` 是两遍共享的
                # 配额集，若在"本遍走不下去"的票上先占掉，第二遍就没机会了
                # ——预取到的数据白拿（实测 `sh600080` 被请求但没落库）。
                if code in gap_plan and quote is not None and not _is_stale(
                        quote, today_date, close_time, now):
                    attempted.add(code)
                    bars = gap_plan[code]
                    if bars is None:
                        # **取数失败不是"补成功"**：记错误、留待补标记，不能进
                        # `filled`/`_clear_gap`，否则这只票的历史缺口会从默认
                        # 续跑范围里消失（backfill 见到旧 ok 记录就跳过）。
                        _log(conn, code, 0, "error", now, purpose="gap_backfill")
                        if _defer_gap(conn, code, prev_day, now):
                            report.gaps_deferred += 1
                    else:
                        wrote = _write_gap_bars(conn, bars)
                        if wrote and _has_bar_on(conn, code, prev_day):
                            gapped = True
                        else:
                            # 没补上 T-1：可能上游回空数组，也可能只回更早的旧日线。
                            # **两种都必须记错误 + 留待补标记**——否则默认 backfill
                            # 见到旧 ok 记录就跳过，历史缺口永久丢失。
                            _log(conn, code, 0, "error", now, purpose="gap_backfill")
                            if _defer_gap(conn, code, prev_day, now):
                                report.gaps_deferred += 1
                            if wrote:
                                # 但 bar 已经落库了，**必须让 adj 跟着重建**，
                                # 否则 raw 比 adj 多一根，`_evaluate` 以 no_adj 整只淘汰。
                                filled.add(code)
                elif code not in gap_plan and quote is not None and not _is_stale(
                        quote, today_date, close_time, now):
                    # 第一遍能处理但没进计划 = 配额不够：只留待补标记
                    attempted.add(code)
                    if _defer_gap(conn, code, prev_day, now):
                        report.gaps_deferred += 1
                if gapped:
                    report.gaps += 1
                    _clear_gap(conn, code)
                    filled.add(code)
                    reported.add(code)
                    row = conn.execute(
                        "SELECT date, close FROM daily_bars WHERE code = ? AND date < ? "
                        "ORDER BY date DESC LIMIT 1", (code, today)).fetchone()
                    if row is not None:
                        last_date, last_close = row[0], row[1]
                        last_dates[code] = last_date

            # **只有确认手里的收盘就是 T-1 才敢反推除权**：补拉失败/被上限推迟时
            # `last_close` 还是 T-2 的，拿它跟今天的 `prev_close`（T-1）比，
            # 会把「正常涨跌 + 缺一根」写成一个不存在的除权因子，污染复权价
            # （实测偏低约 1.96%），而复权价正是选股输入。
            comparable = prev_day is None or last_date == prev_day
            if (comparable and last_close is not None and quote.prev_close is not None
                    and abs(quote.prev_close - last_close) > eps):
                if _write_implied(conn, code, today, last_close / quote.prev_close):
                    report.exrights += 1
                    changed.add(code)

            bar = _bar(code, quote, today, source_of.get(code, "tencent"))
            if bar.is_placeholder(today, prev_close=last_close, close_time=close_time, now=now):
                report.placeholders += 1
                _log(conn, code, 0, "empty", now)
                continue

            conn.execute(
                "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (bar.code, bar.date, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount, bar.source),
            )
            report.appended += 1
            # 注意：**不要**把 last_dates 覆盖成 today。缺口检查比的是「追加之前的最后一根」，
            # 覆盖掉就永远看不出 20261028 → 20261030 这种中间空洞（gaps 恒为 0）。
            changed.add(code)
            _log(conn, code, 1, "ok", now)

    # 缺口补拉必须在 rebuild_adj 之前：补进来的 bar 也要进 adj，否则 raw/adj 长度不等，
    # _evaluate 会以 no_adj 把这只票整只淘汰（等于补了个寂寞）。
    # 判据是「有没有**昨天**那根」（上一交易日），不是「有没有今天之前某一根」：
    # 后者会从 9 月一直补到 10 月，把每只票的 30 根重拉一遍。
    if prev_day is not None:
        # **第二遍也要有事务边界**：它不在第一遍的 `with conn` 里。失败分支要
        # `_log` / `_defer_gap`（写库），不开事务就留下一个隐式打开的写事务，
        # 直到下一次 `with conn` 才提交——启动恢复时会把 EOD 自己后面的 marker
        # 写入挡在锁外（database is locked）。
        with conn:
            for code in codes:
                if code in suspended:
                    continue
                # **`filled` 也要排除**：它只可能在第一遍被加进来，但万一以后控制流
                # 改成多遍，缺这一条就会对同一只票反复补拉。
                # **`attempted` 是两遍共用的配额**：第一遍试过的（无论成败）不再试
                if code in reported or code in filled or code in attempted:
                    continue
                last_date = last_dates.get(code)
                if last_date == prev_day:
                    continue
                if code not in gap_plan:
                    attempted.add(code)
                    if _defer_gap(conn, code, prev_day, now):
                        report.gaps_deferred += 1
                    continue
                attempted.add(code)
                bars = gap_plan[code]
                if bars is None:
                    _log(conn, code, 0, "error", now, purpose="gap_backfill")
                    if _defer_gap(conn, code, prev_day, now):
                        report.gaps_deferred += 1
                    continue
                if _write_gap_bars(conn, bars) and not _has_bar_on(conn, code, prev_day):
                    # 部分补数：bar 已落库但 T-1 仍缺 → 记 error/留 pending，
                    # 同时进 `filled` 让 adj 重建（否则 raw/adj 长度不等）。
                    _log(conn, code, 0, "error", now, purpose="gap_backfill")
                    if _defer_gap(conn, code, prev_day, now):
                        report.gaps_deferred += 1
                    filled.add(code)
                    continue
                if not _has_bar_on(conn, code, prev_day):
                    _log(conn, code, 0, "error", now, purpose="gap_backfill")
                    if _defer_gap(conn, code, prev_day, now):
                        report.gaps_deferred += 1
                    continue
                report.gaps += 1
                _clear_gap(conn, code)
                filled.add(code)

    for code in sorted(changed | filled):
        rebuild_adj(conn, code)               # Task 10：新增 bar 必须立刻进 adj
    return report


# ---- 周期任务（jobs/main.py 调度） ---------------------------------------


def fetch_actions(westock, codes, years: int = 10, max_requests: int | None = None):
    """**只取数、不写库**（纯网络）。返回 `({code: [CorpAction]}, 确认集, 回答集)`。

    ​`确认集` = 真的返回了这块数据的代码；`回答集` = 上游回过包的**整块**代码
    （空包也算回答，用于让游标走过"确实没有分红数据"的票）。
    失败返回 `(None, set(), set())`。游标按**回答集**推进：
    限频伪装成空/残缺数据时，没出现的票必须留到下一轮重试。

    单独拆出来是为了让定时任务能「锁外取数、锁内写库」：一次取数要发好几个
    请求、还带退避，放进写锁里会把每秒的 tick 和 30 秒的心跳全堵住
    （参见 `test_members_job_does_not_fetch_inside_the_lock` 记录的那次故障）。
    """
    return westock.batch_dividend(list(codes), years=int(years), max_requests=max_requests)


def store_actions(conn, actions) -> int:
    """把取到的除权事件写库（**只写、不联网**）。同日两源并存时 westock 是真值。"""
    written = 0
    with conn:
        for code, items in actions.items():
            for action in items:
                # 同日两源并存时 westock 是真值：先删掉快照反推的那条，再写官方那条
                conn.execute(
                    "DELETE FROM corporate_actions WHERE code = ? AND ex_date = ? AND source = 'snapshot_implied'",
                    (code, action.ex_date),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO corporate_actions"
                    "(code, ex_date, source, cash_per_share, bonus_ratio, tran_ratio, implied_factor) "
                    "VALUES (?,?,?,?,?,?,NULL)",
                    (code, action.ex_date, action.source, action.cash_per_share,
                     action.bonus_ratio, action.tran_ratio),
                )
                written += 1
    if written:
        # **写完官方除权事件必须立刻重建复权表**：否则在下一次 EOD/回填之前，
        # 所有读 `daily_bars_adj` 的消费者拿到的仍是按旧事件算的价格。
        # 滚动刷新常在 EOD 之后或次日盘前跑，正好卡在这个窗口里。
        # `rebuild_adj(code=…)` 用 `actions_hash` 判断，未变的票会跳过，很便宜。
        for code in actions:
            rebuild_adj(conn, code)
    return written


def refresh_actions(cfg, westock, conn, codes, max_requests: int | None = None) -> int:
    """取数 + 写库一步做完。返回写入行数；取数失败返回 `None`。

    **仅供测试与一次性脚本使用**：它会联网，在生产调度里应改用
    `fetch_actions()` + `store_actions()`，把网络请求放到写锁外面
    （见 `jobs/main.py::_actions`）。用本函数排定时任务会把 tick 堵住。
    """
    actions, _done = fetch_actions(westock, codes, max_requests=max_requests)
    if actions is None:
        return None
    return store_actions(conn, actions)


#: 每轮最多发几个**批次**。上游实测连发 8–10 个请求就限频；停牌那 1 个请求也要
#: 占额度，所以分红只发 4 个批次（4 + 1 = 5，留足余量）。原来取 6，
#: 启动时有相当概率把停牌挤成限频失败，而一次失败要等下周才重试。
#:
#: **注意这是"批次"不是"请求"**：`_fetch_chunk` 内部撞限频还会重试（最多
#: `retries + 1` 次），所以实际请求数上限是 `4 × 3 + 1 = 13`。整轮耗时有
#: `budget_s` 封顶（见 `batch_dividend`），不会无限拖。
ACTIONS_MAX_REQUESTS = 4


def actions_cursor(conn, codes) -> list:
    """按游标取出「本轮要拉的那一段」股票代码。

    全市场 5000 多只、每轮只能发 4 个请求（40 只），一次拉完不可能。
    游标存在 `job_state('refresh_actions.next')`，每轮从上次停下的地方继续，
    走到末尾就从头开始——滚动刷新，循环覆盖全市场。
    """
    codes = sorted(codes)
    if not codes:
        return []
    row = conn.execute("SELECT value FROM job_state WHERE name='refresh_actions.next'").fetchone()
    start_code = str(row[0]) if row and row[0] else codes[0]
    # 游标可能指向已退市的代码：用二分找出第一个 >= 游标的
    lo, hi = 0, len(codes)
    while lo < hi:
        mid = (lo + hi) // 2
        if codes[mid] < start_code:
            lo = mid + 1
        else:
            hi = mid
    if lo >= len(codes):
        lo = 0                                # 到末尾了，从头上绕回去
    return codes[lo:]


#: 同一只票在游标起点**连续**拿不到响应多少轮后，游标顺延一位。
#: 太小会把偶发的限频残缺当成"这只票没有数据"；太大则滑向原来"整个卡死"的形态。
#: 取 3：连续三轮 40 只里只缺它一只，基本可以排除偶发抖动。
STUCK_ROUNDS = 3

_STUCK_KEY = "refresh_actions.stuck"


def _bump_stuck(conn, code: str) -> int:
    """记一次「这只票在起点位又没拿到」，返回累计次数。"""
    raw = conn.execute("SELECT value FROM job_state WHERE name = ?", (_STUCK_KEY,)).fetchone()
    cur_code, n = (raw[0].split(":", 1) if raw and raw[0] and ":" in raw[0] else (None, "0"))
    n = int(n) if n.isdigit() else 0
    n = n + 1 if cur_code == code else 1
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                     (_STUCK_KEY, f"{code}:{n}"))
    return n


def _clear_stuck(conn, code: str) -> None:
    """游标顺利前进时清掉计数（换到别的票时也清）。"""
    raw = conn.execute("SELECT value FROM job_state WHERE name = ?", (_STUCK_KEY,)).fetchone()
    if raw and raw[0] and str(raw[0]).split(":", 1)[0] in (code, ""):
        with conn:
            conn.execute("DELETE FROM job_state WHERE name = ?", (_STUCK_KEY,))


def advance_actions_cursor(conn, codes, pulled, start=None, now=None) -> None:
    """把游标推进到"本轮**连续**确认过的最后一只之后"。

    `pulled` 是**确实收到响应的代码**（`batch_dividend` 的第二个返回值）。
    关键是"连续"：限频时常出现"开头几段正常、中间某段只回 1 只、后面又正常"，
    若按 `max(pulled)` 推进，中间那段没确认的代码就被整段跳过了——要等滚动一整圈
    （约 3 天）才再遇到。

    `start` 是本轮的起点代码（没给就从头算）。换算成"从 start 开始的最长连续前缀"。
    """
    codes = sorted(codes)
    if not codes:
        return
    code_set = set(codes)
    pulled = {c for c in (pulled or ()) if c in code_set}

    # **起点**：显式给了就用它；没给就沿用已保存的游标（不是"从头算"）。
    # 后者是兼容旧的"直接三参调用"：连续两轮调用时，第二轮必须接着第一轮的
    # 结果往后走，而不是回到开头重算。
    if start is None:
        row = conn.execute(
            "SELECT value FROM job_state WHERE name = 'refresh_actions.next'").fetchone()
        cursor = str(row[0]) if row and row[0] else None
        # 游标可能指向已退市代码：用二分找第一个 >= 游标的，与 `actions_cursor` 同口径
        begin = len(codes)
        if cursor:
            i, j = 0, len(codes)
            while i < j:
                mid = (i + j) // 2
                if codes[mid] < cursor:
                    i = mid + 1
                else:
                    j = mid
            begin = i
        if begin >= len(codes):
            begin = 0                    # 游标已经走到末尾：从头开始
    else:
        begin = len(codes)
        i, j = 0, len(codes)
        while i < j:
            mid = (i + j) // 2
            if codes[mid] < start:
                i = mid + 1
            else:
                j = mid
        begin = i if i < len(codes) else 0   # 起点不存在（退市）：从头开始

    if not pulled:
        # **空确认集时游标不动**：留在本轮起点，下次重试同一段。
        # （原来直接归零回 `codes[0]`，等于把已经走过的部分又重头拉一遍。）
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO job_state(name, value) VALUES ('refresh_actions.next', ?)",
                (codes[begin],))
        return

    # **从 begin 往后找最长连续命中，遇到第一个断点就停**——但不能让单只
    # 长期拿不到数据的票把整条游标钉死。
    #
    # 原实现 `if idx == begin: nxt = codes[begin]`（原地不动）只覆盖了
    # "整轮空确认"的情况；实际故障是**首只永远缺失**（限频伪装成空数据、
    # 或该票在上游没有分红数据）：每轮返回 39/40，起点那只始终不在 `pulled` 里，
    # 游标就永远停在那里，后面 5500 多只票一次都不会被请求。
    #
    # 现在按「这只票在起点位连续失败了几次」决定：前 `STUCK_ROUNDS - 1` 轮
    # 原地重试，到第 `STUCK_ROUNDS` 轮让它顺延一位——漏掉的票仍然留在
    # 待重试集合里（下面持久化），下一次滚动到它时还会再来，不会被静默记成完成。
    idx = begin
    while idx < len(codes) and codes[idx] in pulled:
        idx += 1
    if idx == begin:
        stuck = _bump_stuck(conn, codes[begin])
        if stuck < STUCK_ROUNDS:
            nxt = codes[begin]               # 还没到上限：本轮原地重试
        else:
            _clear_stuck(conn, codes[begin])
            nxt = codes[(begin + 1) % len(codes)]   # 卡太久了：顺延一位，别钉死
    elif idx < len(codes):
        _clear_stuck(conn, codes[begin])
        nxt = codes[idx]                     # 停在断点
    else:
        _clear_stuck(conn, codes[begin])
        nxt = codes[0]                       # 整段连续确认到底：回到起点
        # **绕回起点 = 滚完一圈**，记到**独立键** `refresh_actions.cycle_done`：
        # `refresh_actions.last` 有另一个写者（`startup_recovery`，语义是"最近一次
        # 成功推进"），一个键两种含义会互相覆盖。这里只表达"整圈完成"。
        # 不盖的话看不出是否真的恢复；但盖不上也不能算失败。
        #
        # **必须用调用方给的 `now`**（v0.2.198，评审指出）：原来这里写
        # `datetime.now(SH)`，而补跑/回放（`_DayClock` 之类注入假时钟）时
        # 会把真实墙钟写进去——回放 11 月的历史却把完成戳记成今天。
        # 没给 `now` 就不盖（宁可不记，也不写错日期）。
        if now is not None:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value)"
                    " VALUES ('refresh_actions.cycle_done', ?)",
                    (now.strftime("%Y%m%d"),))
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO job_state(name, value) VALUES ('refresh_actions.next', ?)",
            (nxt,))


def store_suspensions(conn, rows, cal=None, codes=None) -> int:
    """把 `(code, start, 复牌日或None)` 落 `suspension_calendar`。

    **必须把复牌日往前推一个交易日**：下游两个消费者（
    `core/strategy/pool.py::_resume_dates` 用 `bisect_right`、
    `jobs/eod.py::resume_dates` 用 `end_date == 上一交易日`）都按
    「`end_date` 是**最后一个停牌日**」来解释。接口给的 `resumptionDate`
    是**实际复牌日**——原样写入会让策略晚一个交易日才识别到复牌，
    `resume_cooldown` 也跟着晚。没有日历时退回"复牌日 - 1 天"这种日粒度近似。
    """
    wanted = None if codes is None else set(codes)
    written = 0
    with conn:
        for code, begin, resumption in rows:
            if wanted is not None and code not in wanted:
                continue
            finish = _last_suspended_day(resumption, cal)
            conn.execute(
                "INSERT OR REPLACE INTO suspension_calendar(code, start_date, end_date) VALUES (?,?,?)",
                (code, begin, finish),
            )
            written += 1
        # **顺手闭合"未定复牌"的旧区间**：只靠本轮快照永远不会闭合，
        # 复牌后的每个交易日都会被当成停牌（见 `_close_resumed_from_bars`）。
        _close_resumed_from_bars(conn)
    return written


def _close_resumed_from_bars(conn) -> int:
    """用**实际成交证据**闭合"未定复牌"的停牌区间，返回闭合条数。

    接口只给"当前正在停牌"的快照：某只票今天复牌后就不在返回里了，
    那条 `end_date IS NULL` 的行永远留着，于是**复牌之后的每个交易日都被算成停牌**
    ——`stock_stats.suspended_250` 虚高、`resume_cooldown` 也永远不会触发。

    闭合依据只能是"复牌后真的有成交"（`daily_bars` 里出现了该股、且日期晚于
    停牌起始日的 bar）。**不能因为"这次快照里没有它就闭合"**：数据源失败、
    请求残缺时同样没有它，那样会伪造复牌日。

    `end_date` 落"最后一个停牌日"= 复牌后第一根 bar 的前一个交易日。
    """
    rows = conn.execute(
        "SELECT code, start_date FROM suspension_calendar WHERE end_date IS NULL"
    ).fetchall()
    if not rows:
        return 0
    closed = 0
    for code, start in rows:
        # **必须有成交量才算"恢复交易"**：停牌期间有的数据源仍会给一根
        # volume=0 / amount=0 的占位 bar（`core/datasource/tencent.py` 接受零量），
        # 拿它当复牌证据会伪造复牌日，且把停牌天数少算——`suspended_250`
        # 偏低会让本该剔除的票留在池里。
        # 只看 volume 不看 amount：部分数据源本来就没有成交额。
        first_bar = conn.execute(
            "SELECT min(date) FROM daily_bars"
            " WHERE code = ? AND date > ? AND volume > 0",
            (code, int(start))).fetchone()
        if not first_bar or first_bar[0] is None:
            continue                    # 还没有可信成交：保持 NULL（仍在停牌/无证据）
        resumed = int(first_bar[0])
        last_suspended = _last_trading_day_before(conn, resumed)
        if last_suspended is None or last_suspended < int(start):
            continue
        conn.execute(
            "UPDATE suspension_calendar SET end_date = ? WHERE code = ? AND start_date = ?",
            (last_suspended, code, int(start)))
        closed += 1
    return closed


def _last_trading_day_before(conn, day: int) -> int | None:
    """`day` 之前最近的一个有 sh000300 bar 的交易日。"""
    row = conn.execute(
        "SELECT max(date) FROM daily_bars WHERE code = 'sh000300' AND date < ?",
        (day,)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _last_suspended_day(resumption, cal) -> int | None:
    """复牌日 → 最后一个停牌日。`None`（未定复牌）原样返回。"""
    if resumption is None:
        return None
    if cal is not None:
        try:
            return cal.prev(resumption)
        except LookupError:
            pass                       # 日历不完整：退回按自然日近似
    return resumption - 1


def fetch_suspensions(westock):
    """**只取数、不写库**（纯网络）。返回 `[(code, start, 复牌日或None)]` 或 `None`。"""
    end = datetime.now(SH).date()
    start = end - timedelta(days=SUSPENSION_DAYS)
    return westock.suspension(start.isoformat(), end.isoformat())


def refresh_suspensions(cfg, westock, conn, codes=None, cal=None) -> int:
    """停牌日历（D24）：一次区间查询落 `suspension_calendar`。

    `codes` 给定时只保留这几只（`jobs/main.py` 传 `stock_meta` 全体，测试传单只）。
    `cal` 是交易日历，用来把复牌日换算成"最后一个停牌日"（见 `store_suspensions`）。

    **会联网**：生产调度里应改用 `fetch_suspensions()` + `store_suspensions()`，
    把请求放到写锁外面（见 `jobs/main.py::_suspensions`）。
    """
    rows = fetch_suspensions(westock)
    if rows is None:
        return None                     # 取数失败（`[]` 才是"今天没人停牌"）
    return store_suspensions(conn, rows, cal=cal, codes=codes)


def resume_dates(conn, cal, today: int) -> set[str]:
    """今天复牌的 code 集合（`universe.resume_cooldown` 的输入）。

    **口径与 `core/strategy/pool.py::_resume_dates` 一致**：
    复牌日 = `end_date` 之后的**第一个交易日**。

    早先这里写成 `end_date == 上一交易日`（严格相等），两个后果：
    ① `end_date` 落在休市日时（旧版本按自然日 −1 写下的遗留数据）永远匹配不到；
    ② 同一个概念在两个模块里有两套算法，改一处忘另一处。
    """
    days = sorted(d for d in cal.days if d <= today)
    if today not in days:
        return set()                       # 今天不是交易日：没人"今天复牌"
    rows = conn.execute(
        "SELECT code, end_date FROM suspension_calendar WHERE end_date IS NOT NULL").fetchall()
    out: set[str] = set()
    for code, end in rows:
        i = bisect_right(days, int(end))
        if i < len(days) and days[i] == today:
            out.add(code)
    return out


def fetch_sector_members(sina) -> list[tuple[str, str, list[str]]]:
    """**只发请求、不碰数据库**：返回 `[(sector, name, members)]`。

    单独拆出来是为了让调用方能「先抓完、再加锁写」——原来 `refresh_sector_members`
    把请求和写库交替做在同一把锁里，抓完几十个板块要好几分钟，把每秒的 tick 和
    30 秒的心跳全堵在锁上（曾经有一次心跳因等锁超过 30 秒被直接跳过）。
    """
    out: list[tuple[str, str, list[str]]] = []
    for sector, name in sina.fetch_sector_list():
        out.append((sector, name, list(sina.fetch_sector_members(sector))))
    return out


def concept_sectors_missing_members(conn, snapshot_sectors, limit: int) -> list[str]:
    """挑出**概念板块里还没有成分股名单**的若干个，用于轮转补齐。

    为什么只补"一部分"：`fetch_sector_list()` 只返回 49 个行业板块（`new_*`），
    而 `/api/sector` 的快照有 221 个（其中 172 个是概念 `gn_*`）。这些概念
    在列表页显示"97 只"，点进去却是**空白**——因为成员名单从没被抓过。
    实测 2026-12-01：`sector_member` 只有 49 个板块的数据。

    为什么不一次抓完：172 个板块 × 每个要分页请求，约 400~500 次调用，
    而当日上游预算已经用掉 2400/3000。所以按天轮转，每天 `limit` 个，
    几天内自然补齐；补齐之后这个函数返回空列表，**不再花任何预算**。

    `snapshot_sectors` 传快照里的板块代码（含 `gn_*`），只补快照里出现的，
    避免为一堆早已下线的概念白花请求。
    """
    have = {r[0] for r in conn.execute("SELECT DISTINCT sector FROM sector_member")}
    # **放弃名单**（v0.2.194）：连续多天抓不到、或上游明确返回空成员的板块，
    # 记在这里**不再重试**。否则一个永久 403 的概念板块会每天消耗分页请求、
    # 每天失败一次，永远是"没补上"的状态，而没人知道为什么。
    skip = _concept_skip_set(conn)
    out: list[str] = []
    for code in snapshot_sectors:
        if not str(code).startswith("gn_"):
            continue                               # 行业那 49 个由每日刷新负责
        if code in have or code in skip:
            continue
        out.append(code)
        if len(out) >= limit:
            break
    return out


def _concept_skip_set(conn) -> set[str]:
    """读出已被放弃的概念板块（`job_state['concept_members.skip']`）。

    读不到就当作空集：**宁可多试一次，也不要因为一次读失败而永久放弃一个板块**。
    """
    try:
        row = conn.execute(
            "SELECT value FROM job_state WHERE name = 'concept_members.skip'").fetchone()
        if not row or not row[0]:
            return set()
        import json

        data = json.loads(row[0])
        return {str(x) for x in data} if isinstance(data, list) else set()
    except Exception:                              # noqa: BLE001 —— 读不到就全试
        return set()


def sync_stock_industry(conn) -> int:
    """把行业板块归属投影到 `stock_meta.industry`（**纯本地操作，应持写锁调用**）。

    生产实测（2026-12-11）：`stock_meta.industry` **0/5583 有值**，而
    `sector_member` 的 49 个行业板块覆盖 2904 只。写入侧从来没接过线，
    读取侧（`agent/attention.attach_industry`、`agent/context._sector_block`、
    `notify/dispatcher`）读到空值就静默降级——同板块合并与【同板块事件】
    在生产上从未生效（v0.2.165/0.2.177 修的都只是读路径那一半）。

    口径：
    - 只取 `kind='industry'` 的板块，概念板块（`gn_*`）不算行业；
    - 值取板块**中文名**（`sector_meta.name`），与推送模板/上下文展示一致；
    - 一只票属于多个行业板块时（生产实测 5 只），按 `sector` 字典序取第一个，
      保证每次重算结果一致；
    - **整表重算**：已不在任何行业板块里的票会被置回 NULL，上游调整成分股后
      不会留下过期行业；
    - `sector_member` 里没有任何行业板块时**不动任何行**（首次部署/抓取失败），
      避免把已有数据清空。
    """
    has = conn.execute(
        "SELECT 1 FROM sector_member m JOIN sector_meta s ON s.sector = m.sector"
        " WHERE s.kind = 'industry' LIMIT 1").fetchone()
    if has is None:
        return 0
    cur = conn.execute(
        "UPDATE stock_meta SET industry = ("
        " SELECT s.name FROM sector_member m"
        " JOIN sector_meta s ON s.sector = m.sector"
        " WHERE m.code = stock_meta.code AND s.kind = 'industry'"
        " ORDER BY s.sector LIMIT 1)")
    return cur.rowcount


def industry_projection_gap(conn) -> str | None:
    """行业投影「该有值却一个都没有」时返回一句告警文案，否则 `None`。

    为什么要有这条：投影断链的症状是**没有任何可见失败**——`attach_industry`
    读到空值就静默保持原样，同板块合并不触发、【同板块事件】不渲染，
    生产上这条链路断了两个月（v0.2.165/0.2.177 各修了一次读侧）都没人发现。

    判据只用库里的三个事实：`sector_member` 有行业成分股、`stock_meta` 认识这些票，
    但 `stock_meta.industry` 全是空 → 投影没跑或跑挂了。
    成分股还是空的（首装/抓取失败）不算：那种情况无话可说，别在第一天就发 P2。
    """
    expected = conn.execute(
        "SELECT count(DISTINCT m.code) FROM sector_member m"
        " JOIN sector_meta s ON s.sector = m.sector AND s.kind = 'industry'"
        " JOIN stock_meta sm ON sm.code = m.code").fetchone()[0]
    if not expected:
        return None
    got = conn.execute(
        "SELECT count(*) FROM stock_meta"
        " WHERE industry IS NOT NULL AND industry <> ''").fetchone()[0]
    if got:
        return None
    return (f"行业投影没有落地：`sector_member` 里 {expected} 只在行业板块中、"
            f"`stock_meta` 也认识它们，但 `stock_meta.industry` 全为空；"
            "同板块合并与【同板块事件】会静默失效")


def name_quality_gap(conn, limit: int = 5) -> str | None:
    """名称退化成「代码本身 / 带除权前缀」的行数超过阈值时返回告警文案。

    为什么要有这条（v0.2.238）：`stock_meta.name` 坏掉时**没有任何可见失败**。
    生产实测 2026-12-13：15 只票的名字被 `gap_heal` 写成代码、6 只带 XD/XR
    前缀且被截断——坏了几周，直到人工扫库才发现。期间推送标题、板块页成员
    名单、盘后补答的「按名称找代码」全部静默失效。

    EOD 每天都会用行情短名刷新名称，所以收盘后这里应当接近 0；
    一旦超过 `limit`，说明刷新链路又断了（上游改名异常、新的覆盖路径、
    或 EOD 自己没跑）。只报数量不报全表：文案里给 5 个例子足够定位。
    """
    rows = conn.execute(
        "SELECT code, name FROM stock_meta"
        " WHERE name = code OR substr(name, 1, 2) IN ('XD','XR','DR')"
        " ORDER BY code").fetchall()
    if len(rows) < limit:
        return None
    sample = "、".join(f"{c}（{n}）" for c, n in rows[:5])
    return (f"{len(rows)} 只票的名称为代码本身或带除权前缀，例如 {sample}；"
            "推送标题、板块页与按名称找代码会用到这些名字")


def write_sector_members(conn, sectors: list[tuple[str, str, list[str]]]) -> int:
    """把 `fetch_sector_members` 的结果写库（**纯本地操作，应持写锁调用**）。"""
    written = 0
    stamp = datetime.now(SH).isoformat()
    with conn:
        for sector, name, members in sectors:
            # **先去重再写**（v0.2.188）：上游同一个板块里偶尔会把同一只票列两次，
            # `executemany` + `INSERT OR REPLACE` 对这种重复是幂等的、不会炸，
            # 但会让 `written`（= "写了多少条成分股"）虚高，而那个数正是
            # 排查"板块为什么是空的"时第一个看的指标。
            # 别的项目踩过更狠的版本：用 `ON CONFLICT DO UPDATE` 批量 upsert 时，
            # 同批内重复主键会直接抛 `cannot affect row a second time`、整批失败。
            uniq = list(dict.fromkeys(members))
            if not uniq:
                # **空成员名单按失败处理，不删旧数据**（v0.2.234）：上游偶发空包
                # （概念补齐那条路已经这样处理）若照删，行业投影是整表重算——
                # 一次空包就会把这些票的 industry 一起抹掉，同板块合并再次静默失效。
                # 板块真的下线时，下一次有数据的刷新会自然覆盖；多留一天旧名单无害。
                continue
            conn.execute(
                # **`kind` 按板块代码前缀判定**（v0.2.194，评审指出）：原来写死
                # `'industry'`，于是概念板块 `gn_*` 在 `sector_meta` 里被记成行业，
                # 而调用方传的 `name` 又是板块代码本身（`members_job` 只拿到 code）。
                # 这张表目前没有读者，但把"概念"记成"行业"是埋雷。
                "INSERT OR REPLACE INTO sector_meta(sector, name, kind) VALUES (?,?,?)",
                (sector, name, "concept" if str(sector).startswith("gn_") else "industry"),
            )
            conn.execute("DELETE FROM sector_member WHERE sector = ?", (sector,))
            conn.executemany(
                "INSERT OR REPLACE INTO sector_member(sector, code, updated_at) VALUES (?,?,?)",
                [(sector, code, stamp) for code in uniq],
            )
            written += len(uniq)
        # **行业投影跟着成分股一起落**：`stock_meta.industry` 的唯一写入点。
        # 放在同一个事务里，成分股换了而行业没跟上（或反过来）都不会出现。
        sync_stock_industry(conn)
    return written


def refresh_sector_members(sina, conn) -> int:
    """每天 08:50 刷行业成分股，返回写入的成分股条数。

    参数是 `SinaSource` 实例（`reg.sina`），不是 registry：板块没有降级路由。

    **保留这个一次做完的入口**（测试与脚本用）；`jobs/main.py` 的定时任务走
    `fetch_sector_members` + `write_sector_members` 两段，以便把网络请求移出锁。
    """
    return write_sector_members(conn, fetch_sector_members(sina))


# ---- 内部件 ---------------------------------------------------------------


def _reuse_market_snapshot(conn, codes: list[str], today: int, close_time: str,
                           now: datetime):
    """复用 `snapshot_cache('market')`：它和 eod 要的是**同一个请求**。

    market 循环与 eod 用同一 universe、同一 CHUNK、同一 registry 出口，
    15:05 时盘中循环刚写过一份（`_in_session` 含 15:05）。直接复用能省 10 个请求。

    判据必须**同时**满足，否则宁可自己拉：
    - 缓存日期是今天（隔夜的不能用）
    - `as_of` 不早于**定盘时刻**（`close_time` + `CLOSE_BUFFER_MIN`）。注意不能只比
      `close_time`：14:57 只是集合竞价开始，真正的收盘价 15:00 才定；market 循环
      一直拉到 15:05，所以 14:57:05 那份缓存是「合法存在但早于收盘」的，拿它当
      收盘 bar 会把 14:57–15:00 的收盘竞价量额静默丢掉（`_is_stale` 拦的正是这个）。
    """
    row = conn.execute("SELECT as_of, payload FROM snapshot_cache WHERE scope = 'market'"
                       ).fetchone()
    if not row or not row[1]:
        return None
    try:
        import json as _json

        body = _json.loads(row[1])
        as_of = datetime.fromisoformat(body.get("as_of") or row[0])
    except (TypeError, ValueError):
        return None
    if as_of.date() != _as_date(today):
        return None
    try:
        hh, mm = (int(x) for x in close_time.split(":"))
    except (ValueError, AttributeError):
        return None
    settled_min = hh * 60 + mm + CLOSE_BUFFER_MIN
    if as_of.hour * 60 + as_of.minute < settled_min:
        return None                      # 早于定盘：陈旧，宁可自己拉

    want = set(codes)
    quotes: dict = {}
    source_of: dict[str, str] = {}
    for item in body.get("rows") or []:
        code = item.get("code")
        if code not in want:
            continue
        quotes[code] = _quote_from_row(item)
        source_of[code] = item.get("source") or "tencent"
    if not quotes:
        return None
    return quotes, source_of


def _quote_from_row(item: dict):
    """`snapshot_cache` 的一行 → `Quote` 形状（`run_eod` 只读这几个字段）。"""
    from types import SimpleNamespace

    ts = item.get("ts")
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            ts = None
    return SimpleNamespace(code=item.get("code"), name=item.get("name"),
                           price=item.get("price"), prev_close=item.get("prev_close"),
                           open=item.get("open"), high=item.get("high"),
                           low=item.get("low"), volume=item.get("volume"),
                           amount=item.get("amount"), ts=ts)


def _snapshot(reg, codes: list[str]) -> tuple[dict, dict]:
    """按 600 只/请求拉全宇宙；返回值名字是实际应答的源（写 `daily_bars.source`）。"""
    quotes: dict = {}
    source_of: dict[str, str] = {}
    for start in range(0, len(codes), CHUNK):
        part = codes[start:start + CHUNK]
        chunk, used = reg.snapshot(part, scope="eod")
        for code, quote in chunk.items():
            quotes[code] = quote
            source_of[code] = used
    return quotes, source_of


def _suspended_on(conn, code: str, day) -> bool:
    """这只票在 `day` 是否处于停牌区间。

    **停牌日不是缺口**（v0.2.173，生产实测发现）：那天它根本没有成交，上游也就
    不会给 bar。把它记成"缺口"的后果是：`gap_pending` 永远清不掉、
    `backfill` 每天去补一只补不出来的票、`fetch_log` 里堆满 `gap_backfill error`。
    生产实测 13 条缺口里 **10 条是停牌日**（如 sh688798 缺 11-23，停牌区间
    11-10~11-23），真正该补的只有 3 条。
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM suspension_calendar WHERE code = ?"
            " AND start_date <= ? AND (end_date IS NULL OR end_date >= ?) LIMIT 1",
            (code, int(day or 0), int(day or 0))).fetchone()
    except Exception:                                  # noqa: BLE001 —— 判不了就按"不是停牌"走
        return False
    return row is not None


def _defer_gap(conn, code: str, missing_through: int, now: datetime) -> bool:
    """把推迟的缺口**落库**，否则下次运行无从得知（内存计数随进程消失）。

    `missing_through` 的语义是**缺口的目标日**——即"这一天没拿到"。
    能不能清掉 marker，取决于这一天后来有没有被补上（见 `_clear_gap`）。
    早先调用方传的是"缺口前已有的最后一根"（`last_date`），那样检查
    "这一天有 bar"就恒为真，marker 会被立刻误删。

    没有这条记录时，今天的 bar 照样追加 → 明天 `last_date` 已是昨天、eod 认为
    没有缺口；`backfill` 的默认 resume 又按 `fetch_log(backfill, ok)` 跳过。
    两条续跑路径之后历史空洞仍然在。
    """
    # **先查再写**：UPSERT 的 `rowcount`/`lastrowid` 在 DO UPDATE 分支上不可靠
    # （实测恒报「有变更」），而两遍循环会重复命同一只票，必须按「是否新增」计数，
    # 否则 `gaps_deferred` 与 `gap_pending` 条数对不上。
    if _suspended_on(conn, code, missing_through):
        return False                    # 停牌日没有 bar 是正常的，不是缺口
    existed = conn.execute("SELECT 1 FROM gap_pending WHERE code = ?", (code,)).fetchone()
    if existed:
        conn.execute(
            "UPDATE gap_pending SET missing_through = MIN(missing_through, ?) WHERE code = ?",
            (int(missing_through or 0), code))
        return False
    conn.execute(
        "INSERT INTO gap_pending(code, missing_through, first_seen, attempts) VALUES (?,?,?,0)",
        (code, int(missing_through or 0), now.isoformat()))
    return True


def _clear_gap(conn, code: str) -> None:
    """补到缺口目标之后才删 marker；旧范围仍有洞就保留。"""
    row = conn.execute(
        "SELECT missing_through FROM gap_pending WHERE code = ?", (code,)).fetchone()
    if row is not None:
        through = int(row[0])
        # `missing_through` 记的是"缺到哪一天（含）"。检查该日**当天**有没有 bar：
        # 有就说明这段旧洞已经补上，可以删 marker。
        #
        # 不能拿"该股 bar 数 vs 全市场交易日数"来比：长期停牌、上市较晚的票
        # 天然少于全市场，那样会永远保留 marker、每轮重试。
        # 判不了（该日不在日历上、或本来就不是它该有 bar 的日子）时保守保留。
        has_bar = conn.execute(
            "SELECT 1 FROM daily_bars WHERE code = ? AND date = ? LIMIT 1",
            (code, through)).fetchone()
        # **停牌日等同于"已满足"**：那天本来就不该有 bar。不这样判的话，
        # 停牌造的假缺口会永远留着（生产实测 10/13 条都是这种）。
        if has_bar is None and not _suspended_on(conn, code, through):
            return                      # 旧洞还在，保留 marker 给 backfill
    conn.execute("DELETE FROM gap_pending WHERE code = ?", (code,))


def _is_suspended(quote, today: date) -> bool:
    """停牌判据：当日量为 0、四价缺字段，或快照时间戳不是今天（停滞）。"""
    if quote.volume is None or quote.volume == 0:
        return True
    if quote.price is None or quote.open is None or quote.high is None or quote.low is None:
        return True
    return quote.ts is None or not snapshot_is_today(quote.ts, today)


def _is_stale(quote, today: date, close_time: str, now: datetime) -> bool:
    """快照是否早于收盘（陈旧）：15:05 跑 eod 时拿到 10:00 那份，量只累计了半天，
    写成收盘 bar 会把量能压低一截，还骗过 C2 的后续判定。

    判据是「时间戳早于 close_time」，**不设宽限**——14:56 的快照只差 1 分钟，
    但它不含收盘集合竞价的量，写进 daily_bars 会把量能基准永久压小。"""
    if quote.ts is None:
        return True
    ts = quote.ts if quote.ts.tzinfo is not None else quote.ts.replace(tzinfo=SH)
    h, m = close_time.split(':')[:2]
    close_at = datetime.combine(ts.astimezone(SH).date(), time(int(h), int(m)), tzinfo=SH)
    return ts.astimezone(SH) < close_at


def _bar(code: str, quote, today: int, source: str) -> Bar:
    """快照 → 当日 raw bar。四价 `f[5]/f[33]/f[34]/f[3]` 已由数据源按索引归位到 Quote。"""
    return Bar(
        code=code,
        date=today,
        open=quote.open,
        high=quote.high,
        low=quote.low,
        close=quote.price,
        volume=quote.volume or 0.0,
        amount=quote.amount or 0.0,
        source=source,
    )


def _write_implied(conn, code: str, ex_date: int, implied_factor: float) -> bool:
    """写一条快照反推的除权事件；已有 `westock_dividend` 或已写过的同日记录则不动。"""
    official = conn.execute(
        "SELECT 1 FROM corporate_actions WHERE code = ? AND ex_date = ? AND source = 'westock_dividend'",
        (code, ex_date),
    ).fetchone()
    if official is not None:
        return False
    if not (implied_factor and implied_factor > 0):
        return False
    existing = conn.execute(
        "SELECT implied_factor FROM corporate_actions"
        " WHERE code = ? AND ex_date = ? AND source = 'snapshot_implied'", (code, ex_date)).fetchone()
    if existing is not None:
        # 盘中快照已写过（口径可能是「现价/昨收」，差一个数量级）。eod 有真实日线，
        # 是更权威的一方：值不同就**覆盖**，相同则不算一次新发现（避免 exrights 重复计数）
        if existing[0] is not None and abs(float(existing[0]) - float(implied_factor)) < 1e-9:
            return False
        conn.execute(
            "UPDATE corporate_actions SET implied_factor = ?"
            " WHERE code = ? AND ex_date = ? AND source = 'snapshot_implied'",
            (implied_factor, code, ex_date))
        return True
    cur = conn.execute(
        "INSERT OR IGNORE INTO corporate_actions"
        "(code, ex_date, source, cash_per_share, bonus_ratio, tran_ratio, implied_factor) "
        "VALUES (?,?,'snapshot_implied',0,0,0,?)",
        (code, ex_date, implied_factor),
    )
    return cur.rowcount > 0


def _clean_quote_name(name: str | None) -> str | None:
    """行情短名里能入库的那个：除权前缀/空名/代码本身都返回 `None`。

    `XD`/`XR`/`DR` 前缀只在前夜除权当天出现，而且带前缀时行情源会把名字
    截断（`XD皖新传`，真名 `皖新传媒`）——写进库就是永久污染。生产实测
    （2026-12-13）：11-10 的全量回填就这么存下了 6 只。
    """
    clean = (name or "").strip()
    if len(clean) < 2 or clean.startswith(("XD", "XR", "DR")):
        return None
    return clean


def _sync_name(conn, code: str, name: str) -> bool:
    """收盘刷新 `stock_meta.name`，返回是否真的改了。

    **名称只由全量回填刷新**的旧口径（最后一次 2026-11-10）会让改名、摘帽
    一直停在旧名：生产实测国投中鲁→国投电子、松发股份→恒力重工、
    大千生态→灵动股份、`*ST春天`→青海春天 都没反映。而 `name` 是推送标题、
    板块页成员、盘后补答「按名称找代码」的输入，不只是展示。
    """
    clean = _clean_quote_name(name)
    if clean is None or clean == code:
        return False
    cur = conn.execute(
        "UPDATE stock_meta SET name = ? WHERE code = ? AND name IS NOT ?",
        (clean, code, clean))
    return bool(cur.rowcount)


def _sync_status(conn, code: str, name: str, today: int, prev_day: int | None) -> None:
    """名称前缀变化时关旧区间、开新区间（决定 #8：首次部署写 `19900101`）。"""
    status = st_status_of(name)
    row = conn.execute(
        "SELECT start_date, st_status FROM stock_status_history "
        "WHERE code = ? ORDER BY start_date DESC LIMIT 1",
        (code,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO stock_status_history(code, start_date, end_date, st_status) "
            "VALUES (?,?,NULL,?)",
            (code, FIRST_DEPLOY_DATE, status),
        )
        return
    if row[1] == status:
        return
    conn.execute(
        "UPDATE stock_status_history SET end_date = ? WHERE code = ? AND start_date = ?",
        (prev_day or today, code, row[0]),
    )
    conn.execute(
        "INSERT OR REPLACE INTO stock_status_history(code, start_date, end_date, st_status) "
        "VALUES (?,?,NULL,?)",
        (code, today, status),
    )


def _fetch_gap_bars(reg, code: str, now: datetime):
    """**只取数不写库**：返回该股可落的 K 线，或 None 表示取数失败。

    单独拆出来是为了让调用方能把联网放到数据库写事务**之外**：
    `run_eod` 原来整轮都在一个 `with conn` 里，中间插一次 30 根 K 线的 HTTP，
    事务就一直开着。WAL 下长事务会长期占住写锁，而且并发写者一旦在别的线程
    提交，就会把这条连接里**半成品的事务一起提交**（实测复现）。
    """
    from core.http import ForbiddenHost, UpstreamBlocked, UpstreamError, UpstreamTimeout

    try:
        bars, used = reg.kline_daily(code, GAP_COUNT)
    except (UpstreamError, UpstreamBlocked, UpstreamTimeout, ForbiddenHost):
        return None
    today = int(now.strftime("%Y%m%d"))
    # 只写今天之前的 bar（kline_daily 会带今天盘中那根，会把刚验收的收盘覆盖成 14:00 的值）；
    # 只写主源的 bar（新浪日线只用于校验，不落 daily_bars）。
    return [b for b in bars if b.date < today and (used == "tencent" or b.source == "tencent")]


def _gap_repaired(conn, code: str) -> bool:
    """该股的缺口标记是否已经失效（`missing_through` 当天有 bar，或那天停牌）。

    **只读**，与 `_clear_gap` 的判据同源，但把"该不该清"的判断单独提出来：
    原来只能靠"本遍刚好又补了一次 T-1"触发清理，标记一旦建立就没有出口。
    """
    row = conn.execute(
        "SELECT missing_through FROM gap_pending WHERE code = ?", (code,)).fetchone()
    if row is None:
        return False                         # 没有标记，不用清
    through = int(row[0])
    if _has_bar_on(conn, code, through):
        return True
    return bool(_suspended_on(conn, code, through))


def _has_bar_on(conn, code: str, day: int) -> bool:
    """该股在 `day` 这一天是否已有 bar。"""
    row = conn.execute(
        "SELECT 1 FROM daily_bars WHERE code = ? AND date = ? LIMIT 1",
        (code, day)).fetchone()
    return row is not None


def _write_gap_bars(conn, bars) -> bool:
    """把 `_fetch_gap_bars` 拿到的 bar 落库（调用方负责事务）。

    返回**是否真的写入了 bar**。上游"成功但返回空数组"也是常见形态
    （限频、停牌、指数代码），那种情况下什么都不会落库——调用方若照旧
    当成"补成功"，就会清掉待补标记，缺口从 default backfill 的续跑范围里消失。
    """
    if bars:
        conn.executemany(
            "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [(b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.amount, b.source)
             for b in bars])
        return True
    return False


def _backfill_gap(reg, conn, code: str, now: datetime) -> bool:
    """单只补拉最近 30 根；上游全挂时不拖垮整轮 eod。

    **只写今天之前的 bar**：`kline_daily` 会带上今天的盘中 K 线，直接 INSERT OR REPLACE
    会把刚验收的快照收盘价/成交量覆盖成上游那一刻的值（15:05 的收盘被 14:00 的覆盖）。
    **只写主源的 bar**：新浪日线在本设计里只用于校验，不落 `daily_bars`（决定 #3）。
    """
    from core.http import ForbiddenHost, UpstreamBlocked, UpstreamError, UpstreamTimeout

    try:
        bars, used = reg.kline_daily(code, GAP_COUNT)
    except (UpstreamError, UpstreamBlocked, UpstreamTimeout, ForbiddenHost):
        # **不覆盖已成功的 ok 行**：`snapshot_eod` 那一行表示「今天的快照已入库」，
        # 改写成 error/0 之后，事后完全看不出这只票其实成功了
        # （补拉失败另记 `gap_backfill` 用途，见下）。
        # 单独记一行 `gap_backfill`（schema 004 加的 purpose），不去碰
        # `snapshot_eod` 那行——那一行代表「今天的快照已入库」
        _log(conn, code, 0, "error", now, purpose="gap_backfill")
        return False
    today = int(now.strftime("%Y%m%d"))
    bars = [b for b in bars if b.date < today and (used == "tencent" or b.source == "tencent")]
    if bars:
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [(b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.amount, b.source) for b in bars],
            )
    return True


def _log(conn, code: str, n: int, status: str, now: datetime,
         purpose: str = "snapshot_eod", keep_ok: bool = False) -> None:
    """写 `fetch_log`。

    `keep_ok=True` 时不覆盖已经 `ok` 的行：同一个 `(code, purpose)` 只有一行，
    后来的失败不该把「已成功」抹掉。
    """
    if keep_ok:
        conn.execute(
            "INSERT INTO fetch_log(code, purpose, n, status, ts) VALUES (?,?,?,?,?) "
            "ON CONFLICT(code, purpose) DO UPDATE SET n=excluded.n, status=excluded.status,"
            " ts=excluded.ts WHERE fetch_log.status <> 'ok'",
            (code, purpose, n, status, now.isoformat()),
        )
        return
    conn.execute(
        "INSERT INTO fetch_log(code, purpose, n, status, ts) VALUES (?,?,?,?,?) "
        "ON CONFLICT(code, purpose) DO UPDATE SET n=excluded.n, status=excluded.status, ts=excluded.ts",
        (code, purpose, n, status, now.isoformat()),
    )


def _prev(cal: TradingCalendar, today: int) -> int | None:
    try:
        return cal.prev(today)
    except LookupError:
        return None


def _as_date(ymd: int) -> date:
    return datetime.strptime(str(ymd), "%Y%m%d").date()


def _minutes(value) -> int:
    """`time(14, 57)` 或 `"14:57"` → 当日第几分钟（跨小时比较也正确）。"""
    parts = str(value).split(":")
    return int(parts[0]) * 60 + int(parts[1])
