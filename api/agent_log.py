"""工作日志接口（计划 Task 13，spec §7.6.2）：`GET /api/agent-log`。

**沉默的回合也要在列表里**——这张表的灵魂是「为什么没说」，只列说话的回合等于把
最有信息量的那一半丢掉。
"""
from __future__ import annotations

import json

from fastapi import HTTPException, Query

# **没有模块级 router**：装配走 `register(app, ...)`（`api/routes.create_app` 调用）。
# 留一个空的 `router = APIRouter()` 只会误导后来人用 `include_router` 然后 404。


def _summary(conn, day: int, cfg) -> dict:
    detected = conn.execute("SELECT count(*) FROM event_log WHERE trade_date = ?",
                            (day,)).fetchone()[0]
    escalated = conn.execute(
        "SELECT count(*) FROM event_log WHERE trade_date = ? AND escalated = 1",
        (day,)).fetchone()[0]
    rows = conn.execute(
        "SELECT decision, count(*) FROM agent_turn WHERE substr(ts, 1, 10) = ?"
        " GROUP BY decision", (_iso_day(day),)).fetchall()
    counts = {r[0]: int(r[1]) for r in rows}
    tok = conn.execute(
        "SELECT COALESCE(sum(tokens_in), 0), COALESCE(sum(tokens_out), 0) FROM agent_turn"
        " WHERE substr(ts, 1, 10) = ?", (_iso_day(day),)).fetchone()
    pricing = getattr(cfg.llm, "pricing", None)
    cost = 0.0
    is_estimate = True
    if pricing is not None:
        cost = (int(tok[0]) / 1e6 * float(getattr(pricing, "in_cny_per_mtok", 0.0))
                + int(tok[1]) / 1e6 * float(getattr(pricing, "out_cny_per_mtok", 0.0)))
        is_estimate = bool(getattr(pricing, "is_estimate", True))
    return {"detected": int(detected), "escalated": int(escalated),
            "spoke": counts.get("speak", 0), "silent": counts.get("silent", 0),
            "cost_cny": round(cost, 4), "pricing_is_estimate": is_estimate}


def _iso_day(day: int) -> str:
    text = str(day)
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 else text


#: 回合列表上限。与 `PUSH_LOG_LIMIT` 同一个理由（那条早就有 LIMIT）：
#: `agent_turn` 在空转日会爆炸式增长 —— `api/watchdog.py` 的注释记录过
#: 单日 **17998 行**。按实测每回合约 428 字节，一次响应约 7.7MB，
#: 而前端 `/agent-log` 每 30 秒、首页每 60 秒各拉一次：
#: **最需要看日志（空转/死循环）的那一天，排障页每半分钟拖 7.7MB
#: 并渲染 1.8 万行 DOM**，恰好把排障能力本身压死。
#:
#: 取最近 N 条而不是最早的：出问题时人要看的是"最后怎么走偏的"。
TURNS_LIMIT = 500


def turns_for(conn, day: int, limit: int = TURNS_LIMIT) -> tuple[list[dict], bool]:
    """返回 `(turns, truncated)`。

    `truncated` 为真时前端必须说出来 —— 否则"只看到最近 500 条"会被
    当成"这一天只有 500 个回合"，正是这个项目反复栽的那类错。
    """
    # **用范围条件而不是 substr**（2026-11-30）：`substr(ts,1,10) = ?` 是
    # 表达式，`idx_turn_ts` 完全用不上 —— agent_turn 空转日单日上万行，
    # 每次都是全表扫描，而这个端点每 30 秒被拉一次。
    # `ts` 是 ISO 字符串（`2026-11-30T09:30:00+08:00`），所以
    # `ts >= 'YYYY-MM-DD' AND ts < 'YYYY-MM-DD~'` 与 substr 等价，
    # 且能走索引（`~` 是 ASCII 0x7E，比日期后可能出现的任何字符都大）。
    _day_s = _iso_day(day)
    _lo, _hi = _day_s, _day_s + "~"
    total = conn.execute(
        "SELECT count(*) FROM agent_turn WHERE ts >= ? AND ts < ?",
        (_lo, _hi)).fetchone()[0]
    rows = conn.execute(
        "SELECT ts, wake_kind, decision, why, level, tool_calls, rounds, push_seq,"
        " schedule_next, context_digest, context_chars, context_truncated FROM agent_turn"
        " WHERE ts >= ? AND ts < ? ORDER BY id DESC LIMIT ?",
        (_lo, _hi, int(limit))).fetchall()
    rows = list(reversed(rows))          # 取最近 N 条，但按时间正序展示
    out = []
    for r in rows:
        tools = r[5]
        try:
            tools = json.loads(tools) if tools else []
        except (TypeError, ValueError):
            tools = []
        out.append({"ts": r[0], "wake_kind": r[1], "decision": r[2], "why": r[3],
                    "level": r[4], "tool_calls": tools, "rounds": r[6],
                    "push_seq": r[7], "schedule_next": r[8],
                    # 「看了什么」：日志页要显示这一回合读了多少上下文、有没有被裁
                    "context_digest": r[9], "context_chars": r[10],
                    "context_truncated": bool(r[11])})
    return out, total > len(out)


