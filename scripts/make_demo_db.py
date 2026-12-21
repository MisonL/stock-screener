"""合成演示库：README 截图、本地试用、验收演练用。

**为什么不用真数据**：

1. 腾讯行情是 IP 级 WAF，反复限量回填会踩线（见 `docs/datasource.md`）；
2. 截图里出现真实持仓/自选会泄露个人仓位；
3. 演示必须能被读者复现，所以生成过程必须是确定性的（同一个 `--seed` 出同一份库）。

产物是一份完整的 SQLite 库：指数与个股日线、`daily_bars_adj`（因子恒为 1.0，
没有除权事件）、`stock_meta`、自选、快照缓存，以及信号/事件/回合/推送样本。
最后调用 `jobs.build_pool` 真的出一遍池——**不是直接往 `pool` 表塞假行**，
所以观察池页上的排名、分数、箱体位置都来自真实因子链。

用法：

    python scripts/make_demo_db.py                 # data/demo.db，基准日=今天（周末回退到上一个工作日）
    python scripts/make_demo_db.py --stocks 40     # 更小的库，跑得更快
    python scripts/make_demo_db.py --out /tmp/demo.db --as-of 20261216 --seed 7

出池之后直接用这份库起服务：

    SS_DB_PATH=data/demo.db SS_ALLOW_OPEN_WEB=1 python -m uvicorn api.main:app --port 8088

**只写 `--out` 指定的文件**（默认 `data/demo.db`，已在 .gitignore 里）；不碰生产库、
不发任何网络请求、不写站点配置。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# `python scripts/x.py` 只把 scripts/ 放进 sys.path：仓库根要自己加，否则 import core 失败
sys.path.insert(0, str(ROOT))
DEFAULT_OUT = ROOT / "data" / "demo.db"

#: 交易日历的权威代码（`core.universe`/`TradingCalendar` 只认它）
CALENDAR_CODE = "sh000300"
#: 和回填一致：指数也要有 bar，否则 `TradingCalendar` 为空、池子一只都出不来
EXTRA_INDICES = ("sh000001", "sz399001", "sz399006", "sh000688")

#: 合成名字的行业词；名字一眼能看出不是真公司
NAME_STEMS = ("科技", "医药", "制造", "材料", "能源", "消费", "电子", "环保",
              "物流", "软件", "化工", "食品")
INDUSTRIES = ("半导体", "医药生物", "机械设备", "基础化工", "电力设备",
              "食品饮料", "消费电子", "环保", "交通运输", "计算机")


def _weekdays_rev(last: date, n: int) -> list[date]:
    """从 `last` 往前取 n 个工作日，升序。只按星期几算，不看节假日。"""
    out: list[date] = []
    d = last
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


def _default_as_of() -> date:
    d = date.today()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _ymd(d: date) -> int:
    return int(d.strftime("%Y%m%d"))


def _iso(d: date, hh: int, mm: int, ss: int = 0) -> str:
    return f"{d.strftime('%Y-%m-%d')}T{hh:02d}:{mm:02d}:{ss:02d}+08:00"


def _codes(n_main: int, n_gem: int, n_star: int) -> list[tuple[str, str]]:
    """(代码, 市场) 列表。号段都在 `core.market.classify_market` 认的合法前缀里。

    代码看起来像真代码（规则要求的），但配的名字一律是「样例XX」——截图里能一眼
    分辨合成数据，不会让人误以为是真实行情。
    """
    out: list[tuple[str, str]] = []
    for i in range(n_main):
        if i % 2 == 0:
            out.append((f"sh600{900 + i // 2:03d}", "cn_main"))
        else:
            out.append((f"sz000{900 + i // 2:03d}", "cn_main"))
    for i in range(n_gem):
        out.append((f"sz300{900 + i:03d}", "cn_gem"))
    for i in range(n_star):
        out.append((f"sh688{900 + i:03d}", "cn_star"))
    return out


def _bar_rows(code: str, days: list[date], closes: list[float],
              lows: list[float], highs: list[float],
              vols: list[float], opens: list[float]):
    """拼 `daily_bars`（raw）与 `daily_bars_adj`（因子 1.0）的 executemany 参数。

    两份都写：出池精算只读 `daily_bars_adj`（缺行会被整只淘汰），而网页 K 线
    默认读 raw——少写一份，截图上的票就全被 `no_adj` 剔光了。
    """
    raw, adj = [], []
    for i, d in enumerate(days):
        ymd = _ymd(d)
        o, h, lo, c, v = opens[i], highs[i], lows[i], closes[i], vols[i]
        amount = round(c * v, 2)
        raw.append((code, ymd, round(o, 4), round(h, 4), round(lo, 4), round(c, 4),
                    int(v), amount, "demo"))
        adj.append((code, ymd, round(o, 4), round(h, 4), round(lo, 4), round(c, 4),
                    int(v), 1.0, 1.0))
    return raw, adj


def _box_pattern(rng: random.Random, days: list[date], high: float, box_price: float,
                 box_n: int, decline_vol: float, box_vol: float):
    """「跌深 → 横盘」：生产里进池的票都是这个形态（见 `tests.helpers.seed_pool_stock`）。"""
    n = len(days)
    n_decl = n - box_n
    closes, opens, lows, highs, vols = [], [], [], [], []
    for i in range(n_decl):
        c = high + (box_price - high) * i / max(1, n_decl - 1)
        closes.append(c)
        opens.append(c * (1 + rng.uniform(-0.004, 0.004)))
        highs.append(c * (1 + rng.uniform(0.002, 0.006)))
        lows.append(c * (1 - rng.uniform(0.002, 0.006)))
        vols.append(decline_vol * rng.uniform(0.7, 1.3))
    for i in range(box_n):
        # 横盘段：缓慢正弦摆动 ±1%，日常振幅约 2%，箱体总高约 4%。
        # 全平的序列也能出池，但截图上的箱体只有 1% 高，图上两根线几乎重合，
        # 看不出「箱体」是什么。摆幅仍远低于 daily_amp（3%）与 slope（0.15%/日）。
        base = box_price * (1 + 0.010 * math.sin(i / 9.0))
        c = base * (1 + rng.uniform(-0.001, 0.001))
        closes.append(c)
        opens.append(c * (1 + rng.uniform(-0.002, 0.002)))
        half = box_price * rng.uniform(0.007, 0.011)
        highs.append(c + half)
        lows.append(c - half)
        vols.append(box_vol * rng.uniform(0.65, 1.35))
    return closes, opens, lows, highs, vols


def _trend_pattern(rng: random.Random, days: list[date], start: float):
    """缓慢上行：没有横盘箱体，出池时会被 box 阶段淘汰。"""
    closes, opens, lows, highs, vols = [], [], [], [], []
    c = start
    for _ in days:
        c *= 1 + rng.uniform(-0.012, 0.016)
        c = max(3.0, c)
        closes.append(c)
        opens.append(c * (1 + rng.uniform(-0.006, 0.006)))
        highs.append(c * (1 + rng.uniform(0.004, 0.012)))
        lows.append(c * (1 - rng.uniform(0.004, 0.012)))
        vols.append(2.0e6 * rng.uniform(0.8, 1.2))
    return closes, opens, lows, highs, vols


def _choppy_pattern(rng: random.Random, days: list[date], base: float):
    """宽幅震荡：箱体太高、回撤不够，进不了池——这是「大多数票」的样子。"""
    closes, opens, lows, highs, vols = [], [], [], [], []
    c = base
    for i, _ in enumerate(days):
        c *= 1 + 0.02 * math.sin(i / 9.0) + rng.uniform(-0.008, 0.008)
        c = max(3.0, c)
        closes.append(c)
        opens.append(c * (1 + rng.uniform(-0.008, 0.008)))
        highs.append(c * (1 + rng.uniform(0.006, 0.02)))
        lows.append(c * (1 - rng.uniform(0.006, 0.02)))
        vols.append(2.0e6 * rng.uniform(0.8, 1.4))
    return closes, opens, lows, highs, vols


def _seed_bars(conn, as_of: date, n_stocks: int, rng: random.Random) -> list[str]:
    """写全部日线，返回进池形态的代码列表（后面给它们配信号样本）。"""
    days = _weekdays_rev(as_of, 300)
    raw_all, adj_all = [], []

    # 指数：交易日历的唯一来源。走势平缓，D1/D3 相对强弱才有意义
    index_close = 3800.0
    idx_closes, idx_opens, idx_lows, idx_highs, idx_vols = [], [], [], [], []
    for i, _ in enumerate(days):
        index_close *= 1 + 0.0009 * math.sin(i / 17.0) + rng.uniform(-0.004, 0.004)
        idx_closes.append(index_close)
        idx_opens.append(index_close * (1 + rng.uniform(-0.002, 0.002)))
        idx_highs.append(index_close * (1 + rng.uniform(0.001, 0.005)))
        idx_lows.append(index_close * (1 - rng.uniform(0.001, 0.005)))
        idx_vols.append(1.5e9)
    for code in (CALENDAR_CODE,) + EXTRA_INDICES:
        r, a = _bar_rows(code, days, idx_closes, idx_lows, idx_highs, idx_vols, idx_opens)
        raw_all += r
        adj_all += a

    codes = _codes(max(1, n_stocks * 7 // 10), max(1, n_stocks // 5), max(1, n_stocks // 10))
    pool_like: list[str] = []
    # 形态按**市场内**序号分配：按全局序号分的话，小市场（star 只有十来只）会
    # 永远落在「震荡」那一档，出池恒为 0，截图里三个市场只有一个有票。
    seen: dict[str, int] = {}
    for i, (code, market) in enumerate(codes):
        k = seen.get(market, 0)
        seen[market] = k + 1
        if k % 3 == 0:
            # 每 3 只里第一只是进池形态；参数带抖动，分数才有区分度
            high = rng.uniform(80.0, 140.0)
            box_price = high * rng.uniform(0.55, 0.66)
            box_vol = rng.uniform(0.75e6, 1.35e6)
            decl_vol = box_vol / rng.uniform(0.22, 0.45)
            closes, opens, lows, highs, vols = _box_pattern(
                rng, days, high, box_price, 60, decl_vol, box_vol)
            pool_like.append(code)
        elif k % 3 == 1:
            closes, opens, lows, highs, vols = _trend_pattern(
                rng, days, rng.uniform(12.0, 40.0))
        else:
            closes, opens, lows, highs, vols = _choppy_pattern(
                rng, days, rng.uniform(8.0, 25.0))
        r, a = _bar_rows(code, days, closes, lows, highs, vols, opens)
        raw_all += r
        adj_all += a

    conn.executemany(
        "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source)"
        " VALUES (?,?,?,?,?,?,?,?,?)", raw_all)
    conn.executemany(
        "INSERT OR REPLACE INTO daily_bars_adj(code,date,open,high,low,close,volume,factor,vol_factor)"
        " VALUES (?,?,?,?,?,?,?,?,?)", adj_all)

    meta = []
    for i, (code, market) in enumerate(codes):
        name = f"样例{NAME_STEMS[i % len(NAME_STEMS)]}{i:02d}"
        meta.append((code, name, market, INDUSTRIES[i % len(INDUSTRIES)], 20100101,
                     _iso(as_of, 15, 5)))
    conn.executemany(
        "INSERT OR REPLACE INTO stock_meta(code,name,market,industry,list_date,updated_at)"
        " VALUES (?,?,?,?,?,?)", meta)
    return pool_like


def _seed_snapshots(conn, as_of: date, rng: random.Random) -> None:
    """首页/自选/板块页读的那三份快照缓存。

    池内快照的 `prev_close` 故意写前一交易日的收盘价，首页才能显示真实涨跌幅。
    """
    pool_rows = conn.execute(
        "SELECT p.code, m.name, p.close_raw FROM pool p LEFT JOIN stock_meta m ON m.code = p.code"
        " WHERE p.trade_date = ? ORDER BY p.market, p.rank", (_ymd(as_of),)).fetchall()
    rows = []
    for i, r in enumerate(pool_rows):
        # `prev_close` 要真和当日收盘有差：首页 Top10 的涨跌幅是 `close / prev_close - 1`，
        # 写成同一个数会让整列都是 +0.00%，截图上看不出「这是行情」。
        chg = rng.uniform(-0.045, 0.055)
        prev = r[2] / (1 + chg)
        price = r[2] * (1 + rng.uniform(-0.008, 0.008))
        rows.append({"code": r[0], "name": r[1], "price": round(price, 2),
                     "volume": int(rng.uniform(0.6e6, 1.6e6)),
                     "prev_close": round(prev, 2), "open": round(prev * (1 + rng.uniform(-0.01, 0.015)), 2),
                     "high": round(max(price, prev) * 1.004, 2),
                     "low": round(min(price, prev) * 0.995, 2),
                     "amount": round(price * 1.1e6, 2), "volume_ratio": round(rng.uniform(0.6, 2.4), 2),
                     "up": round(prev * 1.1, 2), "down": round(prev * 0.9, 2),
                     "ts": _iso(as_of, 14, 57)})
    conn.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES"
                 " ('pool', ?, ?)",
                 (_iso(as_of, 14, 57), json.dumps({"as_of": _iso(as_of, 14, 57),
                                                   "source": "demo", "rows": rows},
                                                  ensure_ascii=False)))

    market_rows = list(rows)
    for code, name in [("sh600999", "样例指数样本"), ("sz000999", "样例指数样本")]:
        if not any(r["code"] == code for r in market_rows):
            price = rng.uniform(8.0, 40.0)
            market_rows.append({"code": code, "name": name, "price": round(price, 2),
                                "volume": 1_200_000, "prev_close": round(price * 0.99, 2),
                                "open": round(price * 0.998, 2), "high": round(price * 1.01, 2),
                                "low": round(price * 0.985, 2), "amount": round(price * 1.2e6, 2),
                                "volume_ratio": 1.3, "up": round(price * 1.1, 2),
                                "down": round(price * 0.9, 2), "ts": _iso(as_of, 14, 57)})
    conn.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES"
                 " ('market', ?, ?)",
                 (_iso(as_of, 14, 57), json.dumps({"as_of": _iso(as_of, 14, 57),
                                                   "source": "demo", "rows": market_rows},
                                                  ensure_ascii=False)))

    sectors = [
        {"code": "pt0001", "name": "样例半导体", "price": 1234.5, "prev_close": 1210.0,
         "chg": 2.02, "volume": 8.1e8, "members": 42},
        {"code": "pt0002", "name": "样例医药", "price": 987.6, "prev_close": 995.0,
         "chg": -0.74, "volume": 6.4e8, "members": 38},
        {"code": "pt0003", "name": "样例电力设备", "price": 1502.3, "prev_close": 1478.0,
         "chg": 1.64, "volume": 9.3e8, "members": 51},
        {"code": "pt0004", "name": "样例食品饮料", "price": 845.2, "prev_close": 848.0,
         "chg": -0.33, "volume": 4.2e8, "members": 26},
    ]
    conn.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES"
                 " ('sector', ?, ?)",
                 (_iso(as_of, 15, 0), json.dumps({"as_of": _iso(as_of, 15, 0),
                                                  "source": "demo", "rows": sectors},
                                                 ensure_ascii=False)))
    members = conn.execute("SELECT code FROM stock_meta ORDER BY code LIMIT 12").fetchall()
    conn.executemany("INSERT OR REPLACE INTO sector_member(sector, code, updated_at)"
                     " VALUES ('pt0001', ?, ?)",
                     [(r[0], _iso(as_of, 15, 0)) for r in members])


def _seed_events(conn, as_of: date, pool_like: list[str], rng: random.Random,
                 now: datetime) -> None:
    """信号页/工作日志页的样本：事件、信号、回合、推送、心跳。

    时间一律取**生成这一刻往回推**，不是写死 09:36：`api/watchdog` 每 30 秒判一次
    「心跳过期 / 回合停滞」，写死的历史时间会让演示实例一启动就真的发告警
    （ntfy 又不通，于是工作日志页多出一串 failed），截图就不干净了。
    """
    day = _ymd(as_of)

    def ago(minutes: float) -> str:
        return (now - timedelta(minutes=minutes)).isoformat(timespec="seconds")

    # 信号页只分「突破 / 跌破」两栏，两种都要有
    picks = pool_like[:6] or ["sh600999"]
    events = []
    ev_minute = [305.0, 296.0, 287.0, 278.0, 269.0, 260.0]
    for i, code in enumerate(picks):
        kind = "breakout" if i % 3 != 2 else "breakdown"
        ts = ago(ev_minute[i % len(ev_minute)])
        events.append((ts, day, "cn_main", kind, "stock", code,
                       json.dumps({"price": 0.0, "pct": round(rng.uniform(-3.5, 4.2), 2)},
                                  ensure_ascii=False),
                       round(rng.uniform(0.55, 1.1), 2), 1 if i % 2 == 0 else 0,
                       f"demo:{code}:{kind}:{ts}"))
    sector_ts, index_ts = ago(186.0), ago(46.0)
    events.append((sector_ts, day, "cn_main", "sector_move", "sector", "pt0001",
                   json.dumps({"chg": 2.02, "window_s": 300}, ensure_ascii=False),
                   0.72, 0, f"demo:pt0001:sector:{sector_ts}"))
    events.append((index_ts, day, "cn_main", "index_move", "market", CALENDAR_CODE,
                   json.dumps({"chg": -1.36, "window_s": 300}, ensure_ascii=False),
                   1.05, 1, f"demo:{CALENDAR_CODE}:index:{index_ts}"))
    conn.executemany(
        "INSERT OR REPLACE INTO event_log(ts,trade_date,market,kind,scope,target,payload,"
        "salience,escalated,dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?)", events)

    sig = []
    for i, code in enumerate(picks[:6]):
        kind = "breakout" if i % 3 != 2 else "breakdown"
        level = "P1" if kind == "breakout" else "P0"
        row = conn.execute("SELECT id FROM event_log WHERE target = ? AND kind = ?",
                           (code, kind)).fetchone()
        sig.append((ago(ev_minute[i % len(ev_minute)]), day, "cn_main", code, kind, level,
                    row[0] if row else 0, 1, json.dumps({"price": 0.0}, ensure_ascii=False),
                    None if i < 3 else ago(20.0)))
    conn.executemany(
        "INSERT INTO signals(ts,trade_date,market,code,kind,level,event_id,seq,payload,read_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)", sig)

    turns = [
        (ago(366.0), "open", "silent", "开盘集合竞价无异常，池内无放量", 1, 412, 1180),
        (ago(330.0), "heartbeat", "silent", "指数小幅波动，未达唤醒阈值", 1, 388, 860),
        (ago(299.0), "event", "speak", "池内突破，量比 2.4", 2, 905, 1740),
        (ago(240.0), "heartbeat", "silent", "与上一回合相比无新增事件", 1, 371, 790),
        (ago(185.0), "event", "speak", "板块异动 2.0%，提示关注", 2, 933, 1620),
        (ago(150.0), "heartbeat", "silent", "午间收盘前无异常", 1, 402, 830),
        (ago(90.0), "event", "silent", "同一板块当日第二次异动，已说过，不重复", 1, 845, 1510),
        (ago(45.0), "event", "speak", "大盘急跌 1.3%，提醒仓位", 2, 1188, 2360),
        (ago(0.75), "heartbeat", "silent", "尾盘无新增信号，保持观察", 1, 366, 820),
    ]
    for ts, wake, decision, why, rounds, tokens_in, ctx_chars in turns:
        # 工作日志页直接显示 `context_digest` 原文（库里没有原始渲染文本），
        # 存 `{}` 会在页面上显示成「看了：{}」，像坏数据。
        digest = f"唤醒={wake} 事件={rounds} 池内=25 上下文={ctx_chars}字符"
        conn.execute(
            "INSERT INTO agent_turn(ts,wake_kind,context_digest,context_chars,"
            "context_truncated,tool_calls,rounds,decision,why,level,push_seq,"
            "schedule_next,latency_ms,tokens_in,tokens_out,fallback,market)"
            " VALUES (?,?,?,?,0,'[]',?,?,?,?,NULL,?,?,?,?,0,'cn_main')",
            (ts, wake, digest, ctx_chars, rounds, decision, why,
             "P1" if decision == "speak" else None,
             30 if decision == "silent" else None,
             800 + len(why) * 15, tokens_in, 60 + len(why) // 2))

    pushes = [
        (ago(298.0), picks[0], "agent_note", "P1", 1, "accepted",
         "[样例科技] 观察池内突破：现价 62.31，量比 2.4，箱体 60 日。", None),
        (ago(184.0), picks[0], "agent_note", "P1", 2, "accepted",
         "[样例板块] 半导体异动 2.0%，5 分钟内成交放大。", None),
        (ago(252.0), picks[1], "agent_note", "P2", 1, "failed",
         "[样例医药] 缩量回踩上沿。", "ntfy 502"),
        (ago(44.0), picks[0], "agent_note", "P0", 3, "accepted",
         "[样例指数] 沪深300 5 分钟跌 1.36%，注意仓位。", None),
        (ago(89.0), picks[2], "agent_note", "P2", 1, "suppressed",
         "（同板块重复，按去重规则抑制）", None),
    ]
    conn.executemany(
        "INSERT INTO push_log(ts,code,kind,level,seq_id,segment,body,trade_date,status,error)"
        " VALUES (?,?,?,?,?,1,?,?,?,?)",
        [(p[0], p[1], p[2], p[3], f"demo-{i}", p[4], day, p[5], p[6])
         for i, p in enumerate(pushes)])

    beats = [("api", ago(0.3)), ("jobs", ago(0.5)), ("agent", ago(0.7))]
    conn.executemany(
        "INSERT OR REPLACE INTO service_heartbeat(service,last_beat_at,detail) VALUES (?,?,?)",
        [(b[0], b[1],
          json.dumps({"calls_by_scope": {"pool": 312, "sector": 96, "market": 48},
                      "sources": {"tencent": 428, "sina": 28}},
                     ensure_ascii=False)) for b in beats])

    recent = [(f"{as_of.strftime('%Y-%m-%d')}T{14:02d}:{m:02d}:00+08:00", "market")
              for m in range(0, 55, 5)]
    conn.executemany("INSERT INTO upstream_calls(ts,scope) VALUES (?,?)", recent)

    conn.executemany(
        "INSERT OR REPLACE INTO watch_stock(code,note,pct_threshold,source,added_at)"
        " VALUES (?,?,?, 'demo', ?)",
        [(c, note, pct, _iso(as_of, 8, 30))
         for c, note, pct in [(picks[0], "样例：自选观察", 0.05),
                              (picks[1], None, None),
                              ("sh600999", "样例：只放在自选", 0.03)]])


def build_demo_db(out: Path, as_of: date, n_stocks: int, seed: int,
                  now: datetime | None = None) -> dict:
    """生成一份完整演示库并出池，返回摘要 dict（测试/日志用）。

    `now` 只影响样本时间戳（回合一小时分布、心跳），测试里传固定值才能断言。
    """
    from core.clock import SH
    from core.db import connect, migrate

    now = now or datetime.now(SH)

    if out.exists():
        # 生成物覆盖是预期行为；wAL 边角文件一起清，避免读到上一版的 -wal
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(out) + suffix)
            if p.exists():
                p.unlink()
    out.parent.mkdir(parents=True, exist_ok=True)

    conn = connect(out)
    migrate(conn)
    rng = random.Random(seed)
    pool_like = _seed_bars(conn, as_of, n_stocks, rng)
    _seed_events(conn, as_of, pool_like, rng, now)
    conn.commit()

    # 出池走真实入口：`jobs.build_pool` 会读配置、迁移、刷 stock_stats 再跑因子链
    old_cwd = os.getcwd()
    old_db = os.environ.get("SS_DB_PATH")
    os.chdir(ROOT)
    os.environ["SS_DB_PATH"] = str(out.resolve())
    try:
        from jobs.build_pool import main as build_pool_main

        build_pool_main(["--date", str(_ymd(as_of))])
    finally:
        if old_db is None:
            os.environ.pop("SS_DB_PATH", None)
        else:
            os.environ["SS_DB_PATH"] = old_db
        os.chdir(old_cwd)

    conn = connect(out)
    _seed_snapshots(conn, as_of, random.Random(seed + 1))
    conn.commit()
    sizes = {r[0]: r[1] for r in conn.execute(
        "SELECT market, count(*) FROM pool WHERE trade_date = ? GROUP BY market",
        (_ymd(as_of),))}
    total = conn.execute("SELECT count(*) FROM pool WHERE trade_date = ?",
                         (_ymd(as_of),)).fetchone()[0]
    conn.close()
    return {"out": str(out), "as_of": _ymd(as_of), "pool": sizes, "pool_total": total}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python scripts/make_demo_db.py",
                                 description="生成确定性的合成演示库（日线 + 信号样本 + 观察池）")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT,
                    help=f"输出库路径（默认 {DEFAULT_OUT.relative_to(ROOT)}）")
    ap.add_argument("--as-of", type=int, default=None,
                    help="基准交易日 YYYYMMDD；默认今天（周末回退到上一个工作日）")
    ap.add_argument("--stocks", type=int, default=130, help="个股数量（默认 130）")
    ap.add_argument("--seed", type=int, default=20261216, help="随机种子（默认 20261216）")
    args = ap.parse_args(argv)

    if args.stocks < 5:
        ap.error("--stocks 至少 5（指数另算，太少出不了池）")
    if args.as_of is not None:
        try:
            as_of = datetime.strptime(str(args.as_of), "%Y%m%d").date()
        except ValueError:
            ap.error("--as-of 需要 YYYYMMDD")
        if as_of.weekday() >= 5:
            ap.error("--as-of 是周末：交易日历里没有这一天")
    else:
        as_of = _default_as_of()

    info = build_demo_db(args.out, as_of, args.stocks, args.seed)
    print(f"演示库: {info['out']}")
    print(f"基准日: {info['as_of']}  出池: {info['pool'] or '-'} 合计 {info['pool_total']}")
    if info["pool_total"] == 0:
        print("WARN 池子为空：--stocks 太小或种子恰好没有进池形态的票", file=sys.stderr)
        return 1
    shown = Path(info["out"])
    try:
        shown = shown.relative_to(ROOT)
    except ValueError:
        pass
    print(f"起服务：SS_DB_PATH={shown} SS_ALLOW_OPEN_WEB=1 "
          "python -m uvicorn api.main:app --port 8088")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())