"""`GET /api/agent-log` 与 agent_turn 归档。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from core.clock import FixedClock
from core.config import load_config
from core.db import connect, migrate
from tests.helpers import SH

CFG = load_config(__import__("pathlib").Path("config"))
T0 = datetime(2026, 10, 30, 10, 30, tzinfo=SH)
DAY = 20261030


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "log.db")
    migrate(conn)
    clock = FixedClock(T0)

    from api.agent_log import register
    from fastapi import FastAPI

    app = FastAPI()
    register(app, lambda: conn, clock, CFG)
    return type("E", (), dict(conn=conn, clock=clock, cfg=CFG,
                              client=TestClient(app)))


def _turn(env, *, decision="silent", why="无事可报", tokens=(100, 50), wake="heartbeat",
          days_ago=0):
    when = env.clock.now() - timedelta(days=days_ago)
    env.conn.execute(
        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, why,"
        " fallback, market, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (when.isoformat(), wake, "d", 1, decision, why, 0, "cn_main", tokens[0], tokens[1]))
    env.conn.commit()


def test_silent_turns_are_listed(env):
    """沉默的回合也要出现——「为什么没说」是这张表的信息主体。"""
    _turn(env, decision="silent", why="波动不足")
    _turn(env, decision="speak", why="跌破箱体")
    body = env.client.get("/api/agent-log").json()
    assert [t["decision"] for t in body["turns"]] == ["silent", "speak"]
    assert body["turns"][0]["why"] == "波动不足"


def test_summary_counts(env):
    for _ in range(3):
        env.conn.execute(
            "INSERT INTO event_log(ts, trade_date, market, kind, scope, target, payload,"
            " salience, escalated, agent_status, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (T0.isoformat(), DAY, "cn_main", "breakout", "stock", "sh600519", "{}", 0.5,
             1, "escalated", f"k{_}"))
    env.conn.commit()
    _turn(env, decision="speak")
    _turn(env, decision="silent")
    s = env.client.get("/api/agent-log").json()["summary"]
    assert s["detected"] == 3 and s["escalated"] == 3
    assert s["spoke"] == 1 and s["silent"] == 1


def test_cost_uses_configured_pricing(env):
    """单价来自 `config/llm.yaml`（不是代码里写死的数字）。"""
    _turn(env, tokens=(1_000_000, 1_000_000))
    s = env.client.get("/api/agent-log").json()["summary"]
    p = CFG.llm.pricing
    expected = p.in_cny_per_mtok + p.out_cny_per_mtok
    assert s["cost_cny"] == pytest.approx(round(expected, 4), abs=1e-4)
    assert s["pricing_is_estimate"] is True


def test_date_filter_selects_other_day(env):
    _turn(env, why="今天的")
    _turn(env, why="昨天的", days_ago=1)
    body = env.client.get("/api/agent-log?date=20261029").json()
    assert [t["why"] for t in body["turns"]] == ["昨天的"]


def test_bad_date_does_not_silently_fall_back_to_today(env):
    """非法 date 必须 422，**不许**静默回退到今天（2026-11-28 修）。

    旧版这条测试叫 `test_bad_date_falls_back_to_today`，把 bug 当成正确
    行为锁住了：拼错日期 → 页面显示今天的日志，用户以为在看那一天。
    "你要的东西不存在"被呈现成"你要的就是这个"，比返回空更危险。
    """
    _turn(env, why="今天的")
    r = env.client.get("/api/agent-log?date=not-a-date")
    assert r.status_code == 422
    assert "YYYYMMDD" in r.json()["detail"]


def test_tool_calls_decoded(env):
    env.conn.execute(
        "INSERT INTO agent_turn(ts, wake_kind, context_digest, rounds, decision, fallback,"
        " market, tool_calls) VALUES (?,?,?,?,?,?,?,?)",
        (T0.isoformat(), "event", "d", 2, "speak", 0, "cn_main",
         json.dumps([{"name": "get_quote", "args": {"code": "sh600519"}}])))
    env.conn.commit()
    t = env.client.get("/api/agent-log").json()["turns"][0]
    assert t["tool_calls"][0]["name"] == "get_quote"


# ---- 归档 --------------------------------------------------------------

def test_archive_moves_old_turns_and_keeps_total(env):
    from jobs.archive import run

    _turn(env, days_ago=100)
    _turn(env, days_ago=0)
    before = env.conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
    out = run(env.conn, env.clock)
    after = (env.conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
             + env.conn.execute("SELECT count(*) FROM agent_turn_archive").fetchone()[0])
    assert out["archived"] == 1 and out["deleted"] == 1
    assert after == before


def test_archive_nulls_memory_reference(env):
    """长期记忆引用 90 天前的回合：直接 DELETE 会 FOREIGN KEY constraint failed。"""
    from jobs.archive import run

    _turn(env, days_ago=100)
    turn_id = env.conn.execute("SELECT max(id) FROM agent_turn").fetchone()[0]
    env.conn.execute(
        "INSERT INTO agent_memory(created_at, scope, kind, content, source_turn_id)"
        " VALUES (?,?,?,?,?)", (T0.isoformat(), "stock", "judgment", "长期判断", turn_id))
    env.conn.commit()
    run(env.conn, env.clock)
    row = env.conn.execute("SELECT source_turn_id FROM agent_memory").fetchone()
    assert row[0] is None
    assert env.conn.execute("SELECT count(*) FROM agent_memory").fetchone()[0] == 1


def test_archive_is_rerunnable(env):
    """重跑（或上次在「插完、删前」崩溃）不能因 UNIQUE 冲突整体失败。"""
    from jobs.archive import run

    _turn(env, days_ago=100)
    turn_id = env.conn.execute("SELECT max(id) FROM agent_turn").fetchone()[0]
    from jobs.archive import _ARCHIVE_COLS

    cols = _ARCHIVE_COLS.split(",")
    snapshot = env.conn.execute(
        f"SELECT {_ARCHIVE_COLS} FROM agent_turn WHERE id = ?", (turn_id,)).fetchone()
    run(env.conn, env.clock)
    # 把**逐列完全相同的一行**再塞回原表，模拟上次在「插完、删前」崩溃。
    # 必须复制全部归档列：少写一列（比如 why 留空）就变成「另一行」，
    # 按全列相等判断时会正确地不删——那是测试造错了数据，不是实现的问题。
    env.conn.execute(
        f"INSERT INTO agent_turn({_ARCHIVE_COLS}) VALUES"
        f" ({','.join('?' * len(cols))})", tuple(snapshot))
    env.conn.commit()
    out = run(env.conn, env.clock)          # 不能抛（原来会 UNIQUE constraint failed）
    # 重跑时这一行「内容与归档表里的完全相同」，归档不动、原表清掉即可
    assert out["deleted"] == 1
    assert env.conn.execute("SELECT count(*) FROM agent_turn_archive").fetchone()[0] == 1
    assert env.conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0] == 0


def test_archive_does_not_drop_reused_id(env):
    """P2-11：`agent_turn.id` 是普通 INTEGER PRIMARY KEY，会被新回合重用。

    归档表里已有同 id 的旧行时，`INSERT OR IGNORE` 会把**新行**悄悄丢掉，
    随后 DELETE 又把它删了——日志直接消失。必须按 (id, ts, decision) 三元组判断。
    """
    from jobs.archive import run

    _turn(env, why="很老的回合", days_ago=100)
    old_id = env.conn.execute("SELECT max(id) FROM agent_turn").fetchone()[0]
    run(env.conn, env.clock)
    # 手工造一个「id 被重用」的新回合（时间也是 100 天前，但内容不同）
    env.conn.execute(
        "INSERT INTO agent_turn(id, ts, wake_kind, context_digest, rounds, decision, why,"
        " fallback, market) VALUES (?,?,?,?,?,?,?,?,?)",
        (old_id, (T0 - timedelta(days=101)).isoformat(), "heartbeat", "d", 1, "silent",
         "另一条被重用的 id", 0, "cn_main"))
    env.conn.commit()

    out = run(env.conn, env.clock)
    archived = env.conn.execute("SELECT why FROM agent_turn_archive WHERE id = ?",
                                (old_id,)).fetchall()
    assert len(archived) == 1 and archived[0][0] == "很老的回合"
    # 归档表 id 是主键，同 id 两行存不下：新行既不归档也不删，必须被报告出来，
    # 不能像原来那样 INSERT OR IGNORE 吞掉 + DELETE 删掉
    kept = env.conn.execute("SELECT why FROM agent_turn").fetchall()
    assert [r[0] for r in kept] == ["另一条被重用的 id"]
    assert out["leftover"] == 1, "未归档的行必须报告，静默丢才是真事故"


def test_archive_keeps_row_that_was_not_fully_archived(env):
    """P2：同 (id, ts, decision, context_digest) 但 `why` 不同的行没被真正搬走。

    只比四列就删 → 一行**从未归档**的日志被静默删除。必须逐列相等才删。
    """
    from jobs.archive import run, _ARCHIVE_COLS

    _turn(env, days_ago=100)
    turn_id = env.conn.execute("SELECT max(id) FROM agent_turn").fetchone()[0]
    run(env.conn, env.clock)
    # 同 id、同 ts、同 decision、同 digest，只有 why 不同
    row = env.conn.execute(
        f"SELECT {_ARCHIVE_COLS} FROM agent_turn_archive WHERE id = ?", (turn_id,)).fetchone()
    cols = _ARCHIVE_COLS.split(",")
    values = list(row)
    values[cols.index(" why")] = "这条没被归档过"
    env.conn.execute(
        f"INSERT INTO agent_turn({_ARCHIVE_COLS}) VALUES ({','.join('?' * len(cols))})",
        tuple(values))
    env.conn.commit()

    out = run(env.conn, env.clock)
    kept = env.conn.execute("SELECT why FROM agent_turn WHERE id = ?", (turn_id,)).fetchall()
    assert [r[0] for r in kept] == ["这条没被归档过"], "没归档的行被删了"
    assert out["leftover"] == 1


def test_push_log_endpoint_lists_failures_with_reasons(env):
    """`GET /api/push-log` 必须能列出**失败记录与原因**。

    这条接口原来不存在："今天那条为什么没收到"只能 SSH 进库查，
    失败/被抑制/审计行在网页上完全不可见，只有一枚通道级徽标。
    """
    conn = env.conn
    day = env.clock.today()
    conn.execute(
        "INSERT INTO push_log(ts, code, kind, level, seq_id, segment, body, trade_date,"
        " status, error) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (env.clock.now().isoformat(), "sh600519", "breakout", "P2", "s-1", 1,
         "放量突破", day, "failed", "通道 503"))
    conn.execute(
        "INSERT INTO push_log(ts, code, kind, level, seq_id, segment, body, trade_date, status)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (env.clock.now().isoformat(), "sh600000", "breakdown", "P2", "s-2", 1,
         "跌破", day, "suppressed"))
    conn.commit()

    body = env.client.get(f"/api/push-log?date={day}").json()
    assert body["counts"]["failed"] == 1
    assert body["counts"]["suppressed"] == 1
    failed = [r for r in body["rows"] if r["status"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["error"] == "通道 503", "失败原因没有返回"
    assert failed[0]["code"] == "sh600519"


# ---- date 参数的非法值（2026-11-28）-------------------------------------
# 原先两处都是 `int(date) if ... else clock.today()`：`?date=2026-11-28`
# 这类拼写错误被**悄悄当成今天**，页面显示今天的日志，用户以为在看那一天。
# "你要的东西不存在"被呈现成"你要的就是这个"——比返回空更危险，
# 因为空至少会让人怀疑地址。

def test_agent_log_rejects_malformed_date(api, tmp_db):
    import asyncio

    async def run():
        async with api() as client:
            return [await client.get(f"/api/agent-log?date={d}")
                    for d in ("2026-11-28", "2026113", "202611288", "abc", "20261128.0")]

    for r in asyncio.run(run()):
        assert r.status_code == 422, f"非法 date 返回了 {r.status_code}，会被当成今天"
        assert "YYYYMMDD" in r.json()["detail"]


def test_push_log_rejects_malformed_date(api, tmp_db):
    import asyncio

    async def run():
        async with api() as client:
            return await client.get("/api/push-log?date=2026-11-28")

    r = asyncio.run(run())
    assert r.status_code == 422


def test_agent_log_accepts_absent_or_valid_date(api, tmp_db):
    """不带 date / 带合法 date 都要正常 —— 别把收紧写成一律拒绝。"""
    import asyncio

    async def run():
        async with api() as client:
            return [await client.get(p) for p in
                    ("/api/agent-log", "/api/agent-log?date=", "/api/agent-log?date=20261128",
                     "/api/push-log", "/api/push-log?date=20261128")]

    for r in asyncio.run(run()):
        assert r.status_code == 200, f"{r.status_code}"


def test_turn_query_uses_a_range_not_substr(tmp_db):
    """回合查询必须能用索引（2026-11-30）。

    `substr(ts,1,10) = ?` 是表达式，`idx_turn_ts` 完全用不上 ——
    agent_turn 空转日单日上万行，每次都是全表扫描，而这个端点每 30 秒
    被拉一次。改成 `ts >= ? AND ts < ?` 后才走索引。
    """
    import sqlite3

    from api import agent_log

    # 插入两天的数据，确认边界正确（不串日）
    for ts in ("2026-10-30T00:00:00+08:00", "2026-10-30T23:59:59+08:00",
               "2026-10-31T00:00:00+08:00"):
        tmp_db.execute(
            "INSERT INTO agent_turn(ts, wake_kind, context_digest, tool_calls,"
            " rounds, decision, why, fallback, market) VALUES (?,?,?,?,?,?,?,?,?)",
            (ts, "heartbeat", "d", "[]", 1, "silent", "", 0, "cn_main"))
    tmp_db.commit()

    turns, truncated = agent_log.turns_for(tmp_db, 20261030)
    assert len(turns) == 2, f"日期边界不对：{len(turns)} 条（应为当天 2 条）"
    assert not truncated

    # 执行计划必须用到索引，不能是 SCAN
    row = tmp_db.execute(
        "EXPLAIN QUERY PLAN SELECT count(*) FROM agent_turn WHERE ts >= ? AND ts < ?",
        ("2026-10-30", "2026-10-30~")).fetchone()
    text = " ".join(str(x) for x in tuple(row))
    assert "idx_turn_ts" in text, f"仍然全表扫描：{text}"

    # **还必须断言源码里没有退回 substr**：上面那条 EXPLAIN 测的是一条
    # 独立的 SQL，实现退回 `substr(ts,1,10)` 时它照样绿（第一版就是这样，
    # 注入时不红）。这里直接看 `turns_for` 的源码。
    import inspect

    # **必须跳过注释**：实现里的说明文字写着 `substr(ts,1,10)`，
    # 不跳过会把自己的注释当成违规（第一版就是这么红的）。
    code = "\n".join(
        ln for ln in inspect.getsource(agent_log.turns_for).split("\n")
        if not ln.lstrip().startswith("#"))
    assert "substr(ts" not in code, (
        "turns_for 又用 substr 过滤日期了 —— 那是表达式，idx_turn_ts 用不上，"
        "agent_turn 空转日上万行时每次全表扫描")
