"""只读接口：行情、K 线、池子、板块、自选、信号与状态（§7.5）。

三条硬约束：

1. **`conn_factory()` 是唯一进库方式**，每个请求用完即关——不要在模块级持有连接，
   否则 `uvicorn --workers N` 下多个进程抢同一个 `sqlite3.Connection` 会崩。
2. **`/api/status` 只从库里推导**（`push_log` / `service_heartbeat` / `upstream_calls`）：
   jobs 与 api 是两个进程，内存里的标志永远对不上。
3. **`/api/watch` 的写操作要过同源校验**（`Origin` 必须等于 `notify.public_host`）：
   公网的 Cloudflare Access 兜住「谁能进来」，同源校验兜住「别的站点替用户发请求」，
   两层互不替代。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
import time
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from api import auth as _auth_mod
from core.clock import TradingCalendar
from core.market import classify_market
from core.snapcache import SnapshotCache
from core.version import VERSION
from jobs.snapshot import SCOPES
from notify.hmac_sign import ensure_secret, is_expired, verify


def _json_or_none(raw):
    """库里存的是 JSON 文本；坏数据返回 None 而不是抛给前端。"""
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def create_app(cfg, conn_factory, clock, dispatcher=None, mcp=None, chat_llm=None) -> FastAPI:
    """`dispatcher` 只给 watchdog 用（告警由 api 直接发，不经过 jobs/agent，§7.6.4）。

    `mcp` 是 `mcp.westock.WestockMcp`（确认卡回调执行写操作时用）；None 时按
    `/state/westock.env` 惰性建一个——api 进程不共享 agent 的 `Deps`（Task 14）。

    `chat_llm` 只给测试注入用：不传时 `ChatSession` 会自建 `LlmClient(cfg)`，
    测试里就是**真的发网络请求**（本机没有 key/网络时表现为超时或 DNS 失败，
    但仍是真实的出站尝试）。生产不传，走默认路径。
    """

    @asynccontextmanager
    async def lifespan(_app):
        import threading

        from agent.heartbeat import Heartbeat

        started: list = []
        # api 心跳：没有它，/api/status 的 services.api 永远是 null，前端状态栏一条红杠
        beat = Heartbeat(conn_factory, service="api", every_s=30, clock=clock)
        beat.beat()
        beat.start()
        started.append(beat)

        # watchdog：每 30 秒（不是 60：60+180 的最坏时延 239 秒会卡在 3 分钟验收线上）。
        # 只在**第一次** lifespan 起线程——重复进入（测试、reload）会叠出两条看门狗，
        # 每条各自读 push_log 去重，双发窗口就出来了。
        if dispatcher is not None and getattr(_app.state, "watchdog_started", False) is False:
            from api.watchdog import CHECK_EVERY_S, check

            _app.state.watchdog_started = True

            def loop():
                stop = threading.Event()
                # 异常必须**留下痕迹**（2026-11-28）：原先 `except: pass`，
                # 看门狗如果每轮都抛（数据库被锁、配置读坏、依赖缺失），
                # 进程照样活着、/healthz 照样 200，而告警规则**一条都没在跑**。
                # 这正是"失败被呈现成正常"最隐蔽的一种：不是界面说没事，
                # 是**根本没人说话**。
                # 限流打印：看门狗每轮失败会 30 秒一条，不做限流会把日志刷满、
                # 真正有用的信息被淹掉（与 webui 里只记状态变化同一考虑）。
                _wd_fails = 0
                while not stop.wait(CHECK_EVERY_S):
                    try:
                        check(conn_factory(), clock, dispatcher, cfg=cfg)
                        if _wd_fails:
                            logging.getLogger("api.watchdog").warning(
                                "看门狗恢复正常（此前连续失败 %d 次）", _wd_fails)
                            _wd_fails = 0
                    except Exception:          # noqa: BLE001 —— 看门狗自己不能死
                        # **但不能静默死法**：watchdog.py 自己的 docstring 就写着
                        # "心跳全停也不告警的永久静默"。check() 抛任何非预期异常
                        # （schema 漂移、写库锁、dispatcher 内部错误）时，原来只有
                        # `pass`——线程还活着、api 还心跳正常，规则 1~3 却全失效，
                        # 没有任何日志能发现。
                        logging.getLogger("api.watchdog").exception("watchdog check 失败")

            threading.Thread(target=loop, name="watchdog", daemon=True).start()
        try:
            yield
        finally:
            beat.stop()

    app = FastAPI(title="stock-screener", lifespan=lifespan)
    # **响应压缩**（v0.2.214）：2026-12-07 实测 `/api/signals` 返回 40 KB 且
    # 完全没有压缩，而 Signals 页是**每 10 秒轮询一次**——开着这个页面一小时
    # 就是 14.4 MB 流量，手机端几乎全是白跑。
    #
    # 用 Starlette 自带的 GZipMiddleware，不引第三方库（AGENTS.md §10：能不加
    # 依赖就不加）。`minimum_size=2048` 让健康检查、状态这类小响应原样返回，
    # 不值得为几百字节付压缩开销，也避免 Content-Length 语义变化。
    #
    # 本项目没有 SSE / 流式响应（全仓搜不到 `StreamingResponse`），所以不存在
    # 「压缩破坏实时推送」的问题——这一点是加之前专门确认的。
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=2048)
    # **访问口令**：`SS_WEB_PASS` 配了才生效；/healthz 与 /auth 免鉴权
    # （healthcheck 不带凭据；/auth 是登录入口本身）。
    from api.auth import make_middleware as _make_auth

    # 传 `conn_factory` 才能验签推送链接里的票据（免密进来）；不传则只认 Basic。
    app.middleware("http")(_make_auth(conn_factory))
    # 工作日志路由（Task 13）：不挂的话 `GET /api/agent-log` 永不注册
    from api.agent_log import register as register_agent_log
    from chat.session import ChatSession
    from api.chat import register as register_chat

    register_agent_log(app, conn_factory, clock, cfg)
    # **单例**：ChatSession 在 api 进程启动时构造一次，路由不每次新建（D18）
    chat_session = ChatSession(conn_factory(), cfg, clock, llm=chat_llm)
    # 传 public_host 才会启用同源校验（它花 LLM 预算，和 /api/watch 同级）
    register_chat(app, chat_session, str(cfg.notify.public_host).strip())
    snap = SnapshotCache(conn_factory)

    # ---- 依赖助手 --------------------------------------------------------

    def q(sql: str, args: tuple = ()) -> list:
        # 不 close：factory 可能返回进程级共享连接（测试与 api 心跳都用同一个）。
        # 生产侧由 `make_conn_factory(migrate_each=False)` 每次新建，句柄随请求作用域回收。
        return conn_factory().execute(sql, args).fetchall()

    def one(sql: str, args: tuple = ()):
        rows = q(sql, args)
        return rows[0] if rows else None

    # **一个请求只建一次连接**（v0.2.194）：`/api/status` 原来逐个 `one()` 调用，
    # 每次都走 `conn_factory()`——生产侧是"每次新建 SQLite 连接"，
    # 一个请求 16 次建连。SQLite 建连要重新打开文件、设 PRAGMA，比查询本身贵。
    def q_on(conn, sql: str, args: tuple = ()) -> list:
        return conn.execute(sql, args).fetchall()

    def one_on(conn, sql: str, args: tuple = ()):
        rows = q_on(conn, sql, args)
        return rows[0] if rows else None

    # **交易日历按进程缓存**：`TradingCalendar.__init__` 每次都要把 `sh000300`
    # 的全部日线（1700+ 行）读进一个 Python set。`/api/status` 每个请求重建一次，
    # 而交易日历一天最多变一行。缓存 180 秒，够用且不会让"今天开不开市"判断过期。
    _cal_cache: list = []                      # [built_at, TradingCalendar]

    def cached_calendar(conn=None, ttl_s: float = 180.0):
        now = clock.now()
        if _cal_cache and (now - _cal_cache[0]).total_seconds() < ttl_s:
            return _cal_cache[1]
        cal = TradingCalendar(conn if conn is not None else conn_factory())
        _cal_cache[:] = [now, cal]
        return cal

    def latest_pool_date(conn=None) -> int | None:
        """最新出池日。传 `conn` 时复用调用方的连接（省一次建连）。"""
        row = one_on(conn, "SELECT max(trade_date) FROM pool") if conn is not None \
            else one("SELECT max(trade_date) FROM pool")
        return row[0] if row else None

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):     # pragma: no cover - 兜底
        """兜底异常处理：**日志留全栈，响应只给一个可追溯的编号**（2026-11-28）。

        原实现 `{"detail": str(exc)}` 有两个问题：

        1. **信息泄漏**：`str(exc)` 常常带绝对路径、表名、SQL 片段
           （`sqlite3.OperationalError: no such column: pool.foo`）。面板是
           公网可达的，这些不该给到浏览器。
        2. **没有日志**：500 只在浏览器里出现过，服务端一个字都没留 ——
           运维只能听用户说"出错了"，无从检索。这与看门狗那个 `except: pass`
           是同一种病：**故障发生了，但没人能看见**。

        改法：生成一个短 id，把它和完整栈写进日志，响应里只回这个 id +
        一句通用说明。用户报 id，运维 grep 得到全栈。
        """
        rid = secrets.token_hex(4)
        # ⚠️ 必须**显式传 `exc_info=exc`**，不能用 `logging.exception()`：
        # 后者只在"当前线程有活动异常"时才取得到栈。FastAPI 的兜底 handler
        # 在异常已被捕获之后调用，那个上下文不一定还在 —— 实测日志里只有
        # `NoneType: None`，等于**没有堆栈**，比不记还误导（看起来记了）。
        logging.getLogger("api").error(
            "未处理异常 [req=%s] %s %s", rid, request.method, request.url.path,
            exc_info=exc)
        return JSONResponse(
            {"detail": f"服务内部错误（编号 {rid}）—— 请把编号告诉维护者，日志里有完整堆栈"},
            status_code=500,
        )

    # ---- 行情 ------------------------------------------------------------

    @app.get("/api/quotes")
    def quotes(market: str | None = None):
        data = snap.get("market")
        rows = data["rows"]
        if market:
            # 快照写入侧不保证带 `market`，按代码前缀推断（与 core.market 同一份口径，
            # 别在 api 里再写一套前缀表）。推断不出的行在筛选时直接排除。
            rows = [r for r in rows if _row_market(r) == market]
        # **自己序列化**（v0.2.177，审查发现）：全市场 5500+ 行 ≈ 1.26 MB，
        # 直接 return dict 时 FastAPI 在**事件循环**里做 jsonable_encoder + render，
        # 实测单请求把事件循环卡住 538ms。api 是单 worker + 0.8 核，
        # 这期间 /healthz（docker healthcheck）、/api/hook/*（ntfy 按钮）、
        # /api/chat 全部排队。
        # 这条路由是同步函数（跑在线程池），所以在这里 json.dumps 等于把
        # 序列化挪出事件循环——**不改任何契约**。
        return Response(
            content=json.dumps({"as_of": data["as_of"], "rows": rows}, ensure_ascii=False),
            media_type="application/json")

    @app.get("/api/quote/{code}")
    def quote(code: str):
        for scope in ("pool", "market"):
            row = snap.row_for(scope, code)
            if row is not None:
                return row
        raise HTTPException(status_code=404, detail=f"{code} 不在任何快照里")

    # ---- K 线 ------------------------------------------------------------

    @app.get("/api/kline/{code}")
    def kline(code: str, days: int = Query(120, ge=1, le=1700),
              adjust: str = Query("raw", pattern="^(raw|adj)$")):
        """默认 `raw`：图上要按用户买卖的真实价看，复权价只在算因子时用（§7.5.2）。"""
        if adjust == "adj":
            rows = q("SELECT date, open, high, low, close, volume FROM daily_bars_adj"
                     " WHERE code = ? ORDER BY date DESC LIMIT ?", (code, days))
        else:
            rows = q("SELECT date, open, high, low, close, volume FROM daily_bars"
                     " WHERE code = ? ORDER BY date DESC LIMIT ?", (code, days))
        rows = list(reversed(rows))
        return {"code": code, "adjust": adjust,
                "bars": [{"date": r[0], "open": r[1], "high": r[2], "low": r[3],
                          "close": r[4], "volume": r[5]} for r in rows]}

    # ---- 池子 ------------------------------------------------------------

    @app.get("/api/pool")
    def pool(market: str | None = None,
             date: int | None = Query(None, ge=19000101, le=29991231),
             limit: int = Query(500, ge=1, le=2000)):
        # `date or latest_pool_date()` 把 `date=0` 当成"没传"，
        # 于是返回的是**最新一天**的池子，而调用方以为在看 0 号 ——
        # 「你要的那天不存在」被呈现成「你要的就是这个」。
        # 改 `is None` 判"没传"，并加 `ge/le` 挡住超大整数
        # （绑进 SQLite 会 OverflowError -> 500）。
        day = latest_pool_date() if date is None else date
        if day is None:
            return {"trade_date": None, "rows": []}
        # **`*_adj` 也必须回**（v0.2.194）：详情页可以切到「前复权」，那时 K 线是
        # 复权价，而箱体一直是 raw 价——两者差着几倍因子，线会偏离 6%~19%。
        # 库里有这两列（`core/strategy/pool.py` 早就算好了），只是这个接口没回。
        sql = ("SELECT trade_date, market, code, rank, score, box_days, box_high_raw, box_low_raw,"
               " close_raw, box_vol_mean, pos_in_box, factors, box_high_adj, box_low_adj"
               " FROM pool WHERE trade_date = ?")
        # 前端 boxOverlay 读的是 *_raw 键：只回别名会让 K 线 Math.max(NaN) 整图消失
        args: list = [day]
        if market:
            sql += " AND market = ?"
            args.append(market)
        rows = q(sql + " ORDER BY rank LIMIT ?", tuple(args) + (limit,))
        snap_pool = snap.get("pool")
        prev_close_of = {r.get("code"): r.get("prev_close")
                         for r in snap_pool.get("rows", []) if r.get("code")}
        return {"trade_date": day, "rows": [
            {"trade_date": r[0], "market": r[1], "code": r[2], "rank": r[3], "score": r[4],
             "box_days": r[5], "box_high": r[6], "box_low": r[7], "close": r[8],
             "box_high_raw": r[6], "box_low_raw": r[7], "close_raw": r[8],
             "box_high_adj": r[12], "box_low_adj": r[13],
             "prev_close": prev_close_of.get(r[2]),
             "box_vol_mean": r[9], "pos_in_box": r[10],
             # factors 在库里是 JSON 文本；原样丢给前端会让 Pool.tsx 的 factorsOf 拿到字符串
             "factors": _json_or_none(r[11])} for r in rows]}

    # ---- 板块 ------------------------------------------------------------

    @app.get("/api/sector")
    def sector():
        data = snap.get("sector")
        # **告诉前端"这个板块有没有成分股名单"**（v0.2.194）：快照里 221 个板块
        # 都带 `members`（成员**数**），但只有 49 个行业板块抓过成员**名单**，
        # 172 个概念板块点进去是空白。前端据此把没有名单的行渲染成不可点，
        # 而不是让用户点开一个永远空的面板。
        # 复用请求内的一条连接（与 `/api/status` 同口径，别在这里又新建一条）
        _c = conn_factory()
        have_members = {r[0] for r in q_on(_c, "SELECT DISTINCT sector FROM sector_member")}
        rows = []
        for r in data["rows"]:
            code = r.get("code")
            rows.append({"code": code, "name": r.get("name"), "chg": r.get("chg"),
                         "price": r.get("price"), "prev_close": r.get("prev_close"),
                         "members": r.get("members"), "limit_up_count": r.get("limit_up_count"),
                         "leader": r.get("leader"),
                         "has_members": code in have_members})
        rows.sort(key=lambda x: (x["chg"] is None, -(x["chg"] or 0)))
        return {"as_of": data["as_of"], "rows": rows}

    @app.get("/api/sector/{code}/members")
    def sector_members(code: str):
        rows = q("SELECT s.code, m.name FROM sector_member s"
                 " LEFT JOIN stock_meta m ON m.code = s.code WHERE s.sector = ?"
                 " ORDER BY s.code", (code,))
        return {"sector_code": code, "rows": [{"code": r[0], "name": r[1]} for r in rows]}

    # ---- 设置（只读快照）--------------------------------------------------

    @app.get("/api/settings")
    def settings():
        return {"strategy": _yaml(Path("config/strategy.yaml")),
                "markets": _yaml(Path("config/markets.yaml"))}

    # ---- 自选 ------------------------------------------------------------

    @app.get("/api/watch")
    def watch_list():
        rows = q("SELECT code, added_at, note, pct_threshold FROM watch_stock ORDER BY added_at")
        return {"rows": [{"code": r[0], "added_at": r[1], "note": r[2],
                          "pct_threshold": r[3]} for r in rows]}

    #: 规范代码：`sh`/`sz`/`bj` + 6 位数字。**与 `agent/review.py::_CODE_RE` 同口径。**
    # **`fullmatch` + `[0-9]` + `re.ASCII`，三者缺一不可**（v0.2.177，审查发现）：
    #   · `$` 允许结尾前有一个 `\n`  → `"sh600519\n"` 能过；
    #   · `\d` 默认匹配 Unicode 数字 → `"sh６００５１９"`（全角）、
    #     `"sh١٢٣٤٥٦"`（阿拉伯-印度数字）也能过。
    # 这些正是这条校验声称要堵住的同一类脏数据——它会写进 `watch_stock`，
    # 之后每次心跳都拿它去拼上游查询串。
    _CODE_RE = re.compile(r"(?:sh|sz|bj)[0-9]{6}", re.ASCII)

    def _valid_code(code) -> bool:
        return isinstance(code, str) and _CODE_RE.fullmatch(code) is not None

    def _same_origin(request: Request) -> None:
        # 只认 https 精确 Origin：裸 host 与 http:// 都是「同源校验被绕过」，
        # 拿 http:// 或 host 放行等于把 CSRF 防护交给网络层。
        origin = request.headers.get("origin")
        host = str(cfg.notify.public_host).strip()
        want = f"https://{host}"
        if not origin or origin != want:
            # 错误信息要说清**收到的**和**期望的**（2026-11-29）：写操作被拒时
            # 用户看到的往往只是"点了没反应"。最常见的原因是部署时没改
            # `config/notify.yaml` 的 `public_host`（仍是占位域名），
            # 或者从 `http://` / IP 直连首页 —— 这两种都能从这条消息里看出来。
            # 不含任何凭据，`host` 本来就在地址栏里。
            raise HTTPException(
                status_code=400,
                detail=(f"跨源写操作被拒绝：Origin 必须是 {want}，"
                        f"实际收到 {origin or '（空）'}。"
                        "若这是你自己的部署，检查 config/notify.yaml 的 public_host。"),
            )

    @app.post("/api/watch")
    async def watch_add(request: Request):
        _same_origin(request)
        try:
            body = await request.json()
        except Exception:                       # noqa: BLE001
            # 畸形请求体是**调用方的错**，不该记成服务故障（2026-11-29）：
            # 原先直接 `await request.json()`，非法 JSON / 空 body / 数组
            # 都会抛到全局兜底 -> 500「服务内部错误」+ 一条未处理异常堆栈。
            # 输入错误被呈现成服务坏了，而且每次都能在日志里造一条 500。
            raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")

        code = body.get("code")
        # **只允许 ASCII 字母数字**（2026-11-29，P1）。
        #
        # 原判据是 `len(code) < 6`，于是 `"sh6005\n19"`、六个空格、
        # `"abcdefgh"` 都能入库。而 watch_stock 的 code 会被
        # `jobs/snapshot.py` **原样拼进上游请求 URL**（逗号分隔）。
        # 含换行的 code 让 httpx 构造 URL 时抛 `InvalidURL` —— 它不是
        # `httpx.HTTPError` 的子类，`core/http.py` 的 `except httpx.HTTPError`
        # 接不住，最终是每轮 pool 快照全部失败、60 秒后发 P0；而写这条
        # 数据的请求当时拿到的是 `{"ok": true}`。
        #
        # 一条脏数据换一个永久故障，且两边都看不出来 —— 这就是要在
        # 入口拦住它的理由。
        # 字符集只是第一层。**第二层必须问市场分类器**（2026-11-29，P1）：
        #
        # 只判 `[A-Za-z0-9]{4,20}` 时，`600519`（裸六位，用户最习惯的写法）、
        # `abcdefgh`（我在上一版注释里点名要拦的那个）、`sh6005`（截断）
        # 全都能入库并返回 `{"ok": true}`。
        #
        # 它们会被 `jobs/snapshot.py` 原样并进上游请求、上游永远不返回该
        # key 的报价，于是这只票的 pct/vol/near_extreme/ma20 四类告警
        # **全部静默**，而 /api/quotes 里也没有它，页面价格列显示「—」。
        # 用户看到的是"已加入"，然后什么都不会发生 —— 比报错难查得多。
        #
        # `classify_market` 的 docstring 明确写着「传六位裸代码（600519）
        # 返回 None——没有前缀就没有市场信息，不要猜」，正是这里该用的判据。
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9]{4,20}", code):
            raise HTTPException(
                status_code=422,
                detail="code 只能是 4-20 位字母或数字（例如 sh600519）")
        if classify_market(code) is None:
            raise HTTPException(
                status_code=422,
                detail=("code 无法识别市场：要带交易所前缀，"
                        "例如 sh600519 / sz000001 / bj430047，"
                        "不能只写 600519"))
        # 分类器只判**前缀**，不判长度：`sh6005`（4 位数字）会被
        # `rest.startswith("600")` 认成 cn_main。但 A 股代码是 6 位，
        # 截断的 `sh6005` 永远取不到报价 —— 与裸六位同一个下场。
        # 这里只对 A 股三个交易所（sh/sz/bj）要求 6 位数字；
        # 板块 `pt` 与港股 `hk` 的位数规则不同，交给分类器。
        if code[:2].lower() in ("sh", "sz", "bj") and not re.fullmatch(
                r"[a-z]{2}\d{6}", code):
            raise HTTPException(
                status_code=422,
                detail=f"code 格式不对：{code[:2]} 后面必须是 6 位数字（例如 sh600519）")

        note = body.get("note")
        pct = body.get("pct_threshold")
        if note is not None and not isinstance(note, str):
            raise HTTPException(status_code=422, detail="note 必须是字符串")
        # `True` 也是 int 的子类：不单独拒掉，bool 会被存成 1.0 当阈值用
        if pct is not None and (isinstance(pct, bool) or not isinstance(pct, (int, float))
                                or pct != pct or pct in (float("inf"), float("-inf"))):
            raise HTTPException(status_code=422, detail="pct_threshold 必须是有限数字")
        # **阈值的单位是比例，不是百分比**（2026-11-29 第二次修，P2）。
        #
        # `watch_rules` 里是 `chg = q.price / prev - 1; abs(chg) >= pct_threshold`
        # 而 config/strategy.yaml 的注释明写「百分比/幅度类参数一律以比值存
        # （0.5% → 0.005，12% → 0.12）」，默认值也是 `0.05`。
        #
        # 我第一版写成 `(0, 100]` 并注释"单位：百分比" —— 于是用户填 5
        # （想设 5%）会被存成 5.0，而判据拿它和 `chg`（如 0.05）比较，
        # 永远不成立：这条自选股的阈值告警**静默失效**，界面上还显示
        # 「阈值 5%」。单位写错不会报错，只会让功能不出声。
        #
        # 另外阈值必须为正：<= 0 时对任何有效行情都成立 —— 不是"更灵敏"，
        # 是每个 tick 都触发。
        if pct is not None and not (0 < pct <= 1):
            raise HTTPException(
                status_code=422,
                detail="pct_threshold 必须是 (0, 1] 之间的比例（10% 填 0.10，不是 10）")

        conn = conn_factory()
        with conn:
            # **不能整行 REPLACE**（2026-11-29）：`INSERT OR REPLACE` 会把
            # 请求体里没带的列写成 NULL。重复加入一只已有的票（本该幂等）
            # 会静默清掉既有的 note 与 pct_threshold —— 后者是这只票的
            # 告警阈值，清掉后回到按市场默认值，界面和接口都不提示。
            # 改成 upsert：只更新**本次给了**的字段。
            conn.execute(
                "INSERT INTO watch_stock(code, added_at, note, pct_threshold, source)"
                " VALUES (?, ?, ?, ?, 'manual')"
                " ON CONFLICT(code) DO UPDATE SET"
                "   note = COALESCE(excluded.note, watch_stock.note),"
                "   pct_threshold = COALESCE(excluded.pct_threshold, watch_stock.pct_threshold),"
                "   added_at = excluded.added_at",
                (code, clock.now().isoformat(), note, pct))
        return {"ok": True, "code": code}

    @app.delete("/api/watch/{code}")
    def watch_remove(code: str, request: Request):
        _same_origin(request)
        # 删除路径同样要校验：路径参数完全由调用方控制，虽然只用于 `WHERE code = ?`
        # （参数化，不会注入 SQL），但不校验就等于允许往库里塞任意字符串。
        if not _valid_code(code):
            raise HTTPException(status_code=422, detail="code 不合法")
        conn = conn_factory()
        with conn:
            n = conn.execute("DELETE FROM watch_stock WHERE code = ?", (code,)).rowcount
        # `removed == 0` 必须说出来（2026-11-28）：
        # 原先一律 `{"ok": True}`，前端据此显示「已删除」。可如果 code 拼错了
        # （多一位、少一位）或这只票早就被别的设备删掉，读者看到的是
        # 「已删除」而实际什么都没发生 —— 拼错的人会以为已经删干净了。
        # 404 是准确的：目标不存在。幂等性不影响这一点（重放同一个删除
        # 第二次会 404，而那条信息本身是对的）。
        if n == 0:
            raise HTTPException(status_code=404, detail="这只票不在自选里")
        return {"ok": True, "removed": n}

    # ---- 信号 ------------------------------------------------------------

    @app.get("/api/signals")
    def signals(market: str | None = None,
                date: int | None = Query(None, ge=19000101, le=29991231),
                kind: str | None = None,
                limit: int = Query(500, ge=1, le=5000)):
        sql = ("SELECT id, ts, trade_date, market, code, kind, level, seq, read_at FROM signals"
               " WHERE 1=1")
        args: list = []
        if market:
            sql += " AND market = ?"
            args.append(market)
        # `if date:` 有两个坑（2026-11-29）：
        # ① `date=0` 是 falsy -> 不追加条件 -> **返回全库历史**，
        #    而调用方以为在看"0 号那天"。正确语义是"那天没有"。
        # ② 不传 date 时也返回全量历史 —— 而 signals 表**没有任何清理规则**
        #    （见 jobs/cleanup.py），会一直累积；前端 Signals 页只显示
        #    `ts.slice(11,19)`，于是一条上个月的信号会显示成"09:31:00"，
        #    与今天的无法区分。这与首页「今日活动」是同一类日期作用域缺失。
        #
        # 现在：不传 date = 今天；传了就精确匹配。`ge/le` 让超大整数
        # 直接 422，而不是绑进 SQLite 时抛 OverflowError -> 500。
        if date is None:
            date = clock.today()
        sql += " AND trade_date = ?"
        args.append(date)
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        # **必须加 LIMIT**（2026-11-30）。signals 表**不在任何清理链里**
        # （见 jobs/cleanup.py 只清 event_log），会一直累积。第三轮审查实测
        # 长期运行后可到单次百 MB 级响应，而这个端点每 15 秒被 Signals 页拉一次。
        # 取最近 N 条：排障看的是"最后怎么了"。
        rows = q(sql + " ORDER BY ts DESC, id DESC LIMIT ?",
                 tuple(args) + (int(limit),))
        return {"rows": [{"id": r[0], "ts": r[1], "trade_date": r[2], "market": r[3], "code": r[4],
                          "kind": r[5], "level": r[6], "seq": r[7], "read_at": r[8]} for r in rows]}

    # ---- 回调 ------------------------------------------------------------

    @app.post("/api/hook/signals/{signal_id}/read")
    def hook_read(signal_id: int, t: str = Query("")):
        """验签失败一律 403 **且不改库**；成功只写 `read_at`。"""
        # **id 超范围也必须走 403**（2026-11-29）：这条路由在
        # `SELF_SIGNED_PREFIXES` 里对公网匿名放行。原先只处理了
        # `row is None -> 403`，而超出 int64 的 id 会让 sqlite3 抛
        # OverflowError -> 兜底 500 + 一条带完整堆栈的 error 日志。
        # 匿名者因此能：① 刷日志；② 从「500 vs 403」区分出"参数越界"
        # 这一档，而这条路由的设计前提是"统一 403，不给任何存在性探针"。
        if not (0 < signal_id < 2 ** 63):
            raise HTTPException(status_code=403, detail="签名或有效期不通过")
        # **不主动 `close()`，与全文件其它路由保持一致**：
        # `create_app(cfg, conn_factory, ...)` 的契约允许 factory 返回
        # **进程级共享连接**（`api/main.py` 的注释、以及测试夹具都这么用）。
        # 在这里关掉会直接毁掉共享连接（实测：后续所有 hook 用例报
        # `Cannot operate on a closed database`）。生产用的
        # `make_conn_factory(migrate_each=False)` 每次新建连接，靠局部变量
        # 出作用域 + CPython 引用计数关闭——这是全文件既有的统一做法，
        # 单点改成 `closing()` 反而制造不一致。
        conn = conn_factory()
        row = conn.execute("SELECT trade_date FROM signals WHERE id = ?",
                           (signal_id,)).fetchone()
        # **不区分 404/403**：404 是"这个 id 不存在"，403 是"存在但验签失败"，
        # 两者并存等于给匿名者一个**信号 id 存在性探针**。统一报 403。
        if row is None:
            raise HTTPException(status_code=403, detail="签名或有效期不通过")
        secret = ensure_secret(conn)
        from notify.hmac_sign import day_end_ts

        exp = day_end_ts(int(row[0]))
        # 过期判断必须用注入的 `clock`：`is_expired` 默认读系统时间，测试与回放都会判错
        if not verify(secret, "read", signal_id, exp, t) \
                or is_expired(exp, clock.now().timestamp()):
            raise HTTPException(status_code=403, detail="签名或有效期不通过")
        with conn:
            conn.execute("UPDATE signals SET read_at = COALESCE(read_at, ?) WHERE id = ?",
                         (clock.now().isoformat(), signal_id))
        return {"ok": True}

    # ---- 确认卡回调（D21 / 批2 Task 6）-----------------------------------
    #
    # 4 个 westock 写工具**只能**从这里落地：agent / chat 回合里模型调用它们只会拿到
    # `needs_confirm`，真正的执行发生在用户点「确认执行」之后。顺序是定死的：
    # ① 验签 + 过期（失败 403，**不改库**）② 条件更新 pending → confirmed
    # （rowcount==0 → 403，重复点击/已过期都不重复执行）③ 解析 pending_action
    # ④ 调 WestockMcp 的写方法 ⑤ 成功后才写审计行。
    # ④ 失败必须把 pending_status 回滚成 pending 并回 500 + 一条告警——否则用户点了
    # 一次失败之后再点永远是 403，这张卡彻底废掉。

    WRITE_TOOLS = ("mcp_add_watch", "mcp_remove_watch", "mcp_set_alert", "mcp_cancel_alert")

    def _westock():
        obj = getattr(app.state, "mcp", None)
        if obj is None:
            from mcp.westock import WestockMcp

            obj = WestockMcp()
            app.state.mcp = obj
        return obj

    app.state.mcp = mcp

    def _rollback_pending(conn, turn_id: int, tool: str, reason: str) -> None:
        with conn:
            conn.execute("UPDATE agent_turn SET pending_status='pending'"
                         " WHERE id=? AND pending_status='confirmed'", (turn_id,))
        if dispatcher is not None:
            dispatcher.alert("confirm", f"确认执行失败（{tool}）：{reason}", "P1")

    @app.post("/api/hook/agent/{turn_id}/confirm")
    def hook_agent_confirm(turn_id: int, t: str = Query(""), exp: int = Query(0)):
        conn = conn_factory()
        # ① 验签 + 过期。**先查确认卡是否真的发过**：没有 `confirm-{turn_id}` 的
        # push_log 行就说明这不是我们推出的卡，签名再对也不执行。
        #
        # **`404 卡不存在` 与 `403 验签失败` 不能并存**：那是给匿名者一个
        # turn_id 存在性探针。统一 403。
        card = conn.execute(
            "SELECT 1 FROM push_log WHERE seq_id = ? AND kind = 'confirm_card' LIMIT 1",
            (f"confirm-{turn_id}",)).fetchone()
        if card is None:
            raise HTTPException(status_code=403, detail="签名或有效期不通过")
        secret = ensure_secret(conn)
        if not verify(secret, "confirm", turn_id, exp, t) or is_expired(exp, clock.now().timestamp()):
            raise HTTPException(status_code=403, detail="签名或有效期不通过")
        # ② 条件更新：rowcount==0 → 已确认/已过期，直接 403
        with conn:
            changed = conn.execute(
                "UPDATE agent_turn SET pending_status='confirmed'"
                " WHERE id=? AND pending_status='pending'", (turn_id,)).rowcount
        if changed != 1:
            raise HTTPException(status_code=403, detail="该确认已处理或已过期")
        # ③ 解析 pending_action（唯一格式：{"tool": ..., "args": {...}}）
        row = conn.execute("SELECT pending_action FROM agent_turn WHERE id=?",
                           (turn_id,)).fetchone()
        tool = ""
        try:
            action = json.loads(row[0] or "")
            tool = str(action["tool"])
            args = action.get("args") or {}
            if tool not in WRITE_TOOLS or not isinstance(args, dict):
                raise ValueError("不是可执行的写操作")
        except (TypeError, ValueError, KeyError) as exc:
            _rollback_pending(conn, turn_id, tool or "?", f"pending_action 不可解析：{exc}")
            raise HTTPException(status_code=500, detail="pending_action 不可解析") from exc
        # ④ 执行
        try:
            env = getattr(_westock(), tool[len("mcp_"):])(**args)
        except Exception as exc:                                  # noqa: BLE001
            _rollback_pending(conn, turn_id, tool, type(exc).__name__)
            raise HTTPException(status_code=500, detail="写操作执行异常") from exc
        if not (isinstance(env, dict) and env.get("ok")):
            reason = (env or {}).get("reason") if isinstance(env, dict) else None
            _rollback_pending(conn, turn_id, tool, str(reason))
            raise HTTPException(status_code=500, detail="写操作失败")
        # ⑤ 审计行：**不是推送**（kind='confirm_result'，日熔断与 notify_ok 都排除它）
        with conn:
            conn.execute(
                "INSERT INTO push_log(ts, code, kind, level, seq_id, segment, body,"
                " event_id, signal_id, trade_date, status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (clock.now().isoformat(), args.get("code"), "confirm_result", "P2",
                 f"confirm-result-{turn_id}", 1, f"{tool} 已执行", None, None,
                 clock.today(), "accepted"))
        return {"ok": True, "tool": tool, "args": args}

    # ---- 认证页（D25）-----------------------------------------------------

    app.state.auth_tokens: dict[str, float] = {}
    app.state.auth_sessions: dict[str, float] = {}
    app.state.auth_pending: dict[str, dict] = {}
    # 一次性 token（经隧道的登录链接）消费后换成的短时 session：
    # 轮询接口只认它，TTL ≤ 5 分钟；一次性 token 本身在 /auth 时就被 pop 掉。
    _SESSION_TTL_S = 300

    def _issue_session() -> str:
        session = secrets.token_urlsafe(16)
        now = time.time()
        # 顺手清掉过期 session，避免进程常驻时无限增长
        for tok, exp in list(app.state.auth_sessions.items()):
            if exp <= now:
                app.state.auth_sessions.pop(tok, None)
        app.state.auth_sessions[session] = now + _SESSION_TTL_S
        return session

    def _valid_session(token: str | None) -> bool:
        if not token:
            return False
        exp = app.state.auth_sessions.get(token)
        return exp is not None and exp > time.time()

    def _login_response() -> HTMLResponse:
        """登录成功：**必须下发真正能用的会话 Cookie**。

        原来这里只把自己的 300 秒内存 session 塞进页面脚本，页面拿它轮询
        `/api/auth/status`；而业务接口只认 `ss_session` HMAC Cookie。于是
        "已登录"换不来任何访问权：手机端 `/api/status` 依旧 401。
        （v0.2.175 修的是"状态永远到不了 confirmed"，v0.2.177 补上真正的凭据。）
        """
        app.state.auth_pending = {"state": "confirmed"}
        page = HTMLResponse(_auth_html(_issue_session()))
        if conn_factory is not None:
            try:
                secret = _auth_mod._load_secret(conn_factory)
                if secret is not None:
                    exp = int(time.time()) + _auth_mod._session_days() * 86400
                    _auth_mod._set_session_cookie(
                        page, _auth_mod.issue_session(secret, exp), exp)
            except Exception:                      # noqa: BLE001 —— 发不出 Cookie 也要能看页面
                logging.getLogger("api").warning("登录成功但会话 Cookie 下发失败", exc_info=True)
        return page

    @app.get("/auth", response_class=HTMLResponse)
    def auth_page(request: Request, token: str | None = None):
        """`/auth` 要么来自 127.0.0.1（SSH 端口转发），要么带一次性 token（经隧道进来）。"""
        client_ip = request.client.host if request.client else ""
        # **loopback 免密必须显式开启**（v0.2.209，审查发现）：原来任何来源 IP 是
        # 127.0.0.1 的请求都直接拿到一个 30 天有效的会话 Cookie，等于"能从本机连上
        # 就等于登录了"。当前拓扑下公网请求经 cloudflared 转发，源 IP 是容器 IP，
        # 走不到这条分支；但只要引入任何一种 loopback 转发（`ports:` 发布、
        # `network_mode: host`、本地代理、SSRF、同机进程），它就是整站免密入口。
        # 现在默认**要求像别人一样带一次性 token**，需要 SSH 端口转发免密时
        # 显式设 `SS_TRUST_LOOPBACK=1`。
        if client_ip in ("127.0.0.1", "::1") and os.environ.get("SS_TRUST_LOOPBACK") == "1":
            return _login_response()
        # 用后即焚（pop）：一次性链接被截图/日志泄露后不能再用第二次
        if token:
            exp = app.state.auth_tokens.pop(token, 0)
            if exp > time.time():
                return _login_response()
        raise HTTPException(status_code=403, detail="需要本机访问或一次性的 /auth 链接")

    @app.post("/api/auth/start")
    def auth_start(request: Request):
        client_ip = request.client.host if request.client else ""
        if client_ip not in ("127.0.0.1", "::1"):
            raise HTTPException(status_code=403, detail="只允许本机发起登录")
        token = secrets.token_urlsafe(16)
        app.state.auth_tokens = {token: time.time() + 300}     # TTL 5 分钟，旧码立即作废
        app.state.auth_pending = {"token": token, "state": "waiting"}
        return {"token": token, "url": f"https://{cfg.notify.public_host}/auth?token={token}"}

    @app.get("/api/auth/status")
    def auth_status(token: str | None = None):
        # status 也属于 /api/auth/*：没有有效 session 一律 403，别再用 200+waiting 糊弄。
        if not _valid_session(token):
            raise HTTPException(status_code=403, detail="需要有效的登录 session")
        #
        # **走到了这里就是已登录**（2026-11-29）。
        #
        # 原先返回 `ok = (state == "confirmed")`，而 `auth_pending.state`
        # 全仓只有 `auth_start` 写 `"waiting"` 一处 —— **没有任何代码写
        # "confirmed"**。于是 `/auth` 页面的脚本每 1.2 秒轮询一次、`j.ok`
        # 恒为 false，永远显示「等待确认…」，而这个人其实早就登录成功了
        # （session 都发下去了）。
        #
        # 「一次性链接登录」本来就没有异步确认环节：`/auth?token=X` 校验
        # 通过后直接 `_issue_session()`，那一步就是确认。所以 status 的
        # 正确语义是"你的 session 还有效吗"，而不是"某个后台流程批不批"。
        #
        # 如果将来真的做扫码登录（发起 -> 手机上确认 -> 另一端批准），
        # 那时才需要 `auth_pending` 这一层；现在留着它只会让页面永远转圈。
        return {"state": "confirmed", "ok": True}

    # ---- 心跳 ------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        # 带出版本：排障第一个问题就是「线上跑的是哪一版」，不该只能翻镜像 tag。
        # `/healthz` 免鉴权（docker healthcheck 不带凭据），版本号本身不是秘密。
        #
        # **必须真的碰一下库**（v0.2.207，审查发现）：原来这里只返回常量，
        # market.db 缺失、权限错、schema 丢表时照样 200——而 compose 的
        # healthcheck 和 `deploy.py` 的验收**全都建立在这个端点上**，
        # 等于"库挂了但所有门禁都是绿的"。
        # 用 `job_state`（小表）而不是 `daily_bars`（825 万行）：
        # 只要连接能开、schema 在，就足以证明库可用；WAL 下读不会被写事务挡住。
        try:
            c = conn_factory()
            c.execute("SELECT 1 FROM job_state LIMIT 1").fetchone()
        except Exception as exc:                    # noqa: BLE001
            raise HTTPException(status_code=503,
                                detail=f"db unavailable: {type(exc).__name__}")
        return {"ok": True, "version": VERSION}

    @app.get("/api/status")
    def status():
        c = conn_factory()                     # 整个请求复用这一条
        services: dict[str, dict] = {}
        for name in ("api", "jobs", "agent"):
            row = one_on(c, "SELECT last_beat_at FROM service_heartbeat WHERE service = ?", (name,))
            if row is None:
                services[name] = {"last_beat_at": None, "stale_s": None}
            else:
                try:
                    delta = (clock.now() - datetime.fromisoformat(row[0])).total_seconds()
                except (TypeError, ValueError):
                    delta = None
                services[name] = {"last_beat_at": row[0],
                                  "stale_s": int(delta) if delta is not None else None}

        # **必须按今日过滤**（2026-11-29）。原先是无条件 `count(*)`：
        # event_log 由 cleanup 保留 30 天、signals 根本不清，
        # 于是首页「今日活动」下那三枚徽章实际是
        # 「30 天事件数」和「建库以来信号数」——
        # 而日志页的同一组数字是按 `trade_date` 过滤的。
        # 同一概念在两个页面给出不同口径，且首页那个每天都错
        # （首日之后必然远大于当日）。
        #
        # 这三张表都有 `trade_date`（INTEGER，YYYYMMDD），与 pool 同口径。
        _today = clock.today()
        counts = {t: one_on(c, f"SELECT count(*) FROM {t} WHERE trade_date = ?", (_today,))[0]
                  for t in ("event_log", "signals", "push_log")}

        day = latest_pool_date(c)
        pools: dict[str, int] = {}
        if day is not None:
            pools = {r[0]: r[1] for r in q_on(c, "SELECT market, count(*) FROM pool WHERE trade_date = ?"
                                           " GROUP BY market", (day,))}

        detail_row = one_on(c, "SELECT detail FROM service_heartbeat WHERE service = 'jobs'")
        upstream = {s: 0 for s in SCOPES}
        if detail_row is not None and detail_row[0]:
            try:
                import json

                # **非对象也要兜住**（2026-11-30）：`json.loads` 成功但结果
                # 是 `[]` / `"abc"` / `3` 时，`.get` 直接 AttributeError
                # -> 兜底 500。而这条 path 是给状态页用的高频端点。
                _raw = json.loads(detail_row[0])
                raw = (_raw.get("calls_by_scope") if isinstance(_raw, dict) else None) or {}
                # 只认七个已知 scope：库里的额外键不该通过接口透出（契约漂移）
                upstream.update({k: int(v) for k, v in raw.items() if k in upstream})
            except (TypeError, ValueError):
                # **不许静默**（2026-11-29）：`detail` 是 jobs 写进去的 JSON，
                # 坏掉时（手工改库、半截写、旧 schema）原先 `pass` 掉，
                # 于是 `calls_by_scope` 全 0 —— 界面上看是"今天没调用任何接口"，
                # 而那是一个具体结论。至少要在日志里留一条。
                # 契约不变（仍是全 0），改契约要动前端，不在这轮范围。
                logging.getLogger("api").warning(
                    "service_heartbeat(jobs).detail 解析失败，calls_by_scope 回退全 0",
                    exc_info=True)

        # **数据源降级统计**（v0.2.188）：接口一直 200、但源悄悄换成备源时，
        # 精度会下降而没有任何信号。这里把"主源/备源各命中多少次、最近一次为什么退"
        # 透出来，让 `/api/status` 一眼看出主源今天是否在反复掉线。
        sources = None
        if detail_row is not None and detail_row[0]:
            try:
                import json

                sources = (json.loads(detail_row[0]) or {}).get("sources")
            except ValueError:
                sources = None

        agent_row = one_on(c, "SELECT detail FROM service_heartbeat WHERE service = 'agent'")
        budget_exhausted = False
        if agent_row is not None and agent_row[0]:
            try:
                import json

                budget_exhausted = bool((json.loads(agent_row[0]) or {}).get("budget_exhausted"))
            except ValueError:
                budget_exhausted = False

        # 生产者（Dispatcher._channel_down）把原因写在 `error` 列，`body` 是 NULL：
        # 只取 body 会让 notify_last_error 永远是 null
        last_down = one_on(c, "SELECT ts, COALESCE(body, error) FROM push_log"
                        " WHERE kind = 'push_channel_down' AND status = 'failed'"
                        " ORDER BY ts DESC LIMIT 1")
        last_ok = one_on(c, "SELECT max(ts) FROM push_log WHERE kind NOT IN ('push_channel_down','confirm_result')"
                      " AND status = 'accepted'")
        notify_ok = True
        notify_last_error = None
        if last_down is not None:
            notify_last_error = last_down[1]
            notify_ok = not (last_ok is None or str(last_ok[0] or "") < str(last_down[0]))

        # 首页「agent 最后活动 N 分钟前」：**口径与 watchdog 规则 3 同一份**——
        # 都是 `agent_turn` 最后一行的时间，不要一处读心跳、一处读回合
        last_turn = one_on(c, "SELECT max(ts) FROM agent_turn")
        agent_last_turn_at = last_turn[0] if last_turn else None
        # 从没产生过回合时用启动宽限起点算龄，与 watchdog 规则 3 同一口径；
        # 直接给个 15.0 会让首页在「一次回合都没有」时假装正常
        agent_turn_stale_min = None
        try:
            ts = datetime.fromisoformat(agent_last_turn_at) if agent_last_turn_at else None
        except (TypeError, ValueError):
            ts = None
        if ts is not None:
            if ts.tzinfo is None:
                from core.clock import SH as _SH

                ts = ts.replace(tzinfo=_SH)
            # **基线要跟 watchdog 一样取 `max(最后一回合, 本时段起点)`**。
            # 只按最后一回合算，午休 11:30–13:00 正常休眠后，13:00 开盘
            # 第一条下午回合完成前会算出 100 分钟，首页把正常状态标红。
            from api.watchdog import _session_start as _sess

            agent_turn_stale_min = round(
                (clock.now() - max(ts.astimezone(clock.now().tzinfo), _sess(clock.now()))
                 ).total_seconds() / 60, 1)
        else:
            first = one_on(c, "SELECT value FROM job_state WHERE name = 'watchdog.first_check'")
            if first and first[0]:
                try:
                    started = datetime.fromisoformat(str(first[0]))
                    if started.tzinfo is None:
                        from core.clock import SH as _SH

                        started = started.replace(tzinfo=_SH)
                    agent_turn_stale_min = round(
                        (clock.now() - started.astimezone(clock.now().tzinfo))
                        .total_seconds() / 60, 1)
                except (TypeError, ValueError):
                    agent_turn_stale_min = None

        # **agent 是否该在活动**：agent 只在交易时段唤醒（09:15–15:05），
        # 收盘后没有新回合是预期行为。前端只按分钟数标红会让首页每天
        # 收盘后一路红到天亮（实机验证：152 分钟前标红）。
        # **必须与 agent 的时段规则一致**（`agent/main.py::_in_session`）：
        # 它排除 11:30–13:00 午休。接口不算午休的话，12:00 会返回 in_session=true，
        # 前端就按「交易时段内、超 15 分钟没回合」标红——正常午休被误报成停止。
        now = clock.now()
        hm = now.strftime("%H:%M")
        in_session = ("09:15" <= hm <= "15:05" and not ("11:30" <= hm < "13:00")
                      and cached_calendar(c).is_trading_day(
                          int(now.strftime("%Y%m%d"))))

        from core.maintenance import is_on as _maintenance_on, remaining_hours as _maint_left
        maint_on = _maintenance_on(c, clock)
        return {
            # 版本号：给排障脚本与人工核对用（前端目前不读它），
            # 与 `/healthz` 同一个来源 `core/version.py`
            "version": VERSION,
            "services": services,
            "in_session": in_session,
            "counts": counts,
            "pools": pools,
            "upstream_1h": upstream,
            # 主源/备源命中次数与最近一次降级原因（v0.2.188）。为空表示 jobs 心跳里还没带。
            "sources": sources,
            "notify_ok": notify_ok,
            "notify_last_error": notify_last_error,
            "disk_used_pct": _disk_used_pct(_data_dir()),
            "maintenance": maint_on,
            # 还有几小时恢复（None = 没开）：有 TTL 才有这个数，前端可据此提示
            "maintenance_left_h": _maint_left(c, clock),
            "budget_exhausted": budget_exhausted,
            # 前端首页状态栏：`agent_last_turn_at` 为 ISO 串，`agent_turn_stale_min`
            # 是「距今多少分钟」（与 watchdog 规则 3 的 15 分钟阈值同一口径）
            "agent_last_turn_at": agent_last_turn_at,
            "agent_turn_stale_min": agent_turn_stale_min,
        }

    # ---- 静态资源与 SPA 回落 ---------------------------------------------
    # 未知 GET 一律回落 index.html（前端自己路由），但**四类服务端路径不能回落**：
    # /api/*（前端会拿到 200 + HTML 而不是 404/JSON）、/healthz、/auth（二维码页会被覆盖成空白）、
    # /api/auth/*。少了这个排除，D25 的登录页与验收脚本都会拿到一堆 HTML。
    _dist = Path("web/dist")
    _server_prefixes = ("/api", "/healthz", "/auth")      # 前缀不带尾斜杠，统一按路径段比

    @app.get("/{full_path:path}")
    def spa(full_path: str, request: Request):
        if request.method != "GET":
            raise HTTPException(status_code=405)
        path = "/" + full_path
        # 按**路径段**匹配：`startswith("/auth")` 会把前端的 /auth-log、/authors/1 也吞掉
        if any(path == p or path.startswith(p + "/") for p in _server_prefixes):
            raise HTTPException(status_code=404, detail="不是前端路由")
        asset = (_dist / full_path).resolve()
        # **边界必须按路径分量判，不能用字符串前缀**（v0.2.208，审查发现）：
        # `str(asset).startswith(str(_dist.resolve()))` 会把 `web/dist2/x`、
        # `web/dist-backup/x` 这类**同级目录**也判成"在静态根内"——
        # 只要哪天有人在 `web/` 下留个 `dist-*` 备份目录，它就能被当静态资源读出去。
        # `is_relative_to` 比较的是路径分量，`..` 已被 resolve() 归一化，
        # 因此越界一律为 False。
        root = _dist.resolve()
        if (full_path and root.is_dir() and asset.is_file()
                and asset.is_relative_to(root)):
            # **缓存策略**（v0.2.216）：构建产物文件名带内容哈希（vite 的
            # `index-sRSvQdj1.js`），内容一变名字就变，所以可以永久缓存；
            # `web/dist/assets/` 之外的文件（favicon 之类）保持每次校验。
            #
            # SPA 壳必须 `no-cache`：原来完全不给 Cache-Control，浏览器会**启发式**
            # 缓存 index.html——发版后旧 HTML 指向已被删除的 JS，页面白屏直到用户
            # 手动硬刷新。这是 SPA 最经典的发版事故，靠"用户知道要刷新"兜不住。
            if asset.is_relative_to(root / "assets"):
                return FileResponse(asset, headers={
                    "Cache-Control": "public, max-age=31536000, immutable"})
            return FileResponse(asset, headers={"Cache-Control": "no-cache"})
        index = _dist / "index.html"
        if index.exists():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        raise HTTPException(status_code=404, detail="前端产物不存在")


    return app


def _row_market(row: dict) -> str | None:
    """快照行的市场：行里自带就用，否则按代码前缀推断（`/api/quotes?market=` 用）。"""
    market = row.get("market")
    if market:
        return market
    code = row.get("code")
    return classify_market(code) if isinstance(code, str) else None


def _data_dir() -> str:
    """`data/` 目录的绝对路径（拿不到就退回相对路径）。

    `statvfs` 对相对路径依赖进程 CWD：容器里 `WORKDIR /app` 所以碰巧对，
    但换启动方式（从 `/` 起 uvicorn、systemd）就会 ENOENT——而那会
    被 `_disk_used_pct` 变成 `None`，接口显示"读不到"而不是报 0%。
    这里显式优先 `/app/data`，让磁盘读写点与 CWD 解耦。
    """
    return "/app/data" if Path("/app/data").is_dir() else "data"


def _disk_used_pct(path: str) -> float | None:
    """`data/` 所在文件系统的占用百分比（`os.statvfs`；容器里也拿得到）。

    **读不到返回 `None`，不返回 `0.0`**：`0` 的含义是"磁盘很空"，
    而它在这里只会出现在「压根读不到」的时候（路径不存在、EIO）。
    把它当 0 上报，接口会显示"磁盘 0%"，让人以为一切正常。
    """
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    # **分子分母都要用对**，与 `df` 的 Use% 同口径：
    #   used = f_blocks - f_bfree  （真正被文件占用的；**不含**保留块）
    #   free = f_bavail            （非 root 能用的；**不含**保留块）
    # ext4 给 root 保留 5%（本机 5.01 GB/98 GB）。踩过两次：
    #   ① 分子写成 `f_blocks - f_bavail` —— 把保留块也算成"已用"，
    #      实测报 90.1%，而 df 是 84.6%；
    #   ② 分母写成 `f_blocks` —— 保留块进了分母，报 85.5%。
    # **这两个错在 macOS 上测不出来**：HFS/APFS 没有保留块，
    # `f_bfree == f_bavail`，三种写法结果相同。只有真实 ext4 才暴露。
    used = st.f_blocks - st.f_bfree
    usable = used + st.f_bavail
    if not usable:
        return None
    # 夹到 [0,100]：配额/网络文件系统的 `f_bavail` 可能是负的。
    return min(100.0, max(0.0, 100.0 * used / usable))


def _yaml(path: Path) -> dict:
    """读一个 YAML 配置。**"文件不存在"与"文件坏了"必须分开**（2026-11-28）。

    原先 `except (OSError, Exception): return {}` 把两者混成空字典，设置页
    于是显示两个空的 `{}` —— 读者会以为"这个系统没有配置"。而真相可能是
    `config/strategy.yaml` 被人改坏了（缩进错、编码乱），页面却安安静静。

    这与前端这一轮修的"取数失败被呈现成空"是同一件事，只是发生在服务端：
    **空字典有资格被当成结论（确实没配），读失败没有**。
    """
    if not path.exists():
        return {}                                   # 确实没有这个文件 = 确实没配
    try:
        import yaml

        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:                        # noqa: BLE001
        # 直接 500：前端会显示"设置取数失败" + 错误原文，
        # 比静默显示空对象诚实得多。配置文件坏了是**运维该知道的事**。
        raise HTTPException(
            status_code=500,
            detail=f"配置文件 {path} 解析失败：{exc}",
        ) from exc
    return parsed or {}


_AUTH_HTML = """<!doctype html><meta charset="utf-8"><title>登录</title>
<h1>扫码登录</h1><p id="s">等待确认…</p>
<script>
// 页面在 /auth 时消费一次性链接，轮询用服务端下发的短时 session token
const TOKEN = "%TOKEN%";
async function poll(){const r = await fetch('/api/auth/status?token=' + encodeURIComponent(TOKEN));
 const j = await r.json(); document.getElementById('s').textContent = j.ok ? '已登录' : '等待确认…';
 if(!j.ok) setTimeout(poll, 1200);} poll();
</script>"""


def _auth_html(token: str = "") -> str:
    return _AUTH_HTML.replace("%TOKEN%", token)
