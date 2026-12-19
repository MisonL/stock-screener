"""首次全量回填：逐只拉 1700 根 raw 日线，按 200 只一批单事务写入。

**回填与 `jobs` 不同时运行**（D18）：两者共用同一条上游限速出口，
执行前必须 `docker compose stop jobs`。

断点续跑的判据是 `fetch_log.status == 'ok'`，**不是 `n >= count`**：
2019-10 之后上市的新股只有 ~1458 根，按根数判会把大半市场每次重拉。
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core.adjust import rebuild_adj
from core.clock import SH
from core.datasource.sina import SinaSource
from core.datasource.tencent import TencentSource
from core.http import ForbiddenHost, UpstreamBlocked, UpstreamError, UpstreamTimeout
# 交易日历的权威来源是 sh000300（§6.4）；其余四只是 intraday.index_move 的判定对象。
INDICES = ("sh000300", "sh000001", "sz399001", "sz399006", "sh000688")

BATCH = 200
RETRIES = 3
# 连续这么多只**首轮就失败** → 判定上游整体不可用，停止本轮。
# spec:2481 记录过 WAF 封禁「不是 60 秒能恢复的，代价是整条 K 线链路不可用」，
# 继续逐只重试 3 次等于对已封禁的 IP 连打（5581 只 × 3 = 16743 次请求）。
BREAKER_THRESHOLD = 5
# 可恢复错误的退避：0.5s → 1s（配合 300ms 限速，实际间隔 ≥0.8s/1.3s）
BACKOFF_S = (0.5, 1.0)
HEALTH_FILE = Path("/tmp/jobs_healthy")

log = logging.getLogger("backfill")


@dataclass
class BackfillReport:
    done: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    bars_written: int = 0
    gap_unfilled: int = 0       # 有待补记录但目标日仍未补到（marker 保留，下次继续）
    halt_recorded: int = 0      # 判成单日停牌、已写入 suspension_calendar 并清标记
    aborted: bool = False       # 连续失败触发熔断，本轮提前结束


def backfill(cfg, http, conn, codes: list[str] | None = None, count: int = 1700,
             sleep_s: float = 0.3, resume: bool = True,
             names: dict[str, str] | None = None) -> BackfillReport:
    """回填 K 线。`codes` 为空时拉全市场，否则只拉给定的这些（库函数不做补充）。

    `names` 可选：给了就用它写 `stock_meta.name`，否则名字等一次 EOD 才补。
    命令行入口（`main()`）会在 `--limit` / `--codes-file` 两条路径上补指数，
    原因见那里的注释——**指数是交易日历的来源，缺了池子就是空的**。
    """
    tencent = TencentSource(http)
    sina = SinaSource(http)
    names = dict(names or {}) if codes is not None else {}

    if codes is None:
        universe = sina.fetch_universe(scope="backfill")
        names = dict(universe)
        codes = [code for code, _ in universe] + list(INDICES)

    # **待补缺口优先于「曾经成功」**：`gap_pending` 里的票正是「backfill 曾经 ok、
    # 但 eod 发现缺了几天」的情形，只看 fetch_log 会把它们永远跳过。
    pending = {row[0] for row in conn.execute("SELECT code FROM gap_pending")}
    done_codes = set()
    if resume:
        done_codes = {
            row[0]
            for row in conn.execute("SELECT code FROM fetch_log WHERE purpose='backfill' AND status='ok'")
        }

    report = BackfillReport()
    consec_fail = 0
    total = len(codes)
    today = _today_ymd()
    for index, code in enumerate(codes, start=1):
        if code in done_codes and code not in pending:
            report.skipped += 1
            continue

        bars = _fetch(tencent, code, count)
        if bars is None:
            report.failed += 1
            _log(conn, code, 0, "error")
            if code in pending:
                conn.execute("UPDATE gap_pending SET attempts = attempts + 1 WHERE code = ?",
                             (code,))
                conn.commit()
            consec_fail += 1
            if consec_fail >= BREAKER_THRESHOLD:
                # 熔断：连续多只首轮失败说明上游整体不可用，继续跑只会浪费配额
                report.aborted = True
                print(f"⚠️ 连续 {consec_fail} 只失败，判定上游不可用，本轮中止"
                      f"（已完成 {report.done}、失败 {report.failed}）", flush=True)
                break
            continue
        consec_fail = 0

        kept = _drop_placeholders(_drop_unsettled(bars, today))
        if not kept:
            report.empty += 1
            _log(conn, code, 0, "empty")
            continue

        _write(conn, code, kept)
        _upsert_meta(conn, code, names.get(code, code))
        report.bars_written += len(kept)
        report.done += 1
        _log(conn, code, len(kept), "ok")
        if code in pending:
            # **确认目标日真的补到了才清**：上游"成功"但只回更早的旧日线时，
            # 按 code 直接删会让缺口失去续跑入口，而 `_log(ok)` 又让下次续跑跳过它。
            target = conn.execute(
                "SELECT missing_through FROM gap_pending WHERE code = ?", (code,)).fetchone()
            filled = (target is None) or conn.execute(
                "SELECT 1 FROM daily_bars WHERE code = ? AND date = ? LIMIT 1",
                (code, int(target[0]))).fetchone() is not None
            if filled:
                conn.execute("DELETE FROM gap_pending WHERE code = ?", (code,))
                conn.commit()
            elif _is_halt_day(kept, int(target[0])):
                # **上游本身就没有那天的 bar，而缺口日前后都有 bar**
                # （v0.2.183，生产实测）：这不是"没补上"，是那天这只票**没有交易**。
                # sz002122 缺 20261120、sz002872 缺 20261123、sh603595 缺 20261125
                # 都是这种单日停牌——上游 K 线里根本没有那一根，重试一万次也补不出来。
                # 不这样判的话：`gap_pending` 永远清不掉、每天白拉一次上游、
                # `gap_backlog` 每天报一次"最老 N 天"，运维去跑 backfill 又补不动。
                # 记进 `suspension_calendar`（`_suspended_on` 的判据表），
                # 后续 EOD/策略/复权都会自然把这一天当作"本来就没有 bar"。
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO suspension_calendar"
                        "(code, start_date, end_date) VALUES (?,?,?)",
                        (code, int(target[0]), int(target[0])))
                    conn.execute("DELETE FROM gap_pending WHERE code = ?", (code,))
                report.halt_recorded += 1
            else:
                report.gap_unfilled += 1
                # **`attempts` 必须自增**（v0.2.172）：这一列的注释写着「已尝试补拉
                # 次数（避免无限重试同一只）」，但全仓**没有任何地方让它 +1**。
                # 生产实测 13 条缺口全是 attempts=0，等于"从来没试过"——运维看到
                # 这个数会得出完全相反的结论。
                conn.execute("UPDATE gap_pending SET attempts = attempts + 1 WHERE code = ?",
                             (code,))
                conn.commit()

        if index % BATCH == 0:
            HEALTH_FILE.touch()
            print(f"已完成 {index}/{total}、跳过 {report.skipped}、失败 {report.failed}", flush=True)

    rebuild_adj(conn)
    return report


def _is_halt_day(bars, day: int) -> bool:
    """`day` 这天是不是"上游也没有 bar"的停牌日。

    判据要同时满足两条，缺一不可：
    1. 拉回来的这批 bar 里**没有** `day`（有的话就该走 `filled` 分支）；
    2. `day` **前面和后面都各有一根 bar** —— 说明这批数据覆盖了那天附近，
       缺的是那一天本身，而不是"上游只回了更早的历史"（那种情况是真的没补到）。

    只满足 1 就判定的话，上游返回残缺数据（只回年初几根）时会把整段误记成停牌。
    """
    try:
        dates = [int(b.date) for b in bars]
    except Exception:                                  # noqa: BLE001 —— 判不了就不判
        return False
    if not dates or day in dates:
        return False
    return any(d < day for d in dates) and any(d > day for d in dates)


def _fetch(tencent: TencentSource, code: str, count: int):
    """拉一只票的日线。

    **不可恢复的错误立即放弃**（`ForbiddenHost` 是配置错、`UpstreamBlocked` 是 403/WAF）：
    同一秒内重试 3 次几乎必然全挂，还对已封禁的 IP 连打。
    **可恢复的**（超时、连接）按 `BACKOFF_S` 退避后再试。

    **每条放弃路径都要留下代码与异常类型**（v0.2.234）：`fetch_log` 只有
    `(code,purpose,n,status,ts)` 五列、没有原因列，这里不写日志的话，
    生产上就只能看到一串 `gap_backfill error`，既分不清「上游整体挂了」
    还是「这只票本就没有数据」，也没人知道该不该管。
    """
    for attempt in range(RETRIES):
        try:
            return tencent.fetch_kline_daily(code, count=count, scope="backfill")
        except (ForbiddenHost, UpstreamBlocked) as exc:
            log.warning("补拉放弃 %s：%s: %s（重试救不回来，本轮不再试）",
                        code, type(exc).__name__, exc)
            return None
        except (UpstreamError, UpstreamTimeout) as exc:
            log.warning("补拉第 %d/%d 次失败 %s：%s: %s",
                        attempt + 1, RETRIES, code, type(exc).__name__, exc)
            if attempt < len(BACKOFF_S):
                time.sleep(BACKOFF_S[attempt])
            continue
    log.warning("补拉 %s 重试 %d 次仍失败，本轮放弃（待补标记保留，下次再试）", code, RETRIES)
    return None


def _drop_placeholders(bars):
    """回填口径：`today=bar.date`（结果不随执行日期漂移），`now=None`（历史 bar 无时间门）。"""
    return [
        bar
        for i, bar in enumerate(bars)
        if not bar.is_placeholder(bar.date, prev_close=bars[i - 1].close if i else None)
    ]


def _today_ymd() -> int:
    """执行当天的 YYYYMMDD（上海时区）。单独拎出来是为了测试能钉日期。"""
    return int(datetime.now(SH).strftime("%Y%m%d"))


def _drop_unsettled(bars, today: int):
    """丢掉"今天"这根还没定盘的 bar（v0.2.257）。

    tencent 日线在盘中会把当前这根一并带回来（收盘价 = 此刻价）。回填 /
    缺口自愈（09:35 的 gap_heal）若在盘中跑，`_write` 会把这根半成品当
    "当天收盘"写进 `daily_bars`：

    - 15:00 收盘补答的守门（"当天有 bar"）被这一行误满足 → 补答在 EOD
      （15:05）之前发车，正文里一只票都没有（生产实测 2026-12-15/16）；
    - 今天那根 bar 的权威来源是 EOD 的收盘快照（`jobs/eod.py` 的
      `snapshot_eod`），回填不该抢写。

    `jobs/eod.py` 的缺口补拉早就按 `b.date < today` 滤过，这里照同一条口径。
    """
    return [b for b in bars if int(b.date) < today]


def _write(conn, code: str, bars) -> None:
    for start in range(0, len(bars), BATCH):
        part = bars[start:start + BATCH]
        with conn:                       # 每批一个事务
            conn.executemany(
                "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [(b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.amount, b.source) for b in part],
            )


def _upsert_meta(conn, code: str, name: str) -> None:
    from core.market import classify_market

    conn.execute(
        # **不许用代码覆盖已有的真名**（v0.2.235）：`gap_heal` 传 `codes=...` 时
        # `names={}`，`_upsert_meta(code, code)` 会把真名写成代码。生产实测
        # 2026-12-13：7 只票在 09:35 缺口自愈后名字变成代码（sh600180 的
        # `*ST瑞茂`、sz300366 的 `创意信息`、bj920023 的 `*ST田野`……），
        # 推送标题、板块页、盘后补答的「按名称找代码」全部失效。
        # 首次插入时没有更好的来源，仍用代码占位；EOD 每天会拿行情里的名字补真。
        "INSERT INTO stock_meta(code, name, market, updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET"
        " name = CASE WHEN excluded.name = excluded.code"
        "             THEN COALESCE(stock_meta.name, excluded.name)"
        "             ELSE excluded.name END,"
        " market = excluded.market, updated_at = excluded.updated_at",
        (code, name, classify_market(code) or "", datetime.now(SH).isoformat()),
    )
    conn.commit()


def _log(conn, code: str, n: int, status: str) -> None:
    conn.execute(
        "INSERT INTO fetch_log(code, purpose, n, status, ts) VALUES (?,?,?,?,?) "
        "ON CONFLICT(code, purpose) DO UPDATE SET n=excluded.n, status=excluded.status, ts=excluded.ts",
        (code, "backfill", n, status, datetime.now(SH).isoformat()),
    )
    conn.commit()


def _select_codes(args, sina) -> tuple[list[str] | None, dict[str, str] | None]:
    """`--codes-file` / `--limit` / 全市场 三条路径 → (codes, names)。

    **两条有限制的路径都要补指数**（v0.2.243）：`TradingCalendar` 的交易日集合来自
    `sh000300` 的 bar，缺了它 `is_trading_day()` 恒 False、快照循环直接 return、
    `stock_stats.n_bars` 全 0、粗筛全灭——限量回填跑完，网页上一只票都没有。
    `--limit` 这条路原来正好踩这个坑。

    名字同理：`--limit` 时把 universe 的名字带下去，否则 `stock_meta.name` 会被
    写成代码本身（要等一次 EOD 才补真名），示例页上全是「sh600000」。
    """
    if args.codes_file:
        codes = [line.strip() for line in args.codes_file.read_text().splitlines()
                 if line.strip()]
        return list(dict.fromkeys(codes + list(INDICES))), None
    if args.limit:
        universe = sina.fetch_universe()
        codes = [code for code, _ in universe][: args.limit]
        return list(dict.fromkeys(codes + list(INDICES))), dict(universe)
    return None, None


def main(argv: list[str] | None = None) -> int:
    from core.clock import SystemClock
    from core.config import load_config
    from core.db import connect, migrate
    from core.http import Http, RateLimiter

    parser = argparse.ArgumentParser(prog="python -m jobs.backfill")
    parser.add_argument("--codes-file", type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument("--count", type=int, default=1700)
    args = parser.parse_args(argv)

    cfg = load_config(Path("config"))
    conn = connect()
    migrate(conn)
    # 300ms 串行出口：回填进程与 jobs 互斥（D18），必须与 jobs 用同一档限速
    from jobs.snapshot import make_recorder

    http = Http({"tencent": RateLimiter(0.3), "sina": RateLimiter(0.3)},
                on_request=make_recorder(conn, SystemClock()))

    codes, names = _select_codes(args, SinaSource(http))

    report = backfill(cfg, http, conn, codes=codes, count=args.count,
                      resume=not args.no_resume, names=names)
    print(
        f"done={report.done} empty={report.empty} failed={report.failed} "
        f"skipped={report.skipped} bars={report.bars_written} "
        # `gap_unfilled` 非零表示「有待补记录、但这次上游没补到目标日」：
        # marker 被保留（下次还会来补）。不打印的话，运维看到 done 涨了
        # 会以为缺口已经补上，其实还差那几天。
        f"gap_unfilled={report.gap_unfilled} at {SystemClock().now().isoformat()}",
        flush=True,
    )
    # **`gap_unfilled` 非零不能返回 0**（v0.2.165，审查发现）：这个命令的用途就是
    # 补缺口，补不上却退出 0，运维/定时任务会把"还差几天"当成"补完了"。
    # 它是**手工执行**的（RUNBOOK §6.3 要求先 stop jobs），不会刷屏。
    if report.failed:
        return 1
    if report.gap_unfilled:
        print(f"WARN 仍有 {report.gap_unfilled} 个待补日未补上（上游还没给到目标日），退出码 1",
              flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