#: 推送历史最多返回多少行（一天正常几十条，给足余量但不至于把页面拖垮）
PUSH_LOG_LIMIT = 500


def push_rows_for(conn, day: int, limit: int = PUSH_LOG_LIMIT) -> list[dict]:
    """当日 `push_log` 明细。

    **这个接口原来不存在**，于是"今天那条为什么没收到"只能 SSH 进库查：
    失败、被抑制、审计行全都不可见，用户在网页上只能看到一枚通道级徽标。
    """
    rows = conn.execute(
        "SELECT ts, code, kind, level, seq_id, segment, status, body, error, ntfy_id"
        " FROM push_log WHERE trade_date = ? ORDER BY id DESC LIMIT ?",
        (day, int(limit))).fetchall()
    return [{"ts": r[0], "code": r[1], "kind": r[2], "level": r[3], "seq_id": r[4],
             "segment": r[5], "status": r[6],
             # **正文要截断**：合并批的 body 可能上千字，整页拉下来没有意义
             "body": (r[7] or "")[:500], "error": r[8], "ntfy_id": r[9]}
            for r in rows]


def push_counts(conn, day: int) -> dict:
    """按状态汇总，页面顶部显示一行。"""
    rows = conn.execute(
        "SELECT status, count(*) FROM push_log WHERE trade_date = ? GROUP BY status",
        (day,)).fetchall()
    return {r[0]: r[1] for r in rows}


def _day_param(date: str | None, clock) -> int:
    """把查询串里的 `date` 解析成 YYYYMMDD 整数。

    ⚠️ 非法值必须 **422**，不能静默回退到"今天"（2026-11-28 修）。

    原先两处都是：

        day = int(date) if date and str(date).isdigit() and len(str(date)) == 8 else clock.today()

    于是 `?date=2026-11-28`（带横杠）、`?date=2026113`（少一位）这类拼写错误
    会被**悄悄当成今天**，页面显示的是今天的日志，而用户以为在看那一天。
    这是"你要的东西不存在"被呈现成"你要的就是这个"——比返回空更危险，
    因为空至少会让人怀疑地址。
    """
    if date is None or date == "":
        return clock.today()
    raw = str(date)
    if not (raw.isdigit() and len(raw) == 8):
        raise HTTPException(
            status_code=422,
            detail=f"date 必须是 8 位 YYYYMMDD（收到 {raw!r}）",
        )
    return int(raw)


def register(app, conn_factory, clock, cfg) -> None:
    @app.get("/api/agent-log")
    def agent_log(date: str | None = Query(None)):
        day = _day_param(date, clock)
        conn = conn_factory()
        turns, truncated = turns_for(conn, day)
        return {"summary": _summary(conn, day, cfg), "turns": turns,
                # 截断必须说出来：否则"只看到最近 500 条"会被当成
                # "这一天只有 500 个回合"（2026-11-29）。
                "turns_truncated": truncated}

    @app.get("/api/push-log")
    def push_log(date: str | None = Query(None)):
        """推送历史：**每一条的最终状态与失败原因**。

        查询串里的 `date` 用 `YYYYMMDD`（与 `/api/agent-log` 同口径）。
        """
        day = _day_param(date, clock)
        conn = conn_factory()
        return {"date": day, "counts": push_counts(conn, day),
                "rows": push_rows_for(conn, day)}
