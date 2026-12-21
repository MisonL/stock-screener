"""**收盘清扫不能被"醒着"的分支饿死**（v0.2.222）。

2026-12-07 生产现场：
- 15 条通道 B 名额在 09:2x 用光；
- 闹钟按设计不认领，留在 `pending`（56 条）；
- 收盘清扫只写在 `run()` 的「不醒」分支，而 `in_session` 到 15:05 才硬停——
  15:00-15:05 这段仍在"醒着"的窗口没有机会跑清扫；
- 结果：`review.missed_alarms.20261207` 与 `agent_close.20261207` 都没写，
  用户整个下午没有任何推送，也没收到"这些回访没跑成"的说明。

⚠️ v0.2.227 评审更正：原文（以及 v0.2.222 的注释）写成「`should_wake()` 看到
"有到期闹钟"就一直返回 True」，这是错的——`should_wake()` 只看 `in_session()`
与是否交易日，**根本不看闹钟**。
"""

from datetime import datetime
from types import SimpleNamespace

from agent.main import AgentMain


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


class _Conn:
    """只回答"当天有没有写标记"，其余一律当没有。"""

    def __init__(self):
        self.marks = set()

    def execute(self, sql, params=()):
        if "FROM job_state WHERE name" in sql and "agent_close" not in sql:
            return self
        if "SELECT 1 FROM job_state" in sql:
            return self
        return self

    def fetchone(self):
        return None

    def commit(self):
        pass


def _agent(when):
    b = AgentMain.__new__(AgentMain)
    b.clock = _Clock(when)
    b.deps = SimpleNamespace(conn=_Conn())
    b.calls = []

    def _sweep():
        b.calls.append("sweep")
        return True

    def _mark():
        b.calls.append("mark")

    b.close_sweep = _sweep
    b._mark_close_done = _mark
    b._is_trading_day = lambda now: True
    b._close_done = lambda: False
    return b


def test_sweep_runs_after_close_even_when_awake():
    """收盘后 15:10，只要还没收尾就必须尝试——与"醒着/睡着"无关。"""
    b = _agent(datetime(2026, 12, 7, 15, 10))
    b._maybe_close_sweep(b.clock.now())
    assert b.calls == ["sweep", "mark"], f"收盘清扫没被触发：{b.calls}"


def test_sweep_does_nothing_before_close():
    b = _agent(datetime(2026, 12, 7, 14, 30))
    b._maybe_close_sweep(b.clock.now())
    assert b.calls == [], "收盘前不该跑清扫"


def test_sweep_does_nothing_on_non_trading_day():
    b = _agent(datetime(2026, 12, 6, 15, 10))       # 周日
    b._is_trading_day = lambda now: False
    b._maybe_close_sweep(b.clock.now())
    assert b.calls == [], "非交易日不该跑清扫"


def test_sweep_does_not_mark_when_incomplete():
    """清扫返回 False（数据没好/推送没成功）就不能写标记，下一轮还来。"""
    b = _agent(datetime(2026, 12, 7, 15, 10))
    b.close_sweep = lambda: (b.calls.append("sweep"), False)[1]
    b._maybe_close_sweep(b.clock.now())
    assert b.calls == ["sweep"], "清扫没完成却写了完成标记，当天再也不会重试"


def test_sweep_failure_does_not_raise():
    """清扫抛异常不能拖死主循环。"""
    b = _agent(datetime(2026, 12, 7, 15, 10))

    def _boom():
        raise RuntimeError("数据库锁住了")

    b.close_sweep = _boom
    b._maybe_close_sweep(b.clock.now())          # 不该抛
    # **断言当前为空，不只看"没抛"**（v0.2.226，评审指出）：原来这条没有任何
    # 断言，把 except 分支误写成 `_mark_close_done()` 也照样绿——那会把"清扫失败"
    # 记成"已完成"，当天再也不会重试。
    assert b.calls == [], f"清扫抛异常却留下了动作：{b.calls}"


def test_both_paths_actually_call_the_helper():
    """原始 bug 不是 helper 坏了，是**没人调它**。

    所以必须钉住调用点：醒着的 `_once` 和睡着的 `run()` 都要有。
    只测 helper 自身行为会完美地漏掉这个 bug。
    """
    import inspect

    once_src = inspect.getsource(AgentMain._once)
    run_src = inspect.getsource(AgentMain.run)
    # v0.2.227 起调用改成 `asyncio.to_thread(self._maybe_close_sweep, now)`，
    # 不再带左括号；"是否放线程"由下面的 AST 用例单独钉住。
    assert "_maybe_close_sweep" in once_src, (
        "醒着的路径没有调用收盘清扫——通道 B 满时又会回到 2026-12-07 那种"
        "永远收不了尾、也不发通知的状态")
    assert "_maybe_close_sweep" in run_src, "睡着的路径丢了收盘清扫"


def test_close_sweep_is_offloaded_from_the_loop():
    """收盘清扫含推送（ntfy 默认 10 秒超时），两条路径都不能同步跑在主循环上。

    v0.2.227 评审 P1：`_maybe_close_sweep` 在 `_once()` 里同步调用，
    15:00-15:05 窗口内一次慢推送就能把心跳/闹钟一起卡住。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/main.py").read_text(encoding="utf-8"))
    for name in ("_once", "run"):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and n.name == name)
        threaded = set()
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == "to_thread"):
                continue
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Attribute):
                threaded.add(first.attr)
        assert "_maybe_close_sweep" in threaded, (
            f"{name}() 仍在事件循环里同步跑收盘清扫（含推送），没放 asyncio.to_thread")


def test_failed_sweep_backs_off_instead_of_retrying_every_2s():
    """清扫没完成时不要每 2 秒重试一次（v0.2.227 评审 P2）。

    `_once()` 是 2 秒一轮；15:00 日线还没落库时，`close_sweep()` 每轮都会
    重新查库、拼正文、尝试推送——直到 15:05 数据落地。退避 ≥60 秒。
    """
    from datetime import timedelta

    b = _agent(datetime(2026, 12, 7, 15, 10))
    b.close_sweep = lambda: (b.calls.append("sweep"), False)[1]
    t0 = b.clock.now()

    b._maybe_close_sweep(t0)
    b._maybe_close_sweep(t0 + timedelta(seconds=30))
    assert b.calls == ["sweep"], f"30 秒内又重试了一次：{b.calls}"

    b._maybe_close_sweep(t0 + timedelta(seconds=61))
    assert b.calls == ["sweep", "sweep"], "退避 60 秒后仍未重试"
