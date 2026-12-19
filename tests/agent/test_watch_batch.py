"""自选股弱信号合批（v0.2.246）。

2026-12-16 实测：导入 134 只自选后 `watch_rule` 单日 159 条（12-15 仅 6 条），
其中 139 条是 09:45:03 开盘判定那一刻的弱信号（reason 只有量比 vol / 均线 ma20），
每条各自叫醒一个 LLM 回合：当天事件回合 192（正常 ~42）、总回合 298、
输出额度 14:40 就用满 100%，16 次「轮数用尽」。

修法：弱信号（reason 全是 vol/ma20）同市场合批——凑够 `count` 条或最早一条
等了 `window_s` 秒才放行成一个回合；强信号（pct / near_high / near_low，
或 payload 没有 reason）照旧单条立刻放行。
"""
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.attention import AttentionLayer, _watch_batch_cfg
from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from tests.helpers import SH

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=SH)


@pytest.fixture()
def layer(tmp_path):
    conn = connect(tmp_path / "a.db")
    migrate(conn)
    clock = FixedClock(NOW)
    cfg = load_config(Path("config"))
    return AttentionLayer(conn, cfg, clock), conn, clock


_SEQ = {"n": 0}


def _watch(conn, clock, code, reason, *, market="cn_main", minutes_ago=0.0):
    _SEQ["n"] += 1
    ts = (clock.now() - timedelta(minutes=minutes_ago)).isoformat()
    payload = {"code": code}
    if reason is not None:
        payload["reason"] = reason
    conn.execute(
        "INSERT INTO event_log(ts, trade_date, market, kind, scope, target, payload,"
        " salience, escalated, agent_status, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (ts, 20261216, market, "watch_rule", "stock", code, json.dumps(payload),
         0.585, 0, "new", f"watch-{code}-{ts}-{_SEQ['n']}"))
    conn.commit()


def _statuses(conn):
    return [r[0] for r in conn.execute(
        "SELECT agent_status FROM event_log ORDER BY id").fetchall()]


def test_weak_watch_events_under_count_stay_new(layer):
    """不够 count 条、也没等够 window_s：留在 new，等下一轮 poll，不叫醒回合。"""
    at, conn, clock = layer
    for i, reason in enumerate(("vol", "ma20", "vol+ma20")):
        _watch(conn, clock, f"sh60000{i}", reason)

    assert at.poll() == []
    assert _statuses(conn) == ["new", "new", "new"]


def test_weak_watch_events_flush_at_count(layer):
    """同市场凑够 5 条弱信号 → 合成一个回合，组内全部升级。"""
    at, conn, clock = layer
    for i in range(5):
        _watch(conn, clock, f"sh60001{i}", "vol" if i % 2 else "ma20")

    groups = at.poll()
    assert len(groups) == 1
    g = groups[0]
    assert g.kind == "merged" and g.watch is True and g.market == "cn_main"
    assert len(g.events) == 5
    assert _statuses(conn) == ["escalated"] * 5


def test_weak_watch_events_flush_at_window(layer):
    """只有 2 条，但最早一条已经等了 16 分钟（> 900 秒）→ 照样放行。"""
    at, conn, clock = layer
    _watch(conn, clock, "sh600020", "vol", minutes_ago=16)
    _watch(conn, clock, "sh600021", "ma20", minutes_ago=0.5)

    groups = at.poll()
    assert len(groups) == 1
    assert [e.code for e in groups[0].events] == ["sh600020", "sh600021"]
    assert _statuses(conn) == ["escalated", "escalated"]


def test_weak_watch_events_wait_out_the_window(layer):
    """6 分钟 < 900 秒且只有 2 条：还要再等，不能来一条放一条。

    窗口取 900 秒的依据在 `config/notify.yaml`：按 2026-12-17 生产真实到达分布，
    300 秒时 51 条弱信号仍要跑 26 个回合，900 秒降到 15 个。
    """
    at, conn, clock = layer
    _watch(conn, clock, "sh600022", "vol", minutes_ago=6)
    _watch(conn, clock, "sh600023", "ma20", minutes_ago=1)

    assert at.poll() == []
    assert _statuses(conn) == ["new", "new"]


