"""预渲染上下文（计划 Task 8，spec §7.5.1）：把「模型该看到什么」算好再喂，不让它自己翻库。

四段顺序固定，裁的时候**从后往前**裁（越靠后越可丢）：

1. 事件本身（不裁）——这是这次唤醒的全部理由。
2. 该票最近 3 根日线 + 箱体上下沿（raw 口径）+ 今日已推送（不裁）。
3. 同板块/同时段其它事件（最多 8 条，按 salience 取最高）+ 该票/该板块的记忆（最多 3 条）。
4. 自己今天说过什么（最近 10 条 `why`）。

仍超预算 → **只留前两段**，`truncated=True`。宁可少说，也不能把第一段裁掉——
模型会拿着半截上下文一本正经地讲另一件事。

第一段（事件行 / 心跳摘要行）里还捎一句**今日回访容量**（`_review_room`）：
它必须跟着不可裁剪的那段走，否则模型在事件最多的那些回合里又变成"看不见名额"，
照旧承诺排不下的回访。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agent.schedule import followup_room


DEFAULT_MAX_CHARS = 6000
#: **兜底值**。真实来源是 `config/agent.yaml::context.*`（v0.2.105 接线）。
#:
#: 审计发现 `context.sector_events / own_history` 两个键全仓零读取，真值写死在
#: 这里，而同一段的 `context.max_chars` 却是真读的
#: ——同一段配置里一半生效一半不生效，是最难查的一种。
#: `OWN_HISTORY_TAIL` 更是连代码里都没人用，已删除。
SECTOR_EVENTS = 8
OWN_HISTORY = 10
BOX_BARS = 3


@dataclass
class Rendered:
    text: str
    chars: int
    truncated: bool
    ctx: dict = field(default_factory=dict)


def _budget(cfg) -> int:
    try:
        return int(cfg.agent.context.max_chars)
    except AttributeError:
        return DEFAULT_MAX_CHARS


def _rel(ts: str, now: datetime) -> str:
    try:
        delta = (now - datetime.fromisoformat(ts)).total_seconds()
    except (TypeError, ValueError):
        return "?"
    return f"{int(delta)}秒前" if delta < 60 else f"{int(delta // 60)}分钟前"


def _shown_value(payload) -> str:
    """事件行里跟在 kind 后面的那个数：有价格报价格，没价格报涨跌幅。

    `auction_anomaly` / `auction_vol` / `watch_rule` / `index_move` / `sector_move`
    的 payload 里没有 `price` 只有 `chg`——原来一律显示 `-`，模型只能再调工具去
    查（生产里大量回合都在补这几次查询）。涨跌幅就是判断要不要开口要的那个数。
    """
    price = payload.get("price")
    if isinstance(price, (int, float)):
        return f"{float(price):.2f}"
    chg = payload.get("chg")
    if isinstance(chg, (int, float)):
        return f"{float(chg):+.1%}"
    return "-"


def _event_block(group) -> tuple[str, list[dict]]:
    lines = []
    rows = []
    for e in group.events:
        price = e.payload.get("price")
        lines.append(f"- {e.target or e.payload.get('code') or '-'} {e.kind} "
                     f"{_shown_value(e.payload)}（{e.ts}）")
        rows.append({"code": e.target or e.payload.get("code"), "kind": e.kind,
                     "price": price, "ts": e.ts})
    return "\n".join(lines), rows


def _bars_block(conn, group, anchor: int) -> tuple[str, list[dict]]:
    code = group.events[0].target or group.events[0].payload.get("code")
    bars = []
    if code:
        bars = [{"date": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4]}
                for r in conn.execute(
                    "SELECT date, open, high, low, close FROM daily_bars WHERE code = ?"
                    " AND date < ? ORDER BY date DESC LIMIT ?", (code, anchor, BOX_BARS))]
        bars.reverse()
    box = conn.execute(
        "SELECT box_high_raw, box_low_raw, close_raw FROM pool WHERE code = ?"
        " ORDER BY trade_date DESC LIMIT 1", (code,)).fetchone()
    day = conn.execute("SELECT trade_date FROM pool WHERE market = ?"
                       " ORDER BY trade_date DESC LIMIT 1", (group.market,)).fetchone()
    pushed = conn.execute(
        "SELECT count(*) FROM push_log WHERE trade_date = ? AND status IN ('pending','accepted')",
        (anchor,)).fetchone()[0] if _has_push_log(conn) else 0
    lines = ["【个股】" + (code or "-")]
    for b in bars:
        lines.append(f"- {b['date']} 开{b['open']} 高{b['high']} 低{b['low']} 收{b['close']}")
    if box is not None:
        lines.append(f"- 箱体上沿 {box[0]} 下沿 {box[1]}（{day[0] if day else '-'} 池子）")
    lines.append(f"- 今日已推送 {pushed} 条")
    return "\n".join(lines), {"bars": bars, "box_high": box[0] if box else None,
                              "box_low": box[1] if box else None, "pushed": pushed}


def _has_push_log(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='push_log'"
                        ).fetchone() is not None


def _limit(cfg, name: str, fallback: int) -> int:
    """从 `cfg.agent.context.<name>` 取一个正整数上限，取不到用兜底值。

    **`context.sector_events` / `context.own_history` 曾经是死配置**
    （v0.2.105 之前全仓零读取，真值写死在模块常量里），而同一段的
    `context.max_chars` 却是真读的——一半生效一半不生效最难查。
    """
    try:
        val = getattr(getattr(cfg, "agent", None), "context", None)
        val = getattr(val, name, None)
        if val is not None and int(val) > 0:
            return int(val)
    except (TypeError, ValueError, AttributeError):
        pass
    return fallback


def _sector_block(conn, group, anchor: int, cfg=None) -> tuple[str, list[dict]]:
    """同板块/同时段其它事件：按 salience 取最高 N 条（不是按时间）。"""
    limit = _limit(cfg, "sector_events", SECTOR_EVENTS)
    industries = {e.industry for e in group.events if getattr(e, "industry", None)}
    seen = {e.id for e in group.events}
    rows = []
    # 同一屏的候选里同板块的代码会重复出现（两个板块的外层循环也会重复查同一个
    # 代码），缓存一次省掉 N 次查询。**必须建在循环外**（2026-12-11）：
    # 原来写在 `for r in ...` 的循环体里，每行重建一个空 dict，永远命中不了，
    # 一次渲染实际打了「板块数 × 候选行数」条 stock_meta 查询。
    _ind_cache: dict = {}
    for ind in industries:
        for r in conn.execute(
                "SELECT id, ts, target, kind, payload, salience FROM event_log"
                " WHERE trade_date = ? AND kind = ? ORDER BY salience DESC LIMIT ?",
                (anchor, group.events[0].kind, limit * 2)):
            if r[0] in seen:
                continue
            try:
                payload = json.loads(r[4]) if r[4] else {}
            except (TypeError, ValueError):
                payload = {}
            # **行业以 `stock_meta` 为准，不能只信 payload**（v0.2.177，审查发现）：
            # `attention.attach_industry()` 只把 industry 写进**内存里的事件对象**，
            # 从不落回 `event_log.payload`；而这里是从表里重新 SELECT 出来的 payload。
            # 于是 v0.2.165 修完"industry 从未写入"之后，这一段**依然 100% 不命中**，
            # 【同板块事件】永远不会出现——改的是一半。
            code_industry = payload.get("industry")
            if not code_industry:
                if r[2] not in _ind_cache:
                    meta = conn.execute(
                        "SELECT industry FROM stock_meta WHERE code = ?", (r[2],)).fetchone()
                    _ind_cache[r[2]] = (meta[0] if meta else None)
                code_industry = _ind_cache[r[2]]
            if code_industry != ind:
                continue
            rows.append({"id": r[0], "ts": r[1], "code": r[2], "kind": r[3],
                         "industry": ind, "salience": float(r[5])})
    rows.sort(key=lambda d: d["salience"], reverse=True)
    rows = rows[:limit]
    if not rows:
        return "", []
    lines = ["【同板块事件】"]
    for d in rows:
        lines.append(f"- {d['code']} {d['kind']} 显著度{d['salience']:.2f}")
    return "\n".join(lines), rows


def _history_block(conn, now: datetime, limit: int) -> tuple[str, list[dict]]:
    since = (now - timedelta(days=1)).date().isoformat()
    # **`suppressed` 不是"我说过"**（2026-12-11）：被门控丢弃的便签会写一条
    # 审计行留痕，把它读回上下文会让模型以为自己发过那条实际被丢掉的提醒。
    rows = conn.execute(
        "SELECT id, ts, why FROM agent_turn WHERE ts >= ? AND why IS NOT NULL AND why != ''"
        " AND wake_kind != 'suppressed'"
        " ORDER BY id DESC LIMIT ?", (since, int(limit))).fetchall()
    if not rows:
        return "", []
    lines = ["【我说过】"]
    for r in reversed(rows):
        lines.append(f"- {_rel(r[1], now)}：{r[2]}")
    return "\n".join(lines), [{"id": r[0], "ts": r[1], "why": r[2]} for r in rows]


def _review_room(conn, cfg, now: datetime) -> tuple[str, dict | None]:
    """「今天最多还能兑现几条回访」那一行，以及它的原始数据。

    **为什么必须有这一行**（v0.2.230）：v0.2.224 加排期闸门时的原话是
    「宁可少排、让模型在排期时做取舍」，但那个数从来没进过上下文——模型每轮照常
    承诺「我 30 分钟后再来看」，`_run()` 在推送**之后**静默拒排。生产实测
    2026-12-09/10 各有 **33 / 24** 次排期被拒，每一条都是一句已经发出去、
    并且不会兑现的话。收盘说明只是事后承认，用户当时已经被骗过一次。

    取的数来自 `agent.schedule.followup_room`：排期名额**和**通道 B 推送额度取小的
    那个——上午只花 8 条，额度花完时回访照样跑、便签却被丢掉，光报排期余量等于
    换一种方式放空承诺。

    名额读不到（返回 None）时**整行不写**：按「不注入任何阈值数值」的老规矩，
    宁可模型不知道，也不能给它一个编出来的数当事实引用。

    跨零点的排期（`schedule_next` 上千分钟）在闸门那边算的是明天的名额，这里报的是
    今天——盘后没有心跳（`next_heartbeat` 直接跳到次日 09:15），这条路走不到。
    """
    room = followup_room(conn, getattr(cfg, "agent", None), now)
    if room is None:
        return "", None
    detail = f"已排 {room['scheduled']}/{room['cap']}"
    if room["pushed"] is not None:
        detail += f"，推送已用 {room['pushed']}/{room['push_cap']}"
    if room["left"] <= 0:
        return (f"【回访容量】今天回访名额已用完（{detail}）—— "
                "不要承诺稍后回访，把结论现在说完"), room
    return (f"【回访容量】今天最多还能兑现 {room['left']} 次回访（{detail}）"
            f"—— 超过 {room['left']} 次不要承诺，引用出处写 ctx.review_room.left"), room


def _confirm_block(conn, now: datetime) -> tuple[str, list[dict]]:
    """我提过的写操作里，**已被用户确认执行**的那几条。

    原来确认之后就断了：`api/routes.py::hook_agent_confirm` 把 `pending_status`
    置 `confirmed`、写一条 `confirm_result` 审计行就结束，agent 侧没有任何读取方
    （`agent/loop.py`、`agent/journal.py`、`agent/context.py` 全都不看这个状态），
    也不再产生可唤醒的事件。

    后果是三件事：用户点了「确认执行」手机端只有一个 toast、模型下一轮仍以为
    "还没办"，很可能**再提一次同样的 `pending_action`**（又是一张新卡），
    而且无法在自己的叙述里收尾（"加进自选后我盯着它"）。

    这里补上"状态回流"这一半：把当日已确认的操作渲染进上下文，模型就能
    **不再重复提议、并能接着把话说完**。不新增 LLM 调用、不改回合模型。
    """
    day = now.date().isoformat()
    rows = conn.execute(
        "SELECT id, ts, pending_action FROM agent_turn"
        " WHERE pending_status = 'confirmed' AND ts >= ? ORDER BY id DESC LIMIT 5",
        (day,)).fetchall()
    if not rows:
        return "", []
    lines = ["【已确认执行】（用户已点过确认，不要重复提议）"]
    out = []
    for r in rows:
        tool, args = "?", {}
        try:
            action = json.loads(r[2] or "")
            tool = str(action.get("tool") or "?")
            args = action.get("args") or {}
        except (TypeError, ValueError):
            pass
        code = args.get("code") if isinstance(args, dict) else None
        lines.append(f"- {_rel(r[1], now)}：{tool}" + (f"（{code}）" if code else ""))
        out.append({"id": r[0], "ts": r[1], "tool": tool, "code": code})
    return "\n".join(lines), out


def render_event(group, conn, clock, cfg) -> Rendered:
    now = clock.now()
    anchor = clock.today()
    e_block, e_rows = _event_block(group)
    room_line, room = _review_room(conn, cfg, now)
    # 容量跟着**第一段**走：超预算裁剪时第一段不会被裁，模型也就永远看得见它。
    head = f"【事件】{group.market} {group.kind}（{len(group.events)} 条）"
    if room_line:
        head += "\n" + room_line
    bars_block, bars_ctx = _bars_block(conn, group, anchor)

    first_two = head + "\n" + e_block + "\n\n" + bars_block
    sec_block, sec_rows = _sector_block(conn, group, anchor, cfg)
    hist_block, hist_rows = _history_block(
        conn, now, _limit(cfg, "own_history", OWN_HISTORY))

    conf_block, conf_rows = _confirm_block(conn, now)
    rest = "\n\n".join(b for b in (conf_block, sec_block, hist_block) if b)
    text = first_two + ("\n\n" + rest if rest else "")
    truncated = False
    if len(text) > _budget(cfg):
        # 超预算：只留前两段（丢板块事件/历史），**绝不裁第一段**
        text = first_two
        truncated = True
        sec_rows, hist_rows, conf_rows = [], [], []
    ctx = {"event": e_rows, "stock": bars_ctx, "sector_events": sec_rows,
           "own_history": hist_rows, "confirmed": conf_rows}
    if room is not None:
        # 出处校验能按 `ctx.review_room.left` 引用它（`agent/loop.py` 把 ctx 当信封传入）
        ctx["review_room"] = room
    return Rendered(text=text, chars=len(text), truncated=truncated, ctx=ctx)


def render_heartbeat(window_start, conn, clock, cfg) -> Rendered:
    """自上次心跳以来的事件摘要 + 池内贴顶尖的票 + `pending_retry` + 自己说过什么。

    事件摘要与 `pending_retry` **一律加 `trade_date = today`**（D29）：跨日残留不能被
    当成「刚发生」——那正是半夜推送的来源。
    """
    now = clock.now()
    anchor = clock.today()
    since = window_start.isoformat() if hasattr(window_start, "isoformat") else str(window_start)
    rows = [{"id": r[0], "ts": r[1], "code": r[2], "kind": r[3], "salience": float(r[4])}
            for r in conn.execute(
                "SELECT id, ts, target, kind, salience FROM event_log WHERE trade_date = ?"
                " AND ts >= ? ORDER BY id", (anchor, since))]
    retry = [{"id": r[0], "code": r[1], "kind": r[2]}
             for r in conn.execute(
                 "SELECT id, target, kind FROM event_log WHERE trade_date = ?"
                 " AND agent_status = 'pending_retry' ORDER BY id", (anchor,))]
    near = [{"code": r[0], "pos_in_box": r[1]} for r in conn.execute(
        "SELECT code, pos_in_box FROM pool WHERE trade_date = (SELECT max(trade_date) FROM pool)"
        " AND pos_in_box >= 0.99 ORDER BY pos_in_box DESC LIMIT 10")]

    room_line, room = _review_room(conn, cfg, now)
    # 容量跟在**第一行**里：超预算时 `parts[:1]` 是唯一被保留的一段，
    # 单列一段会在裁剪后消失，而「排不下还承诺回访」恰恰多发于事件很多的那些回合。
    summary = f"【自上次心跳以来】{len(rows)} 条事件"
    if room_line:
        summary += "\n" + room_line
    parts = [summary]
    for r in rows[:20]:
        parts.append(f"- {r['code']} {r['kind']} 显著度{r['salience']:.2f}（{r['ts']}）")
    if near:
        parts.append("【贴顶尖】" + "、".join(f"{n['code']}({n['pos_in_box']:.2f})" for n in near))
    if retry:
        parts.append("【待重试】" + "、".join(f"{r['code']} {r['kind']}" for r in retry))
    conf_block, conf_rows = _confirm_block(conn, now)
    if conf_block:
        parts.append(conf_block)
    hist_block, hist_rows = _history_block(
        conn, now, _limit(cfg, "own_history", OWN_HISTORY))
    if hist_block:
        parts.append(hist_block)

    text = "\n".join(parts)
    truncated = False
    if len(text) > _budget(cfg):
        text = "\n".join(parts[:1])           # 只留摘要行
        truncated = True
        hist_rows, conf_rows = [], []
    ctx = {"events": rows, "near_breakout": near, "pending_retry": retry,
           "own_history": hist_rows, "confirmed": conf_rows}
    if room is not None:
        ctx["review_room"] = room
    return Rendered(text=text, chars=len(text), truncated=truncated, ctx=ctx)
