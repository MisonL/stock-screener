"""交易时段、交易日历与时钟。

交易日历的权威来源是 `daily_bars` 里 `sh000300` 的日线序列（spec §6.4）：
沪深300 每个交易日必有一根 bar，比人工维护节假日表可靠。

**当日 bar 要到 15:05 `run_eod` 才 append**，所以盘中判断「今天开不开市」
必须用 `TradingCalendar.is_trading_day()`，不能用 `contains()`——后者只回答
「历史里有没有这根 bar」，盘中恒 False，会把今天判成休市。
"""
from __future__ import annotations

import functools
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

import yaml

from core.config import load_config

log = logging.getLogger(__name__)

SH = ZoneInfo("Asia/Shanghai")

_OPEN = time(9, 30)
_AUCTION_START = time(9, 15)
_MATCH = time(9, 25)
_MORNING_END = time(11, 30)
_AFTERNOON_START = time(13, 0)
_CLOSE_AUCTION = time(14, 57)
_CLOSE = time(15, 0)
_WATCH_END = time(15, 5)


class Clock(Protocol):
    """时间来源。所有落库的非事件类 `trade_date` 都走 `today()`。"""

    def now(self) -> datetime:
        """带 `Asia/Shanghai` 时区的当前时刻。"""

    def today(self) -> int:
        """`YYYYMMDD` 形式的上海日期。"""


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(SH)

    def today(self) -> int:
        return _ymd(self.now())


class FixedClock:
    """测试用固定时钟。naive 时间按上海本地时间解释。"""

    def __init__(self, now: datetime):
        self._now = now.replace(tzinfo=SH) if now.tzinfo is None else now.astimezone(SH)

    def now(self) -> datetime:
        return self._now

    def today(self) -> int:
        return _ymd(self._now)


def _ymd(dt: datetime) -> int:
    return int(dt.astimezone(SH).strftime("%Y%m%d"))


def traded_minutes(t: time) -> int:
    """开盘后的交易分钟数：09:30 前 0，午休恒 120，15:00 后 240。"""
    if t < _OPEN:
        return 0
    if t < _MORNING_END:
        return _minutes_between(_OPEN, t)
    if t < _AFTERNOON_START:
        return 120
    if t < _CLOSE:
        return 120 + _minutes_between(_AFTERNOON_START, t)
    return 240


def phase(t: time) -> str:
    """交易时段名：pre / auction / pre_open / morning / lunch / afternoon / closing_auction / closed。"""
    if t < _AUCTION_START:
        return "pre"
    if t < _MATCH:
        return "auction"
    if t < _OPEN:
        return "pre_open"
    if t < _MORNING_END:
        return "morning"
    if t < _AFTERNOON_START:
        return "lunch"
    if t < _CLOSE_AUCTION:
        return "afternoon"
    if t < _CLOSE:
        return "closing_auction"
    return "closed"


def in_watch_window(t: time) -> bool:
    """盯盘窗口：09:15–11:30、13:00–15:05（§7.6.4）。两端都含。"""
    return _AUCTION_START <= t <= _MORNING_END or _AFTERNOON_START <= t <= _WATCH_END


def snapshot_is_today(quote_ts: datetime, today: date) -> bool:
    """上游快照是不是当日的（`run_eod` 与 `capture_auction` 的交易日闸用它）。

    无时区的时间戳按上海本地时间理解——上游返回的就是本地时刻，走 `astimezone`
    会被宿主机时区改写（容器里是 UTC，早晨 8 点的快照会被判成前一天）。
    """
    if quote_ts.tzinfo is None:
        return quote_ts.date() == today
    return quote_ts.astimezone(SH).date() == today


def snapshot_is_auction_window(quote_ts: datetime, today: date) -> bool:
    """快照是不是落在当日集合竞价**撮合之后**的窗口 `[09:25, 09:30)`。

    `capture_auction` 用它挡「缓存里的快照还是撮合前（09:14–09:25）的」：
    竞价没撮合时累计成交量恒为 0（实测 2026-12-11 ~ 12-18 有 5 天全市场 5582 行
    `auction_daily` 记成 0），拿它写基线会把竞价均量拉到真值的零头——下一天只要
    有真值就整片误报 `auction_vol`（12-15 / 12-16 两天各 1200+ 条假异动）；
    简报里的「高开/低开」也成了撮合前的虚拟价（12-18 简报 10 条竞价涨跌有 6 条
    对不上真实开盘价，最离谱一条报「低开 -2.8%」、实际开盘 +0.07%）。

    09:30 之后累计量混了连续竞价，不再是纯竞价量，同样不收。
    """
    if quote_ts.tzinfo is None:
        local = quote_ts
    else:
        local = quote_ts.astimezone(SH)
    return local.date() == today and _MATCH <= local.time() < _OPEN


