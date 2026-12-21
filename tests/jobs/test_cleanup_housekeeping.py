"""`cleanup` 的两件家务：按天记账的 `job_state`、以及日线缺口积压（v0.2.172）。

两条都是**生产实测发现的**，审查清单里没有：

1. `job_state` 里 53 个带日期的键（`agent_close` 20 / `eod` 14 / `sector_members` 13），
   每天 +3，**从不删除**——"只增不减"的表跑一年就是上千行。
2. `gap_pending` 13 条缺口跨 7 个交易日（约 2 条/天），最老的已 9 天，
   而这张表只有手动跑 `backfill` 才会清，系统**一个字都不提**。
   这几只票的指标/复权/回测都是带洞的。
"""

from datetime import datetime, timedelta

from core.clock import FixedClock
from core.db import connect, migrate
from jobs.cleanup import cleanup
from tests.helpers import SH

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=SH)

#: 代表性前缀（**不是**实现里的白名单）：清理逻辑现在按"名字里有没有日期段"
#: 兜底，任何没登记过的新按天键也会被清掉——见下面的未登记键用例。
SAMPLE_PREFIXES = (
    "agent_close", "eod", "sector_members", "review.missed_alarms",
    "agent.paced_skip", "push.dropped", "alarm_give_up", "llm_failover.count",
    "agent.cap_skip", "alerted.actions_failed", "agent.note.unverified",
    "pool.candidates", "cleanup.last", "agent.cap_notice",
    "agent.schedule.refused", "review.schedule_refused",
)


class _Alerts:
    def __init__(self):
        self.sent = []

    def alert(self, kind, msg, level="P2"):
        self.sent.append((kind, msg, level))


def _conn(tmp_path):
    c = connect(tmp_path / "c.db")
    migrate(c)
    return c


def test_dated_job_state_keys_are_pruned(tmp_path):
    c = _conn(tmp_path)
    old = (NOW - timedelta(days=45)).strftime("%Y%m%d")
    fresh = (NOW - timedelta(days=2)).strftime("%Y%m%d")
    with c:
        for prefix in SAMPLE_PREFIXES:
            c.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                      (f"{prefix}.{old}",))
            c.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                      (f"{prefix}.{fresh}",))
        # ① 完全不含 8 位日期段的键：绝不能碰
        c.execute("INSERT OR REPLACE INTO job_state(name, value)"
                  " VALUES ('alarm_give_up.额度不足', '1')")
        # ② 日期在中间、且已过期：必须清掉
        c.execute("INSERT OR REPLACE INTO job_state(name, value)"
                  " VALUES ('alarm_give_up.额度不足.20251101', '1')")

    cleanup(c, FixedClock(NOW), dispatcher=None, data_dir=str(tmp_path))

    left = {r[0] for r in c.execute("SELECT name FROM job_state")}
    for prefix in SAMPLE_PREFIXES:
        assert f"{prefix}.{old}" not in left, f"{prefix} 的过期键没被清"
        assert f"{prefix}.{fresh}" in left, f"{prefix} 的新键被误删"
    # **`alarm_give_up.<原因>.<日期>` 是按天键，过期就该删**（原来这条断言写反了：
    # 它之所以"活着"只是因为前缀不在清理表里，不是因为后缀判断起了作用）。
    # 真正要守住的是"完全不含 8 位日期段的键不许碰"，用下面这条来测。
    assert "alarm_give_up.额度不足" in left, "无日期段的键被误删了"
    assert "alarm_give_up.额度不足.20251101" not in left, "过期的按天键没被清"


def test_unregistered_dated_keys_are_still_pruned(tmp_path):
    """**没登记过前缀的新按天键也必须被清掉**（v0.2.229，评审 Minor）。

    原来的实现只扫 `JOB_STATE_DAILY_PREFIXES` 白名单：新加一个按天键
    忘了登记，就永远留在库里。生产已实测到三个漏网的
    （`agent.schedule.refused` / `agent.cap_notice` / `review.schedule_refused`）。
    现在按"名字里有没有像日期的 8 位段"兜底，白名单不再是唯一防线。
    """
    c = _conn(tmp_path)
    old = (NOW - timedelta(days=45)).strftime("%Y%m%d")
    fresh = (NOW - timedelta(days=2)).strftime("%Y%m%d")
    with c:
        for name in (f"brand.new.daily.{old}", f"another.key.{old}.am",
                     f"brand.new.daily.{fresh}"):
            c.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')", (name,))
        # 8 位但不是日期（2026-13-01 不存在）：绝不能删
        c.execute("INSERT OR REPLACE INTO job_state(name, value)"
                  " VALUES ('anomaly.batch.20261301', '1')")
        # 纯数字 ID，不是日期：绝不能删
        c.execute("INSERT OR REPLACE INTO job_state(name, value)"
                  " VALUES ('anomaly.batch.12345678', '1')")

    cleanup(c, FixedClock(NOW), dispatcher=None, data_dir=str(tmp_path))

    left = {r[0] for r in c.execute("SELECT name FROM job_state")}
    assert f"brand.new.daily.{old}" not in left, "未登记的过期按天键没被清"
    assert f"another.key.{old}.am" not in left, "日期在中间的未登记键没被清"
    assert f"brand.new.daily.{fresh}" in left, "未登记的新键被误删"
    assert "anomaly.batch.20261301" in left, "无效日期段被当成日期删了"
    assert "anomaly.batch.12345678" in left, "纯数字 ID 被当成日期删了"