@pytest.mark.parametrize("reason", ["pct", "vol+pct", "near_high", "near_low", None])
def test_strong_watch_events_are_immediate(layer, reason):
    """强信号（涨跌幅 / 接近高低点，或缺 reason）不吃合批，单条立刻放行。"""
    at, conn, clock = layer
    _watch(conn, clock, "sh600519", reason)

    groups = at.poll()
    assert len(groups) == 1
    assert groups[0].id.startswith("event-") and groups[0].watch is True
    assert _statuses(conn) == ["escalated"]


def test_weak_watch_batches_are_per_market(layer):
    """不同市场不能并进同一个组（组上的 market 只有一个值）。"""
    at, conn, clock = layer
    for i in range(5):
        _watch(conn, clock, f"sh60003{i}", "vol", market="cn_main")
        _watch(conn, clock, f"sz00003{i}", "vol", market="cn_gem")

    groups = at.poll()
    assert sorted(g.market for g in groups) == ["cn_gem", "cn_main"]
    assert all(len(g.events) == 5 for g in groups)


def test_weak_watch_batch_still_respects_dedupe(layer):
    """合批不绕过去重：30 分钟内已经推过的票，弱信号照样标 done。"""
    at, conn, clock = layer
    _watch(conn, clock, "sh600519", "pct")            # 强信号先推出去
    assert at.poll()
    _watch(conn, clock, "sh600519", "vol")            # 同票弱信号，30 分钟内
    for i in range(4):
        _watch(conn, clock, f"sh60004{i}", "vol")

    assert at.poll() == []
    assert _statuses(conn)[-5:] == ["done", "new", "new", "new", "new"]


def test_watch_batch_cfg_defaults_when_missing():
    assert _watch_batch_cfg(SimpleNamespace(notify=SimpleNamespace())) == (5, 900)


# ---- 尾盘不能把弱信号扣过收盘（v0.2.258） ---------------------------------

def test_tail_weak_watch_flushes_before_the_close(layer):
    """14:52 的弱信号等不到 900 秒窗口——收盘前必须放行。

    生产实测 2026-12-18 14:52：`watch_rule`（sh603725，reason=ma20，弱信号）
    只有一条，按 900 秒窗口要等到 15:07；而 `poll()` 15:05 就停了 → 事件
    停在 `new`，次日被 housekeeping 标成 `expired`，用户自选股的尾盘信号
    就这样静默丢掉（`event_log` 里 id 10706）。
    """
    at, conn, clock = layer
    at.clock = FixedClock(datetime(2026, 12, 16, 14, 52, tzinfo=SH))
    _watch(conn, at.clock, "sh603725", "ma20")

    groups = at.poll()

    assert len(groups) == 1, "尾盘弱信号被批窗口扣过收盘，永远没人处理"
    assert [e.code for e in groups[0].events] == ["sh603725"]
    assert _statuses(conn) == ["escalated"]


def test_weak_watch_still_waits_when_the_window_fits_before_close(layer):
    """收盘前还等得满窗口就照旧合批（别把提前放行的口子开太大）。"""
    at, conn, clock = layer
    at.clock = FixedClock(datetime(2026, 12, 16, 14, 30, tzinfo=SH))
    _watch(conn, at.clock, "sh603726", "vol")

    assert at.poll() == [], "14:30 到 14:45 才满窗口，没到收盘不该放行"
    assert _statuses(conn) == ["new"]
    # 14:45 之后（仍 < 14:57）满窗口，正常放行
    at.clock = FixedClock(datetime(2026, 12, 16, 14, 46, tzinfo=SH))
    groups = at.poll()
    assert len(groups) == 1 and _statuses(conn) == ["escalated"]


def test_weak_watch_arriving_after_the_close_is_immediate(layer):
    """收盘冻结时刻（14:57）之后到的弱信号一条都不等——`poll()` 到 15:05 还活着。"""
    at, conn, clock = layer
    at.clock = FixedClock(datetime(2026, 12, 16, 14, 58, tzinfo=SH))
    _watch(conn, at.clock, "sh603727", "vol")

    groups = at.poll()
    assert len(groups) == 1 and _statuses(conn) == ["escalated"]
