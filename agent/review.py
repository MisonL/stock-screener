"""盘后回访补答：**当天没跑成的闹钟，用真实收盘数据回答**。

2026-11-27 的情形：14:32 预算断粮后，19 个闹钟（14:32–15:17 到期）全部停在
`pending`。它们问的几乎是同一件事——

    "飞利信是否收在 3.9954 上方、量比是否破 1.5"
    "华鲁恒升 17.6128 下沿守没守住"
    "涨停家数是否守住 300"

而这些答案 **15:05 收盘数据一落地就全有了**。原机制是次日开盘按日期作废，
于是"当天没跑成的回访"永远没人回答，用户只看到 agent 下午莫名其妙地哑了。

本模块**不调模型**：直接从 `daily_bars` + `snapshot_cache` 读出收盘结果，
按闹钟里点名的股票组成一条事实清单。这样：

- 零成本、零延迟、可复核（每个数字都能一条 SQL 追回去）；
- 不会因为"再跑一次 LLM"又把刚恢复的预算烧掉；
- 盘后推一条，把当天的事收尾。

**只回答"收盘可验证"的部分**：价格站没站上、涨停数守没守住。闹钟里
"是否放量""板块梯队是否换序"这类需要人判断的，不在本模块范围——那本来
就该由 agent 自己说，只是它没机会说。
"""

from __future__ import annotations

import re
import sqlite3

#: 闹钟 note 里出现的 A 股代码（带市场前缀）。只认 6 位数字+前缀，
#: 避免把"3.9954"这种价位误当成代码。
# `[0-9]` + `re.ASCII`：`\d` 会匹配全角/阿拉伯-印度数字（与 api/routes.py 同口径）
_CODE_RE = re.compile(r"\b(?:sh|sz|bj)([0-9]{6})\b", re.ASCII)


def codes_in(notes) -> list[str]:
    """从一组闹钟 note 里提取去重后的代码（保持首次出现顺序）。"""
    seen: list[str] = []
    for note in notes:
        for m in _CODE_RE.finditer(str(note or "")):
            code = m.group(0)
            if code not in seen:
                seen.append(code)
    return seen


def named_codes(conn, notes, limit: int = 6) -> list[str]:
    """从 note 里点名的**股票名称**反查代码。

    note 里写的往往是名字（"飞利信""华鲁恒升""史丹利"），代码只在 `target`
    字段上。按 `stock_meta.name` 做精确/包含匹配，先长后短，避免"华鲁"匹配到
    别的票。名称短于 2 字的跳过（"中"这种会匹配一大片）。
    """
    text = "\n".join(str(n or "") for n in notes)
    hits: list[str] = []
    try:
        names = conn.execute("SELECT code, name FROM stock_meta WHERE name IS NOT NULL").fetchall()
    except sqlite3.Error:
        return hits
    # **按"被问了几次"排序**，不是按名字长短（v0.2.159，实测踩到）：
    # 11-27 的 19 条闹钟里「飞利信」出现在 12 条上，是绝对主角，但按长度排序时
    # 它和「史丹利」「中粮资本」一样长，被别的 3 字名挤出了 6 个名额。
    # 频次才是"agent 有多在意这只票"的真实信号。
    scored = []
    for code, name in names:
        name = str(name).strip()
        if len(name) < 2 or code in hits:
            continue
        n = text.count(name)
        if n == 0:
            continue
        scored.append((n, len(name), code))
    for _n, _len, code in sorted(scored, key=lambda t: (-t[0], -t[1])):
        if code in hits:
            continue
        hits.append(code)
        if len(hits) >= limit:
            break
    return hits


def breadth(conn, trade_date: int) -> dict:
    """从**当天**的全市场快照算收盘广度（涨停/跌停/上涨/下跌）。

    **必须校验快照日期**：`snapshot_cache` 只有一行"最后一个快照"，不带日期查询。
    不校验的话，收盘后再跑（或 EOD 抓取失败那天）会把**昨天的广度当成今天的**
    报出去——这比不报严重得多：用户会以为今天涨停 445，实际那是上一交易日的数。

    与 `notify/dispatcher.py::_close_breadth()` 同一口径：拿不到就返回空，
    **不凭空写 0**。
    """
    try:
        import json
        row = conn.execute(
            "SELECT as_of, payload FROM snapshot_cache WHERE scope = 'market'").fetchone()
        if not row or not row[1]:
            return {}
        # as_of 形如 `2026-11-27T15:05:15+08:00`；取前 10 位与交易日比对
        as_of_day = str(row[0] or "")[:10].replace("-", "")
        if as_of_day and as_of_day != str(trade_date):
            return {}
        rows = json.loads(str(row[1])).get("rows") or []
    except (TypeError, ValueError, sqlite3.Error):
        return {}
    if not rows:
        return {}
    up = down = lu = ld = 0
    for r in rows:
        price, prev = r.get("price"), r.get("prev_close")
        if not isinstance(price, (int, float)) or not isinstance(prev, (int, float)):
            continue
        if price > prev:
            up += 1
        elif price < prev:
            down += 1
        cap, floor = r.get("up"), r.get("down")
        if isinstance(cap, (int, float)) and price >= cap:
            lu += 1
        if isinstance(floor, (int, float)) and price <= floor:
            ld += 1
    return {"up": up, "down": down, "limit_up": lu, "limit_down": ld}


