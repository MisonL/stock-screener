"""告警链路不能替调用方提交事务、也不能在已有事务里二次 BEGIN（v0.2.208）。

和 `agent/push.py` 同一类缺陷：`Dispatcher` 是 alert 的主链路，
它一抛错就是"告警一条都没发出去"，而调用方还会以为发过了。
"""

import pytest

from notify.dispatcher import Dispatcher, load_sig
from tests.helpers import FakeNtfy, seed_sig_context
from tests.notify.test_dispatcher import CFG, clock_at


@pytest.fixture
def d(tmp_db):
    """最小 dispatcher：一个信号上下文 + 假 ntfy。"""
    eid = seed_sig_context(tmp_db, code="sh600519")
    sig = load_sig(tmp_db, eid)
    assert sig is not None
    disp = Dispatcher(tmp_db, FakeNtfy(), CFG, clock_at())
    return type("E", (), dict(conn=tmp_db, disp=disp, sig=sig))


def test_push_rows_does_not_begin_inside_open_tx(d):
    """外层已有事务时 `alert` 不能 BEGIN IMMEDIATE（否则整条告警丢失）。"""
    conn = d.conn
    conn.execute("BEGIN IMMEDIATE")
    d.disp.alert("test", "外层事务里发告警", "P2")   # 不抛即为通过
    assert conn.in_transaction, "alert 把外层事务提交了"
    conn.rollback()


def test_log_does_not_commit_a_caller_transaction(d):
    """`_log` 落审计行时不能提交调用方的事务。"""
    conn = d.conn
    before = conn.execute("SELECT count(*) FROM push_log").fetchone()[0]
    conn.execute("BEGIN IMMEDIATE")
    d.disp._log(d.sig, "suppressed")
    assert conn.in_transaction, "_log 替调用方提交了"
    conn.rollback()
    after = conn.execute("SELECT count(*) FROM push_log").fetchone()[0]
    assert after == before, "回滚之后审计行还在，说明它被单独提交了"
