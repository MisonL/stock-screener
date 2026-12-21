"""**游标死锁**：除权刷新停在末尾几只无分红的票上，15 天不再前进（v0.2.198）。

生产实测 2026-12-02：`refresh_actions.next = sz301697`，游标之后只剩 8 只
（`sz301697`/`sz301699`/`sz301707`/…），上游对这些票**合法返回空 `{}`**
（新股没有分红记录）。而 `batch_dividend` 把"没有任何票确认出分红"一律当成
失败返回 `None`，`_actions` 见到 `None` 直接 return、游标一个字节都不动。

于是 `refresh_actions.last` 停在 **20261117**，全市场 5583 只票 **15 天**没有
一次刷新；而除权数据是 `daily_bars_adj.factor` 的输入，陈旧会让新除权股的
前复权价格错。已有的 `_bump_stuck` 救不了这个形态——它只在"部分确认"时被调用。
"""

import pathlib

from jobs.eod import advance_actions_cursor

SRC_MAIN = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
SRC_WESTOCK = pathlib.Path("mcp/westock.py").read_text(encoding="utf-8")


def test_mcp_distinguishes_outage_from_valid_empty_response():
    """「上游故障」和「上游说有，只是都没分红」必须返回不同的值。

    前者 `None`（游标不许动），后者 `{}`（游标必须走过去）。
    """
    src = SRC_WESTOCK
    assert "answered_chunks" in src, "没有统计「有响应的批次」"
    assert "return {}, done" in src, (
        "有响应但没分红就返回 None，会让游标永远走不过这一段")
    assert "return None, done" in src, "真的没响应时仍要返回 None"


def test_empty_answer_advances_by_the_answered_set():
    """空响应要靠 `answered`（分块回包）前移，**不能用整批兜底**。

    用 `set(batch)` 兜底会把"整块没回包"的票也前移——那是静默跳过。
    """
    assert "advance_actions_cursor(conn, all_codes, set(answered) or done" in SRC_MAIN
    body = SRC_MAIN.split("def _suspensions")[0].split("def _actions(lock=None, now=None):")[1]
    # **只看代码行**：注释里会提到 `set(batch)` 这个反例本身
    code = "\n".join(l for l in body.splitlines() if not l.strip().startswith("#"))
    assert "set(batch)" not in code, "又用整批兜底了：没回包的票会被静默跳过"


def test_total_outage_never_wraps_and_wastes_the_budget():
    """整批无响应时**不许绕回**（v0.2.198 评审后改）。

    能走到这里说明上游整体无响应，正确反应是原地等。绕回会丢掉已推进的位置，
    一整圈 140 轮 × 4 请求 ≈ 560 次请求白花，占当日预算的 1/5。
    真正的死锁是"答了空"那条路径，已由 `answered` 覆盖集解决。
    """
    body = SRC_MAIN.split("def _suspensions")[0].split("def _actions")[1]
    assert "ACTIONS_STUCK_WRAP_ROUNDS" not in body, "又在整批无响应时绕回"
    assert "sorted(all_codes)[0]" not in body


def test_wrap_stamps_last_completed_pass(conn):
    """滚完一圈要盖 `refresh_actions.last`，否则看不出是否恢复。"""
    codes = ["sh600000", "sh600001"]
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('refresh_actions.next', 'sh600000')")
    from datetime import datetime

    from core.clock import SH

    advance_actions_cursor(conn, codes, set(codes), now=datetime(2026, 12, 2, 17, tzinfo=SH))
    row = conn.execute(
        "SELECT value FROM job_state WHERE name='refresh_actions.cycle_done'").fetchone()
    assert row is not None and str(row[0]) == "20261202", "整圈确认到底却没有盖完成戳"