def _sector_moves(conn, trade_date: int) -> dict:
    """当天板块快照里的涨跌幅（板块代码 → 行）。日期不对就返回 `{}`。

    板块回访（`new_xxx`/`gn_xxx`）以前被当成股票去 `daily_bars` 里查——板块
    根本没有日线，于是永远不算「答到」，次日被 `sweep_stale_alarms` 静默作废。
    生产实测（2026-12-13）：周五 2 条板块回访就这么没的。
    """
    try:
        import json
        row = conn.execute(
            "SELECT as_of, payload FROM snapshot_cache WHERE scope = 'sector'").fetchone()
        if not row or not row[1]:
            return {}
        as_of_day = str(row[0] or "")[:10].replace("-", "")
        if as_of_day and as_of_day != str(trade_date):
            return {}
        rows = json.loads(str(row[1])).get("rows") or []
    except (TypeError, ValueError, sqlite3.Error):
        return {}
    return {r.get("code"): r for r in rows if r.get("code")}


def _named_sectors(notes, sectors: dict) -> list[str]:
    """note 正文里点名的板块（按快照里的全名匹配），按被问次数排序。

    生产实测（2026-12-14）：1501 号闹钟 `target` 挂的是农林牧渔，正文问的却是
    「电力 2.112%、医疗器械 1.971% 能否守住前 2」——只答 `target` 是答非所问。
    近 30 天 75 条闹钟里 26 条正文提到板块，其中 6 条的 `target` 与正文问的不是
    同一个板块。

    **只认全名、且长度 ≥3**：板块全名在快照里唯一（生产 209 个无重名），
    而「电力」「酿酒」这类简称会撞上股票名（皖能电力、中电环保），
    没有分隔符就分不清，宁可不答。
    """
    text = "\n".join(str(n or "") for n in notes)
    scored = []
    for code, row in sectors.items():
        name = str(row.get("name") or "").strip()
        if len(name) < 3:
            continue
        n = text.count(name)
        if n:
            scored.append((n, len(name), code))
    return [code for _n, _len, code in sorted(scored, key=lambda t: (-t[0], -t[1], t[2]))]


def display_name(conn, trade_date: int, code: str) -> str:
    """代码 → 用户看得懂的名字（v0.2.257）。

    摘要里点名"这次没能回答的回访"时用：个股取 `stock_meta.name`，板块取当天
    板块快照里的全名，都没有就**原样返回代码**——不编名字。
    """
    try:
        row = conn.execute(
            "SELECT name FROM stock_meta WHERE code = ? AND name IS NOT NULL"
            " AND name <> '' AND name <> code", (code,)).fetchone()
        if row and row[0]:
            return str(row[0])
    except sqlite3.Error:
        pass
    sec = _sector_moves(conn, trade_date).get(code)
    if sec and sec.get("name"):
        return str(sec["name"])
    return code


