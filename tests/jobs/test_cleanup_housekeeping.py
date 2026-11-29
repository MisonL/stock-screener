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
from jobs.cleanup import JOB_STATE_DAILY_PREFIXES, cleanup
from tests.helpers import SH

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=SH)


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
        for prefix in JOB_STATE_DAILY_PREFIXES:
            c.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                      (f"{prefix}.{old}",))
            c.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                      (f"{prefix}.{fresh}",))
        # 非日期后缀不能碰
        c.execute("INSERT OR REPLACE INTO job_state(name, value)"
                  " VALUES ('alarm_give_up.额度不足.20251101', '1')")

    cleanup(c, FixedClock(NOW), dispatcher=None, data_dir=str(tmp_path))

    left = {r[0] for r in c.execute("SELECT name FROM job_state")}
    for prefix in JOB_STATE_DAILY_PREFIXES:
        assert f"{prefix}.{old}" not in left, f"{prefix} 的过期键没被清"
        assert f"{prefix}.{fresh}" in left, f"{prefix} 的新键被误删"
    assert "alarm_give_up.额度不足.20251101" in left, "非日期后缀的键被误删了"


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
