"""竞价采集：只认**撮合之后**的快照，采到了才写当日标记。

生产实测（2026-12-11 ~ 12-18）：`auction_daily` 有 5 天全市场 5582 行竞价量
全是 0——09:25:30 那一刻缓存里的快照还是 09:24:xx 的，集合竞价尚未撮合，
累计量恒为 0。后果有两个：

1. 均量基线被拉低到真值的零头，12-15 / 12-16 两天各爆出 1200+ 条假
   `auction_vol` 异动（`event_log` 里全是 suppressed 的假货）；
2. 开盘简报里的「高开/低开」用的是撮合前的虚拟价——12-18 简报里 10 条竞价
   涨跌有 6 条与真实开盘价差 0.3 个百分点以上，最离谱的一条报「低开 -2.8%」，
   实际开盘是 +0.07%。
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from core.clock import FixedClock
from core.db import connect, migrate
from core.intraday.detector import EventDetector
from core.models import Quote
from jobs.intraday import IntradayTick
from tests.helpers import SH

T_PRE = datetime(2026, 10, 30, 9, 24, 50, tzinfo=SH)      # 撮合前：量恒为 0
T_MATCH = datetime(2026, 10, 30, 9, 25, 0, tzinfo=SH)      # 撮合时刻
T_JOB = datetime(2026, 10, 30, 9, 25, 30, tzinfo=SH)       # 采集时刻
T_OPEN = datetime(2026, 10, 30, 9, 30, 0, tzinfo=SH)       # 开盘后：量混了连续竞价


def quote(code="sh600519", price=10.5, volume=123400.0, prev_close=10.04, ts=T_JOB):
    return Quote(code, code, price, prev_close, 10.0, price, 9.9, volume, 1e8, 1.0,
                 None, None, ts, [])


class Disp:
    def __init__(self):
        self.briefs = []
        self.handled = []
        self.alerts = []

    def open_brief(self, *a, **kw):
        self.briefs.append((a, kw))

    def handle(self, events):
        self.handled.append(list(events))

    def alert(self, kind, text, level="P1"):
        self.alerts.append((kind, text, level))

    def tick(self):
        pass


@pytest.fixture
def env(tmp_path, CFG):
    conn = connect(tmp_path / "a.db")
    migrate(conn)
    conn.execute(
        "INSERT INTO pool(trade_date, market, code, rank, score, factors, box_days, box_high_adj,"
        " box_low_adj, box_high_raw, box_low_raw, close_raw, box_vol_mean, pos_in_box)"
        " VALUES (20261029,'cn_main','sh600519',1,82.9,'{}',40,10.14,9.86,10.14,9.86,10.04,6e6,0.5)")
    conn.commit()
    clock = FixedClock(T_JOB)
    det = EventDetector(conn, clock, CFG)
    det.seed_today()
    disp = Disp()
    tick = IntradayTick(CFG, conn, det, disp, clock)
    return SimpleNamespace(conn=conn, clock=clock, disp=disp, det=det, tick=tick, cfg=CFG)


def _rows(conn, table="auction_daily"):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def _anomalies(conn):
    return conn.execute("SELECT count(*) FROM event_log WHERE kind='auction_anomaly'").fetchone()[0]


def test_capture_auction_rejects_pre_match_snapshot(env):
    """撮合前的快照量恒为 0，拿它落库等于给全市场记了一行「今天没量」。"""
    ok = env.tick.capture_auction({"sh600519": quote(ts=T_PRE)},
                                   {"sh600519": [1e5] * 20}, lambda c: "pool")
    assert ok is False
    assert _rows(env.conn) == 0
    assert _anomalies(env.conn) == 0
    assert env.disp.briefs == [], "快照是撮合前的，简报里的高开/低开全是虚拟价，不能发"


def test_capture_auction_rejects_snapshot_after_open(env):
    """09:30 之后的累计量混了连续竞价，不是竞价量。"""
    ok = env.tick.capture_auction({"sh600519": quote(ts=T_OPEN)},
                                   {"sh600519": [1e5] * 20}, lambda c: "pool")
    assert ok is False
    assert _rows(env.conn) == 0
    assert env.disp.briefs == []


def test_capture_auction_accepts_match_moment(env):
    """撮合时刻的快照就是竞价量：落库、出事件、发简报。"""
    ok = env.tick.capture_auction({"sh600519": quote(ts=T_MATCH)},
                                   {"sh600519": [1e5] * 20}, lambda c: "pool")
    assert ok is True
    assert env.conn.execute("SELECT auction_vol FROM auction_daily").fetchone()[0] == 123400.0
    assert _anomalies(env.conn) == 1
    assert env.disp.briefs


def test_capture_auction_marks_day_done_and_second_run_is_silent(env):
    """采集成功要留当日标记：09:27:30 的补跑不能重复落库、重复发简报。"""
    env.tick.capture_auction({"sh600519": quote(ts=T_MATCH)},
                              {"sh600519": [1e5] * 20}, lambda c: "pool")
    marker = env.conn.execute("SELECT value FROM job_state WHERE name='auction.20261030'").fetchone()
    assert marker is not None and marker[0] == "done"

    ok = env.tick.capture_auction({"sh600519": quote(ts=T_MATCH)},
                                   {"sh600519": [1e5] * 20}, lambda c: "pool")
    assert ok is False
    assert len(env.disp.briefs) == 1, "同一天的简报发了两遍"


def test_capture_auction_all_zero_volume_counts_as_not_captured(env):
    """撮合之后却全市场 0 量：上游的量字段还没出，不能当成「今天竞价都是 0」写进去。"""
    ok = env.tick.capture_auction({"sh600519": quote(volume=0.0, ts=T_MATCH)},
                                   {"sh600519": [1e5] * 20}, lambda c: "pool")
    assert ok is False
    assert _rows(env.conn) == 0
    assert env.conn.execute("SELECT count(*) FROM job_state WHERE name='auction.20261030'").fetchone()[0] == 0


def test_capture_auction_keeps_zero_volume_of_single_stock(env):
    """单只票没撮合到（量为 0）是真数据，要落库；只是不能进均量基线。"""
    ok = env.tick.capture_auction({"sh600519": quote(volume=0.0, ts=T_MATCH),
                                   "sh600001": quote(code="sh600001", volume=5e5, ts=T_MATCH)},
                                  {"sh600519": [1e5] * 20}, lambda c: "pool")
    assert ok is True
    assert _rows(env.conn) == 2
