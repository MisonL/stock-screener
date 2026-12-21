"""预算预扣除尽后 agent 静默停摆，必须推一条通知（v0.2.254）。

生产 2026-12-16 / 12-17 实测（读 `llm_budget` + `agent_turn` + `event_log`）：

    | 日期   | 预扣已用（输入 / 输出）            | 最后一条回合       | 其后被标 expired 的事件 |
    |--------|-------------------------------------|--------------------|-------------------------|
    | 12-16  | 8,687,169 / 10,500,000 ; 1,100,000 顶满 | 14:40:19           | 5                       |
    | 12-17  | 10,496,238 / 10,500,000 ; 1,079,000 | 14:29:29           | 7                       |
    | 正常日 | 3.5-4.1M / 10.5M ; 0.39-0.54M / 1.1M | 14:58-15:02        | 0                       |

    两天真实用量只有限额的 41% / 52%（输入）与 26% / 18%（输出）——是保守预扣先用完。
    当时唯一的痕迹是容器日志里一行 warning（`budget_gap_note`，且 `_gap_noted_day`
    是内存标记，容器一重启就丢），watchdog 又因 `budget_exhausted` 刻意静音：
    手机上一个字都收不到，只有"下午忽然不说话"。

与 `_notify_cap_exhausted` 同一套约束：豁免总上限与通道 B 上限（`agent_note_ops`），
**发出去才写幂等键**；本分支每 2 秒跑一次，发送失败要按 `BUDGET_NOTICE_RETRY_S` 退避。
"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

from agent.main import BUDGET_NOTICE_RETRY_S, AgentMain
from tests.agent.test_main import env  # noqa: F401  —— 复用跑真实 `_once()` 的 fixture
from tests.helpers import SH


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


class _Pusher:
    def __init__(self, ret="seq-1"):
        self.calls = []
        self.ret = ret

    def agent_note(self, decision, grounded, code=None, target=None, **kw):
        self.calls.append((decision, kw))
        return self.ret


def _boss(conn, when=None, pusher=None, used=(10_500_000, 0),
          limits=(10_500_000, 1_100_000)):
    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(
        conn=conn, pusher=pusher,
        budget=SimpleNamespace(limit_in=limits[0], limit_out=limits[1],
                               _used=lambda: used))
    b.clock = _Clock(when or datetime(2026, 12, 17, 14, 29, tzinfo=SH))
    return b


def _audit(conn, real_in, real_out, day="2026-12-17"):
    with conn:
        conn.execute(
            "INSERT INTO token_audit(ts, pool, real_in, real_out, estimated,"
            " reserve_in, reserve_out, attempt_seq) VALUES (?, 'agent', ?, ?, 0, 0, 0, 1)",
            (f"{day}T14:00:00+08:00", real_in, real_out))


def test_budget_exhausted_pushes_one_exempt_ops_note(conn):
    """预扣用尽 → 推一条豁免通知，说清"预扣/真实"和何时恢复。"""
    p = _Pusher()
    b = _boss(conn, pusher=p, used=(10_496_238, 1_079_000))
    _audit(conn, 5_417_784, 193_191)
    b._notify_budget_exhausted(b.clock.now())

    assert len(p.calls) == 1, f"应推一条通知，实际 {len(p.calls)}"
    decision, kw = p.calls[0]
    assert decision.level == "P2" and decision.speak is True
    assert kw.get("exempt_from_total_cap") is True
    assert kw.get("exempt_from_channel_b_cap") is True
    body = decision.body
    assert "预扣已用 100%" in body, body
    assert "真实只用 52%" in body, body
    assert "14:29" in body, f"没说从几点起停摆：{body}"
    assert "明天开盘恢复" in body, f"没说什么时恢复：{body}"
    assert "llm.budget.agent" in body, f"没给出可操作的调整项：{body}"
    assert "**" not in body, f"ntfy 是纯文本，不能残留 markdown 强调：{body}"


def test_second_call_same_day_does_not_push_again(conn):
    p = _Pusher()
    b = _boss(conn, pusher=p)
    b._notify_budget_exhausted(b.clock.now())
    b._notify_budget_exhausted(b.clock.now())
    assert len(p.calls) == 1, "同一天重复推送"
    row = conn.execute(
        "SELECT 1 FROM job_state WHERE name = 'agent.budget_notice.20261217'").fetchone()
    assert row is not None, "幂等键没落下"


def test_failed_send_writes_no_key_and_backs_off(conn):
    """发送失败不写键；本分支 2 秒一轮，必须退避而不是每 2 秒撞一次 ntfy。"""
    p = _Pusher(ret=None)
    b = _boss(conn, pusher=p)
    t0 = b.clock.now()
    for _ in range(5):
        b._notify_budget_exhausted(t0)
    assert len(p.calls) == 1, f"发送失败后没有退避（试了 {len(p.calls)} 次）"
    row = conn.execute(
        "SELECT 1 FROM job_state WHERE name = 'agent.budget_notice.20261217'").fetchone()
    assert row is None, "发送失败却写了幂等键"

    b.clock._when = t0 + timedelta(seconds=BUDGET_NOTICE_RETRY_S + 1)
    p.ret = "seq-2"
    b._notify_budget_exhausted(b.clock.now())
    assert len(p.calls) == 2, "过了退避窗口没有重试"
    row = conn.execute(
        "SELECT 1 FROM job_state WHERE name = 'agent.budget_notice.20261217'").fetchone()
    assert row is not None, "重试成功后没写幂等键"


def test_no_pusher_and_empty_note_are_silent(conn):
    """没有推送通道（影子/测试）或诊断算不出来时不崩、不写键。"""
    b = _boss(conn, pusher=None)
    b._notify_budget_exhausted(b.clock.now())          # 不抛
    assert conn.execute("SELECT 1 FROM job_state WHERE name LIKE 'agent.budget_notice.%'"
                        ).fetchone() is None

    p = _Pusher()
    b2 = _boss(conn, pusher=p)
    b2.budget_gap_note = lambda: ""                    # 诊断算不出来
    b2._notify_budget_exhausted(b2.clock.now())
    assert p.calls == [], "诊断为空时不该推一条空话"
    assert conn.execute("SELECT 1 FROM job_state WHERE name LIKE 'agent.budget_notice.%'"
                        ).fetchone() is None


def test_once_wires_the_notice_through_the_real_loop(env):  # noqa: F811
    """走真实 `_once()`：额度写满 → 推一条 + 写键；下一轮不再推。"""
    b = env.main.deps.budget
    env.conn.execute(
        "INSERT OR REPLACE INTO llm_budget(day, pool, tokens_in, tokens_out)"
        " VALUES (?, 'agent', ?, 0)", (b.day, b.limit_in))
    env.conn.commit()

    asyncio.run(env.main._once())
    assert env.main.budget_exhausted is True, "前提不成立：额度没写满"
    assert env.pusher.agent_note_calls == 1, (
        f"额度耗尽没推通知（agent_note 调用 {env.pusher.agent_note_calls} 次）")
    assert env.conn.execute(
        "SELECT 1 FROM job_state WHERE name = 'agent.budget_notice.20261030'"
    ).fetchone() is not None

    asyncio.run(env.main._once())
    assert env.pusher.agent_note_calls == 1, "第二轮重复推送"


def test_budget_notice_is_offloaded_from_the_event_loop():
    """推送含 ntfy 调用（默认 10 秒超时），必须经 `asyncio.to_thread` 跑。"""
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/main.py").read_text(encoding="utf-8"))
    once = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_once")
    threaded = set()
    for node in ast.walk(once):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "to_thread"):
            continue
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Attribute):
            threaded.add(first.attr)
    assert "_notify_budget_exhausted" in threaded, (
        "_notify_budget_exhausted 在事件循环里同步推送（ntfy 一次可阻塞 10 秒）")