def test_gap_backlog_raises_an_alert(tmp_path):
    c = _conn(tmp_path)
    first_seen = (NOW - timedelta(days=9)).isoformat()
    with c:
        for i in range(5):
            c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                      " VALUES (?,?,?,0)", (f"sh60000{i}", 20261120, first_seen))

    alerts = _Alerts()
    cleanup(c, FixedClock(NOW), dispatcher=alerts, data_dir=str(tmp_path))

    kinds = [k for k, _, _ in alerts.sent]
    assert "gap_backlog" in kinds, f"缺口积压没告警：{alerts.sent}"
    assert any("5 条" in m for k, m, _ in alerts.sent if k == "gap_backlog")


def test_no_alert_for_one_fresh_gap(tmp_path):
    """**别把闸做成噪音**：1 条当天的缺口是正常的（交易所在补数据），不该报警。"""
    c = _conn(tmp_path)
    with c:
        c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                  " VALUES ('sh600519', 20261127, ?, 0)", (NOW.isoformat(),))

    alerts = _Alerts()
    cleanup(c, FixedClock(NOW), dispatcher=alerts, data_dir=str(tmp_path))
    assert "gap_backlog" not in [k for k, _, _ in alerts.sent], alerts.sent


# ---- v0.2.173：停牌日不是缺口 -------------------------------------------

def test_suspended_day_gaps_are_cleared_not_alarmed(tmp_path):
    """**生产实测 13 条缺口里 10 条是停牌日**——那几天票根本没成交，上游不会给 bar。

    不清的话：`gap_pending` 永远清不掉、`backfill` 每天去补一只补不出来的票、
    我新加的 `gap_backlog` 告警会为一批永远补不出来的行天天喊，喊两天就没人看了。
    """
    c = _conn(tmp_path)
    first_seen = (NOW - timedelta(days=9)).isoformat()
    with c:
        # 5 条停牌日缺口 + 1 条真缺口
        for i in range(5):
            c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                      " VALUES (?,20261123,?,0)", (f"sh60000{i}", first_seen))
            c.execute("INSERT INTO suspension_calendar(code, start_date, end_date)"
                      " VALUES (?, 20261120, 20261123)", (f"sh60000{i}",))
        # **"缺口日之后已有 bar"是判定假缺口的前提之一**：没有它，整行可能同时
        # 代表一个真缺口，不能整行删（v0.2.177 收紧后的规则）。
        for i in range(5):
            c.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                      " amount, source) VALUES (?, 20261127, 1,1,1,1,1,1,'test')",
                      (f"sh60000{i}",))
        c.execute("INSERT INTO gap_pending(code, missing_through, first_seen, attempts)"
                  " VALUES ('sz000001', 20261123, ?, 0)", (first_seen,))

    alerts = _Alerts()
    out = cleanup(c, FixedClock(NOW), dispatcher=alerts, data_dir=str(tmp_path))

    left = {r[0] for r in c.execute("SELECT code FROM gap_pending")}
    assert left == {"sz000001"}, f"停牌日的假缺口没清掉：{left}"
    assert out.get("gap_suspended_cleared") == 5
    assert out.get("gap_pending") == 1
    # 剩下的这条**是真缺口且已经 9 天**，所以该报——而且只该报 1 条，
    # 不能把已经清掉的 5 条停牌日也算进去（那才是噪音）。
    backlog = [m for k, m, _ in alerts.sent if k == "gap_backlog"]
    assert len(backlog) == 1, f"告警条数不对：{alerts.sent}"
    assert "1 条" in backlog[0], f"把停牌日也数进去了：{backlog[0]}"


def test_eod_does_not_record_suspended_day_as_gap(tmp_path):
    """EOD 侧同样要判：停牌日直接不记缺口，从源头断掉。"""
    from jobs.eod import _suspended_on

    c = _conn(tmp_path)
    with c:
        c.execute("INSERT INTO suspension_calendar(code, start_date, end_date)"
                  " VALUES ('sh688798', 20261110, 20261123)")
    assert _suspended_on(c, "sh688798", 20261123) is True
    assert _suspended_on(c, "sh688798", 20261124) is False, "停牌结束日之后不该判停牌"
    assert _suspended_on(c, "sh600519", 20261123) is False


def test_ongoing_suspension_has_no_end_date(tmp_path):
    """`end_date IS NULL` = 还在停牌，这种也不能记缺口。"""
    from jobs.eod import _suspended_on

    c = _conn(tmp_path)
    with c:
        c.execute("INSERT INTO suspension_calendar(code, start_date, end_date)"
                  " VALUES ('sh688496', 20260911, NULL)")
    assert _suspended_on(c, "sh688496", 20261120) is True
