"""**除权刷新失败必须告警，不能只写日志**（v0.2.196）。

生产实测 2026-12-02：`refresh_actions.last` 停在 **20261117**——除权数据
**15 天没有一次成功刷新**，而 `actions_refresh_job` 每 2 分钟就跑一次。
失败路径只写 `log.warning` + 一行 `_trace` 文件，从来不发告警。

除权数据是 `daily_bars_adj.factor` 的输入，陈旧会让**新除权股的前复权价格错**
（实测这类偏差 6%~19%），界面上完全看不出来。
"""

import ast
import pathlib


def _job_body() -> str:
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    start = src.index("    def actions_refresh_job():")
    end = src.index("    def westock_import_job():")
    return src[start:end]


def test_fetch_failure_raises_an_alert():
    body = _job_body()
    assert "if n is None:" in body, "取数失败（None）没有单独分支"
    assert "dispatcher.alert(" in body, "失败只写日志，没人会知道"
    assert '"P1"' in body


def test_alert_is_rate_limited_to_once_per_day():
    """这个 job 每 2 分钟跑一次；不限制会一天刷 700 条 P1。"""
    body = _job_body()
    assert "alerted.actions_failed." in body, "没有按天去重，会把告警刷爆"
    assert "conn.execute(" in body and "job_state" in body
    # 先查后写，必须在同一把写锁里（否则两个线程可能同时判定"没发过"）
    assert "with _write_lock(loops):" in body


def test_job_is_scheduled_only_once():
    """`id="actions_refresh"` 只能出现一次：重复 id 会让调度器起不来。"""
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    assert src.count('id="actions_refresh"') == 1, "排程重复，APScheduler 会报 id 冲突"
    assert src.count("def actions_refresh_job(") == 1, "函数重复定义，后者会静默覆盖前者"


def test_failure_does_not_stamp_the_cursor_date():
    """失败绝不能盖 `refresh_actions.last`，否则会按「≥7 天」把重试推到下周。"""
    body = _job_body()
    # 只有成功路径（n is not None）才写 job_state 里的 last
    after_fail_return = body.split("if n is None:")[1].split("return")[0]
    assert "refresh_actions.last" not in after_fail_return


def test_alert_is_called_before_the_dedupe_key_is_written():
    """**必须"先告警、后记账"**（v0.2.197，实机验证抓到的）。

    反过来会炸 `OperationalError: cannot start a transaction within a transaction`：
    先 `INSERT` 去重键已经隐式开了事务，而 `dispatcher.alert()` 内部是
    `with self.conn:`，二次 BEGIN 直接抛错。异常冒到外层 except 后，
    **告警一条都没发出去**，而去重键已经落下 → 当天余下时间彻底静默。
    """
    body = _job_body()
    fail_branch = body.split("if n is None:")[1].split("return")[0]
    alert_at = fail_branch.index("dispatcher.alert(")
    key_insert_at = fail_branch.index("INSERT OR REPLACE INTO job_state")
    assert alert_at < key_insert_at, (
        "先去重键再告警，会因事务嵌套抛错且告警丢失")


def test_dedupe_key_only_written_when_alert_really_sent():
    """`alert()` 返回 False（维护模式/30 分钟冷却）时不能记账，否则当天静默。"""
    body = _job_body()
    fail_branch = body.split("if n is None:")[1].split("return")[0]
    assert "sent = dispatcher.alert(" in fail_branch, "没有接 alert 的返回值"
    assert "if sent:" in fail_branch, "没发出去也记了账，当天不会再告警"