def _minutes_between(start: time, end: time) -> int:
    return (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)


def _as_date(d: int) -> date:
    return datetime.strptime(str(d), "%Y%m%d").date()


# 法定节假日兜底表（只用于「最后一根 sh000300 bar 之后」的日期）。
#
# 权威来源仍是行情 bar：这里只填国务院办公厅已经公布的年度安排，且只填落在
# 周一至周五的休市日（周末本来就不是交易日，调休上班的周末也不开市）。
# 依据：国办发明电〔2025〕7号（2026 年）、国办发明电〔2026〕10号（2027 年）。
# 过期后要补新年度的日期，否则元旦/春节这些「日历日固定但农历浮动」的假会被
# 当成交易日——那样 jobs 会空跑一轮，抓到的还是上一个交易日的快照。
builtin_holidays: frozenset[int] = frozenset(
    {
        # 2026
        20260101, 20260102,                                          # 元旦
        20260216, 20260217, 20260218, 20260219, 20260220, 20260223,  # 春节
        20260406,                                                    # 清明
        20260501, 20260504, 20260505,                                # 劳动节
        20260619,                                                    # 端午
        20260925,                                                    # 中秋
        20261001, 20261002, 20261005, 20261006, 20261007,            # 国庆
        # 2027
        20270101,                                                    # 元旦
        20270205, 20270208, 20270209, 20270210, 20270211, 20270212,  # 春节
        20270405,                                                    # 清明
        20270503, 20270504, 20270505,                                # 劳动节
        20270609,                                                    # 端午
        20270915,                                                    # 中秋
        20271001, 20271004, 20271005, 20271006, 20271007,            # 国庆
    }
)


#: 内置节假日表覆盖到的最后一天。**过了这天，所有工作日都会被当成交易日。**
CALENDAR_LAST_HOLIDAY = max(builtin_holidays) if builtin_holidays else 0
#: 提前多少天开始提醒。留够时间等国办公布、再补表。
#: 提醒的**起点**按「表末端 - 这个天数」算，不写死某个日期——否则运维补完表，
#: 提醒仍会在旧日期上一直响。
CALENDAR_WARN_DAYS = 100
#: 兼容旧调用方的固定起点（内置表 2027-10-07 往前 100 天即 2027-06-29）。
#: 只在表末端解析失败时作为回退值使用。
CALENDAR_WARN_FROM = 20270701

#: 运营补充的节假日文件（可选）。**补下一年的假不必再发版**：国办公布后把日期
#: 加进这个文件，重启进程即可。格式见文件里的注释。
HOLIDAYS_FILE = Path("config") / "holidays.yaml"


