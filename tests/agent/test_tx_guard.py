"""推送写库不能替调用方提交事务（v0.2.207 审查发现）。

生产锁是不可重入的 threading.Lock，而 SQLite 事务同样怕"别人替我提交"：
`agent_note` 把「写日志 + 发通知 + 记状态」包成一个大事务时，
内层 `_insert` 无条件 `conn.commit()` 会让外层后半截失败也无法回滚。
"""

import pytest

from tests.agent.test_push import Recorder, _decision, env  # noqa: F401  复用夹具


def test_insert_does_not_commit_a_caller_transaction(env):
    """外层开着事务时 `_insert` 不能 commit，回滚后日志行必须消失。"""
    conn = env.conn
    conn.execute("BEGIN IMMEDIATE")
    row_id = env.pusher._insert(
        code="sh600519", kind="note", level="P2", seq_id="x-1", segment=1,
        body="测试", event_id=None, signal_id=None, trade_date=env.clock.today())
    assert conn.in_transaction, "_insert 替外层提交了"
    conn.rollback()
    assert conn.execute("SELECT 1 FROM push_log WHERE id=?", (row_id,)).fetchone() is None


def test_agent_note_does_not_begin_inside_an_open_transaction(env):
    """外层已有事务时 `agent_note` 不能再 BEGIN IMMEDIATE。"""
    conn = env.conn
    conn.execute("BEGIN IMMEDIATE")
    # 用一条**有实质内容**的正文，避开"无内容便签"的提前返回
    seq = env.pusher.agent_note(
        _decision(body="永安期货缩量贴线，不是放量突破，量比 5.21，注意风险"),
        Recorder("永安期货缩量贴线，不是放量突破，量比 5.21，注意风险"),
        code="sh600519")
    assert conn.in_transaction, "agent_note 把外层事务提交了"
    conn.rollback()
