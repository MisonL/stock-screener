"""**记账必须与其它共享连接访问走同一把锁**（v0.2.186，生产实测）。

现场：2026-11-30 08:50 的 `members_job` 明明抓完了 49 个板块
（`sector_member` 有数据、`sector_members.<日>=done`），但当天
`upstream_calls` 里 `scope='members'` **一条都没有**——预算表因此长期低估。

原因：`make_recorder` 不给 `record_call` 传锁，于是那条 INSERT 会搭上别的线程
正在进行的半条事务；那个事务一回滚，记账行跟着消失，而 `except Exception: pass`
让整件事无声无息。手工在容器里跑同一调用能正确记 3 条——代码本身没问题，
是**并发下的事务归属**把它吞了。
"""

import ast
import pathlib

from jobs.snapshot import make_recorder


def test_recorder_passes_the_lock_through():
    """结构化守卫：`make_recorder` 的签名与调用点都必须带锁。"""
    src = pathlib.Path("jobs/snapshot.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "make_recorder")
    params = [a.arg for a in fn.args.args]
    assert "lock" in params, "make_recorder 不接受 lock，记账只能绕过锁"

    inner = ast.unparse(fn)
    assert "lock=lock" in inner, "make_recorder 没有把 lock 传给 record_call"


def test_main_wires_a_lock_into_the_recorder():
    """生产入口必须真的把锁接上（延迟绑定也算）。"""
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    assert "lock=_DeferredLock(" in src, "http 的记账钩子没有接到锁上"
    assert "_lock_box[:] = [loops.lock]" in src, "锁就绪后没有回填给记账钩子"


def test_deferred_lock_forwards_to_the_real_lock():
    """延迟绑定锁：就绪后必须真的加/解锁。"""
    import threading

    from jobs.main import _DeferredLock

    real = threading.RLock()
    box: list = []
    gate = _DeferredLock(box)
    box[:] = [real]
    with gate:
        assert real._is_owned(), "没有真正拿到锁"
    # 退出后应已释放
    assert real.acquire(blocking=False) is True
    real.release()


def test_deferred_lock_without_binding_does_not_crash():
    """锁还没就绪时退化成"不加锁"，不能让记账抛异常把请求搞挂。"""
    from jobs.main import _DeferredLock

    with _DeferredLock([]):
        pass


def test_recorder_records_calls(conn):
    """基本行为：白名单 scope 记一条，其它 scope 不动（避免与循环双计）。"""
    from core.clock import FixedClock
    from datetime import datetime

    from tests.helpers import SH

    rec = make_recorder(conn, FixedClock(datetime(2026, 11, 30, 9, 0, tzinfo=SH)))
    rec("members")
    rec("pool")                       # 由循环自己记，钩子不该重复记
    rows = conn.execute("SELECT scope FROM upstream_calls").fetchall()
    assert [r[0] for r in rows] == ["members"]