@functools.lru_cache(maxsize=1)
def extra_holidays() -> frozenset[int]:
    """读 `config/holidays.yaml` 里的补充节假日；读不到/写坏了就当没有。

    为什么需要它（v0.2.243）：内置表只到 2027-10-07，而新一年的安排要等国务院
    办公厅公布。原来"补表"意味着改代码 + 发版，运维手上没有一条不必发版的路径。

    读坏了只告警不崩：节假日表是兜底，不是主判据（主判据是 `sh000300` 的 bar）。
    """
    try:
        raw = yaml.safe_load(HOLIDAYS_FILE.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return frozenset()
    except Exception as exc:                                   # noqa: BLE001
        log.warning("读 %s 失败（%s: %s），补充节假日按空处理", HOLIDAYS_FILE,
                    type(exc).__name__, exc)
        return frozenset()
    items = raw.get("holidays") if isinstance(raw, dict) else raw
    if not isinstance(items, (list, tuple)):
        log.warning("%s 的 holidays 不是列表，已忽略", HOLIDAYS_FILE)
        return frozenset()
    out: set[int] = set()
    for item in items:
        try:
            out.add(int(str(item).strip()))
        except (TypeError, ValueError):
            log.warning("%s 里有不是日期的条目 %r，已跳过", HOLIDAYS_FILE, item)
    return frozenset(out)


def holidays_all() -> frozenset[int]:
    """内置表 + 配置文件补充表。"""
    return builtin_holidays | extra_holidays()


def calendar_stale_reason(now) -> str | None:
    """内置交易日历是不是快过期了 / 已经过期了；返回原因，否则 `None`。

    **过期不报错、只静默跑错**（v0.2.170）：`is_trading_day()` 的判据是
    「周一至周五 且 不在 `builtin_holidays` 里」。表只填到 2027 年，
    2028 年起元旦/春节/清明/劳动节/端午/中秋/国庆这些**工作日里的假**会被
    当成正常交易日：jobs 照常开盘扫描、跑 EOD、agent 照常跑回合烧预算，
    推出来的却是「无行情」的空转，而且日志里一个字都不会提。

    调用方在进程启动时打一条 warning 即可，不影响任何判定。
    """
    day = getattr(now, "date", lambda: now)()
    ymd = int(day.strftime("%Y%m%d"))
    last = max(holidays_all() or {0})
    if ymd > last:
        return (f"节假日表只到 {last}，今天 {ymd} 已经超出：工作日的法定假日会被"
                f"当成交易日（开盘扫描/EOD/回合都会空跑）。把新日期加进 "
                f"{HOLIDAYS_FILE}（格式见文件注释）后重启，不必发版")
    # 提醒窗口跟着表的**末端**走（原来写死 20270701，运维往配置里补了 2028 的日期
    # 之后仍然照喊"已进入边界"，等于把配置这条路堵了一半）。
    warn_from = CALENDAR_WARN_FROM
    try:
        warn_from = int((_as_date(last) - timedelta(days=CALENDAR_WARN_DAYS))
                        .strftime("%Y%m%d"))
    except (ValueError, TypeError, OverflowError):
        pass
    if ymd >= warn_from:
        return (f"节假日表只到 {last}，今天 {ymd} 已进入该边界（还剩不到"
                f" {CALENDAR_WARN_DAYS} 天）：把新年度的日期加进 {HOLIDAYS_FILE}"
                f"（格式见文件注释）后重启，不必发版")
    return None


@functools.lru_cache(maxsize=1)
def _default_session() -> tuple[str, str]:
    """`config/markets.yaml` 的时段常量（spec §6.4 的冻结时刻，收盘 14:57 不是 15:00）。

    `TradingCalendar(conn)` 的签名是计划定死的（调用方只传连接），所以默认值在这里
    读一次配置；进程内只读一次，测试要用别的时段就把 `session=` 传进去。
    """
    session = load_config(Path("config")).markets.session
    return session.open_time, session.close_time


def default_session() -> tuple[str, str]:
    """`config/markets.yaml` 的 `(open_time, close_time)`；进程内只读一次。

    盘中判据要用这两个时刻（开盘 09:30、收盘冻结 14:57），但不能在 rules 里
    再写一套常量——两套常量迟早分叉。
    """
    return _default_session()


class TradingCalendar:
    """交易日历：`sh000300` 的日线日期集合 + 内置节假日兜底。"""

    def __init__(self, conn, session: tuple[str, str] | None = None):
        rows = conn.execute("SELECT date FROM daily_bars WHERE code = 'sh000300'").fetchall()
        self.days: set[int] = {row[0] for row in rows}
        self._max = max(self.days) if self.days else None
        self._open, self._close = session or _default_session()

    def contains(self, d: int) -> bool:
        """历史里有没有这根 bar（**不是**「今天开不开市」）。"""
        return d in self.days

    def prev(self, d: int) -> int:
        """`d` 之前最近的一个交易日。数据里没有更早的日期时抛 `LookupError`。"""
        earlier = [x for x in self.days if x < d]
        if not earlier:
            raise LookupError(f"{d} 之前没有 sh000300 的 bar，交易日历还不完整")
        return max(earlier)

    def is_trading_day(self, d: int) -> bool:
        """判断「今天开不开市」的唯一入口（jobs D10 / agent B-B24 / watchdog 共用）。"""
        if not self.days:
            # 回填未完成 / 测试没 seed 指数：冷启动阶段一律按休市处理，不能崩。
            return False
        if d in self.days:
            return True
        if self._max is None or d <= self._max:
            # 历史区间内没有这根 bar → 那天休市（节假日、停市）。
            return False
        return _as_date(d).weekday() < 5 and d not in holidays_all()

    def open_time(self, d: int) -> str | None:
        """交易日返回开盘时刻常量，非交易日返回 `None`（视为休市）。"""
        return self._open if self.is_trading_day(d) else None

    def close_time(self, d: int) -> str | None:
        """交易日返回收盘冻结时刻常量（14:57），非交易日返回 `None`。"""
        return self._close if self.is_trading_day(d) else None
