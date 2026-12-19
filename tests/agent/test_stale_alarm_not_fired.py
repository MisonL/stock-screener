"""太迟的闹钟不再补跑（v0.2.255）。

生产实测（`agent_schedule` JOIN `agent_turn.fired_turn`，全部 56 条 fired）：

    迟到分钟  p50=202  p75=216  p90=271  p95=278
    迟到 > 60 分钟的已触发闹钟：35 条，1,600,001 输入 token
    （占全部闹钟回合 2,283,609 输入 token 的 70%）

    2026-12-17：24 条闹钟在 09:16–09:33 排下（都写着「开盘后看…」），
    上午通道 B 的 8 条名额 09:35 用满 → 闸门把闹钟全部扣住 → 到 13:00 / 14:00
    窗口重开才放行 → 14:02–14:27 连续 10 个闹钟回合（约 91.6 万输入 token、
    17 分钟墙钟），其中 3 个直接以「没有新内容 / 21 秒前刚答过」收尾；
    当天 14:29 预算耗尽。

闹钟的 note 是「此刻」的问题（「开盘 6 分钟后看…」）。下午 2 点再回答它，
用的是 14:00 的数据——问题和答案错位。迟到超 `ALARM_MAX_LATE_MIN` 的
**不认领、不运行**，留在 pending：15:05 收盘清扫的 `_answer_missed_alarms`
本来就会用真实收盘数据把这些「没跑成」的回访答一遍（它只查 `status='pending'`），
`_answer_missed_alarms` 的 docstring 写的正是这个机制。

`ALARM_MAX_LATE_MIN` 取 120 分钟：保住 v0.2.90 的两个场景（进程 10:30 才拉起、
09:20 的回访迟到 70 分钟；盘中短暂重启，09:30 的回访 10:40 恢复迟到 70 分钟），
杀掉 3.5–4.5 小时的额度闸门积压（实测分布 p50 已经 202 分钟）。
"""

from datetime import datetime, timedelta

from agent.context import Rendered
from agent.loop import Deps
from agent.main import AgentMain
from agent.push import AgentPusher
from agent.schedule import due_alarms, schedule_alarm
from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from llm.budget import Budget
from llm.tools import ToolRegistry
from tests.agent.test_loop import FakeLlm
from tests.agent.test_shadow_and_drill import FakeNtfy, _silent
from tests.helpers import SH
from pathlib import Path


def _alarm(conn, due, note, now):
    schedule_alarm(conn, turn_id=1, due_at=due.isoformat(), market="cn_main",
                   target="sh600519", note=note, now=now)


def test_due_alarms_excludes_ones_older_than_min_due(conn):
    """`min_due` 之前到期的闹钟不再算「到期」。"""
    now = datetime(2026, 12, 17, 14, 0, tzinfo=SH)
    _alarm(conn, now - timedelta(hours=4), "四小时前的", now)
    _alarm(conn, now - timedelta(minutes=5), "五分钟前的", now)
    fresh_from = (now - timedelta(minutes=120)).isoformat()

    clock_alarms = due_alarms(conn, now)
    assert len(clock_alarms) == 2, "前提不成立：两条都到期"
    kept = due_alarms(conn, now, min_due=fresh_from)
    assert [a["note"] for a in kept] == ["五分钟前的"], (
        f"太迟的闹钟仍被取出：{[a['note'] for a in kept]}")


async def test_once_does_not_fire_a_stale_alarm_and_leaves_it_pending(tmp_path):
    """迟到 > 2 小时的闹钟不被认领（留给收盘补答）；同一轮的正常闹钟照跑。"""
    cfg = load_config(Path("config"))
    conn = connect(tmp_path / "stale_fire.db")
    migrate(conn)
    now = datetime(2026, 11, 20, 9, 15, tzinfo=SH)
    clock = FixedClock(now)

    _alarm(conn, now - timedelta(hours=3), "开盘后看的陈货", now)
    _alarm(conn, now - timedelta(minutes=1), "刚到期的新闹钟", now)

    llm = FakeLlm([_silent("回访完成"), _silent("回访完成")])
    deps = Deps(conn=conn, cfg=cfg, clock=clock, llm=llm,
                budget=Budget(conn, "agent", cfg.llm.budget.agent, clock=clock),
                tools=ToolRegistry(conn, cfg, clock, mcp=None),
                render=lambda t: Rendered("…", 1, False, {}),
                pusher=AgentPusher(conn, FakeNtfy(), cfg, clock),
                westock=None)
    deps.conn_factory = lambda: conn
    deps.alert = lambda *a, **k: None

    main = AgentMain(deps, clock)
    main._last_day = clock.today()
    await main._once()

    rows = dict(conn.execute("SELECT note, status FROM agent_schedule").fetchall())
    assert rows["开盘后看的陈货"] == "pending", (
        f"3 小时前的闹钟被认领了（status={rows['开盘后看的陈货']}）")
    assert rows["刚到期的新闹钟"] == "fired", "正常闹钟被一起拦住了"

    turns = conn.execute(
        "SELECT count(*) FROM agent_turn WHERE wake_kind='alarm'").fetchone()[0]
    assert turns == 1, f"只该跑 1 个闹钟回合，实际 {turns}"
    fired = conn.execute(
        "SELECT s.note FROM agent_schedule s JOIN agent_turn t ON t.id = s.fired_turn"
        " WHERE s.status='fired'").fetchall()
    assert [r[0] for r in fired] == ["刚到期的新闹钟"]