def build(conn, notes, trade_date: int, *, targets=()) -> tuple[str, list[str]]:
    """生成补答正文与点名的代码列表。

    返回 `(body, codes)`；没有可用数据时 `body` 为空——**不推空消息**。
    """
    notes = list(notes)
    # **个股优先于指数**（v0.2.158，今日实测踩到）：原来的顺序是
    # `targets + 代码 + 名字` 截前 6 个，结果 19 条闹钟里有 4 条挂在指数上
    # （sh000001 / sh000688 / sz399001 / sz399006），把名额占满——
    # 而真正被反复问的「飞利信」「史丹利」一个都没出现。
    #
    # 补答的价值在个股：指数涨多少用户自己看得见，个股守没守住某条线才是
    # agent 真正答应要回访的事。所以先排个股（6 个名额），指数另给 3 个名额。
    # 板块问的是涨跌幅，从板块收盘快照答（见 `_sector_moves`）。
    raw = list(dict.fromkeys(list(targets) + codes_in(notes) + named_codes(conn, notes)))
    raw = [c for c in raw if c and isinstance(c, str)]
    # **板块先摘出来**：板块代码不是股票，查 `daily_bars` 永远查不到。
    # 名额顺序见下方 `ordered_sectors`：正文点名的在前，`target` 剩余的在后。
    sectors = _sector_moves(conn, trade_date)
    raw_sector_targets = [c for c in raw if c in sectors]
    sector_targets = list(raw_sector_targets)
    for code in _named_sectors(notes, sectors):
        if code not in sector_targets:
            sector_targets.append(code)
    raw = [c for c in raw if c not in sectors]
    try:
        from core.market import INDEX, classify_market
        indexes = [c for c in raw if classify_market(c) == INDEX]
        stocks = [c for c in raw if classify_market(c) != INDEX]
    except Exception:                            # noqa: BLE001
        stocks, indexes = raw, []
    # **指数有自己的名额**（v0.2.235）：原来 `(stocks + indexes)[:6]` 把指数排在
    # 个股后面一起截断，个股一多指数就被整个丢掉——生产实测 2026-12-13 周五
    # 2 条指数回访因此一直 pending，周一被静默作废。
    codes = stocks[:6] + indexes[:3]
    got: dict = {}
    lines: list[str] = []

    if codes:
        marks = ",".join("?" for _ in codes)
        rows = conn.execute(
            f"SELECT code, close, high, low, volume, amount FROM daily_bars"
            f" WHERE date = ? AND code IN ({marks})", (trade_date, *codes)).fetchall()
        got = {r[0]: r for r in rows}
        if got:
            lines.append("【今日收盘复核】")
            meta = {}
            try:
                meta = {r[0]: r[1] for r in conn.execute(
                    f"SELECT code, name FROM stock_meta WHERE code IN ({marks})", tuple(codes))}
            except sqlite3.Error:
                pass
            for code in codes:
                r = got.get(code)
                if r is None:
                    continue
                name = meta.get(code, "")
                pct = ""
                try:
                    prev = conn.execute(
                        "SELECT close FROM daily_bars WHERE date = (SELECT max(date) FROM"
                        " daily_bars WHERE date < ? AND code = ?) AND code = ?",
                        (trade_date, code, code)).fetchone()
                    if prev and prev[0]:
                        pct = f" {(r[1] / prev[0] - 1) * 100:+.2f}%"
                except sqlite3.Error:
                    pass
                lines.append(f"- {name or code} 收 {r[1]}{pct}（高 {r[2]} / 低 {r[3]}）")

    # **板块名额优先给「正文点名的」**（v0.2.241）：
    # 2026-12-15 收盘补答按 `target` 优先，3 个名额给了 交通运输/上海本地/黄河三角，
    # 而当天未跑成闹钟的正文问的是 华为海思/电子器件/科创50/华为鸿蒙/信息安全——
    # 用户看到的是正文，点名的问题优先级高于 `target` 字段（建闹钟时挂的代码
    # 常常和正文问的不是同一个板块）。
    named = [c for c in sector_targets if c not in raw_sector_targets]
    ordered_sectors = named + raw_sector_targets
    answered_sectors: list[str] = []
    for code in ordered_sectors[:3]:
        r = sectors[code]
        chg = r.get("chg")
        if not isinstance(chg, (int, float)):
            continue
        name = r.get("name") or code
        members = r.get("members")
        suffix = f"（{members} 只成分）" if isinstance(members, int) and members else ""
        lines.append(f"- {name} 板块 {chg:+.2f}%{suffix}")
        answered_sectors.append(code)

    b = breadth(conn, trade_date)
    if b:
        lines.append(f"- 涨停 {b['limit_up']} ｜ 跌停 {b['limit_down']}"
                     f" ｜ 上涨 {b['up']} / 下跌 {b['down']}")

    if not lines:
        return "", []
    lines.append("（以上为收盘数据，替代今日未能发出的回访）")
    # **返回的是「真正答到了的代码」，不是「想答的代码」**（v0.2.163）：
    # 调用方据此决定关掉哪些闹钟。原来返回请求列表，于是「只要正文非空就把当天
    # 所有闹钟关掉」——一只票的收盘价都没有的闹钟也被记成"已补答"。
    return "\n".join(lines), [c for c in codes if c in got] + answered_sectors
