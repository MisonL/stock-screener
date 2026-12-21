"""只读接口、签名回调与状态（§7.5、D19/D20/D23/D25）。"""
import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from api.routes import create_app
from core.clock import FixedClock
from notify.hmac_sign import day_end_ts, ensure_secret, sign
from tests.helpers import SH, seed_sig_context

T0 = datetime(2026, 10, 30, 10, 0, tzinfo=SH)


@pytest.fixture
def read_at(tmp_db):
    return lambda sid: (tmp_db.execute("SELECT read_at FROM signals WHERE id=?", (sid,)).fetchone() or [None])[0]


def test_snapshot_parsed_once_per_as_of(api, tmp_db, CFG):
    import asyncio

    from core.snapcache import SnapshotCache

    calls = []
    orig = SnapshotCache.get

    def spy(self, scope):
        calls.append(scope)
        return orig(self, scope)

    SnapshotCache.get = spy
    try:
        tmp_db.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES"
                       " ('market', 'a1', ?)", (json.dumps({"as_of": "a1", "rows": [{"code": "sh600519"}]}),))
        tmp_db.commit()

        async def run():
            async with api() as client:
                r1 = await client.get("/api/quotes")
                r2 = await client.get("/api/quotes")
                return r1, r2

        r1, r2 = asyncio.run(run())
        assert r1.status_code == 200 and r2.status_code == 200
        assert len(calls) == 2                      # 两次请求各查一次 as_of
        # 但解析只做一次：as_of 没变就不重复 json.loads
        from core.snapcache import SnapshotCache as SC

        cache = SC(lambda: tmp_db)
        cache.get("market")
        before = cache._cache["market"][1]
        assert cache.get("market") is before
    finally:
        SnapshotCache.get = orig


def test_snapshot_cache_new_as_of_refreshes_and_parses_once(tmp_db, monkeypatch):
    """as_of 变了必须重新解析；同一个 as_of 只解析一次（`_loads` 计数可证伪）。"""
    import core.snapcache as sc

    parsed: list[str] = []
    orig = sc._loads

    def spy(payload):
        parsed.append(payload)
        return orig(payload)

    monkeypatch.setattr(sc, "_loads", spy)
    tmp_db.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES"
                   " ('market', 'a1', ?)",
                   (json.dumps({"as_of": "a1", "rows": [{"code": "sh600519", "price": 10.0}]}),))
    tmp_db.commit()

    cache = sc.SnapshotCache(lambda: tmp_db)
    first = cache.get("market")
    assert first["rows"][0]["price"] == 10.0
    assert cache.get("market") is first
    assert len(parsed) == 1                    # 同一 as_of：只解析一次

    tmp_db.execute("UPDATE snapshot_cache SET as_of = 'a2', payload = ? WHERE scope = 'market'",
                   (json.dumps({"as_of": "a2", "rows": [{"code": "sh600519", "price": 20.0}]}),))
    tmp_db.commit()

    second = cache.get("market")
    assert second["rows"][0]["price"] == 20.0  # 新 as_of：返回新 payload
    assert second is not first
    assert len(parsed) == 2                    # 新 as_of 只再解析一次
    cache.get("market")
    assert len(parsed) == 2


def test_quotes_market_filter_infers_market_from_code(api, tmp_db):
    """快照行没有 market 字段时按代码前缀推断，`?market=` 不能把全部行放过去。"""
    import asyncio

    rows = [
        {"code": "sz300750", "price": 1.0},
        {"code": "sh600519", "price": 2.0},
        {"code": "sh688981", "price": 3.0},
        {"code": "bj430047", "price": 4.0},
        {"code": "hk00700", "price": 5.0},
    ]
    tmp_db.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES ('market', 'a1', ?)",
                   (json.dumps({"as_of": "a1", "rows": rows}),))
    tmp_db.commit()

    async def run():
        async with api() as client:
            return {m: (await client.get(f"/api/quotes?market={m}")).json()["rows"]
                    for m in ("cn_gem", "cn_star", "cn_bse", "hk", "cn_main")}

    got = asyncio.run(run())
    assert [r["code"] for r in got["cn_gem"]] == ["sz300750"]
    assert [r["code"] for r in got["cn_star"]] == ["sh688981"]
    assert [r["code"] for r in got["cn_bse"]] == ["bj430047"]
    assert [r["code"] for r in got["hk"]] == ["hk00700"]
    assert [r["code"] for r in got["cn_main"]] == ["sh600519"]


def test_quote_falls_back_to_market_scope(api, tmp_db):
    import asyncio

    tmp_db.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES"
                   " ('market','a1',?), ('pool','a1',?)",
                   (json.dumps({"rows": [{"code": "sh600519", "price": 10.0}]}),
                    json.dumps({"rows": []})))
    tmp_db.commit()

    async def run():
        async with api() as client:
            return await client.get("/api/quote/sh600519"), await client.get("/api/quote/sh600000")

    ok, missing = asyncio.run(run())
    assert ok.json()["price"] == 10.0 and missing.status_code == 404


def test_kline_default_raw_and_adj_switch(api, tmp_db):
    import asyncio

    tmp_db.executemany(
        "INSERT OR REPLACE INTO daily_bars(code,date,open,high,low,close,volume,amount,source)"
        " VALUES ('sh600519',?,10,11,9,10.5,1e6,1e7,'x')", [(20261028,), (20261029,)])
    tmp_db.executemany(
        "INSERT OR REPLACE INTO daily_bars_adj(code,date,open,high,low,close,volume,factor,vol_factor)"
        " VALUES ('sh600519',?,30,33,27,31.5,1e6,3.0,1.0)", [(20261028,), (20261029,)])
    tmp_db.commit()

    async def run():
        async with api() as client:
            a = await client.get("/api/kline/sh600519?days=5")
            b = await client.get("/api/kline/sh600519?days=5&adjust=adj")
            return a, b

    raw, adj = asyncio.run(run())
    assert raw.json()["adjust"] == "raw" and raw.json()["bars"][-1]["close"] == 10.5
    assert adj.json()["adjust"] == "adj" and adj.json()["bars"][-1]["close"] == 31.5


def test_pool_defaults_to_latest_date_and_sorts(api, tmp_db):
    import asyncio

    for day, rank, code in ((20261029, 2, "sh600000"), (20261029, 1, "sh600519"), (20261028, 1, "sz000001")):
        tmp_db.execute(
            "INSERT OR REPLACE INTO pool(trade_date, market, code, rank, score, factors, box_days,"
            " box_high_adj, box_low_adj, box_high_raw, box_low_raw, close_raw, box_vol_mean, pos_in_box)"
            " VALUES (?,?,?,?,80,'{}',40,10,9,10,9,9.5,1e6,0.5)", (day, "cn_main", code, rank))
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/pool"), await client.get("/api/pool?market=cn_gem"),
                    await client.get("/authors/1"), await client.get("/auth-log"))

    res, empty, authors, auth_log = asyncio.run(run())
    # 前端自己的路由不能被服务端前缀吞掉：/authors/1 与 /auth-log 都不是 /auth
    assert authors.status_code in (200, 404) and auth_log.status_code in (200, 404)
    assert "application/json" not in (authors.headers.get("content-type") or "") or authors.status_code == 404
    body = res.json()
    assert body["trade_date"] == 20261029
    assert [r["code"] for r in body["rows"]] == ["sh600519", "sh600000"]   # 按 rank
    assert empty.json()["rows"] == []


def test_signals_filters(api, tmp_db):
    import asyncio

    seed_sig_context(tmp_db, code="sh600519")           # breakout P0
    seed_sig_context(tmp_db, code="sh600000", kind="breakdown")

    async def run():
        async with api() as client:
            return (await client.get("/api/signals")).json(), \
                   (await client.get("/api/signals?kind=breakdown")).json()

    all_rows, breakdown = asyncio.run(run())
    assert len(all_rows["rows"]) == 2 and len(breakdown["rows"]) == 1
    assert breakdown["rows"][0]["kind"] == "breakdown"


def test_sector_and_settings_endpoints(api, tmp_db):
    import asyncio

    tmp_db.execute("INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload) VALUES ('sector','a1',?)",
                   (json.dumps({"as_of": "a1", "rows": [
                       {"code": "new_001", "name": "银行", "chg": 1.2, "members": 12},
                       {"code": "new_002", "name": "白酒", "chg": 3.4, "members": 8}]}),))
    tmp_db.execute("INSERT OR REPLACE INTO sector_member(sector, code, updated_at)"
                   " VALUES ('new_001','sh600519','x')")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/sector")).json(), \
                   (await client.get("/api/sector/new_001/members")).json(), \
                   (await client.get("/api/settings")).json()

    sector, members, settings = asyncio.run(run())
    assert sector["rows"][0]["chg"] == 3.4                  # 按涨幅倒序
    assert members["rows"][0]["code"] == "sh600519"
    assert isinstance(settings["strategy"], dict) and settings["strategy"]
    assert isinstance(settings["markets"], dict) and settings["markets"]


def test_hook_bad_token_403_no_change(api, tmp_db, read_at):
    import asyncio

    seed_sig_context(tmp_db)
    sid = tmp_db.execute("SELECT id FROM signals").fetchone()[0]

    async def run():
        async with api() as client:
            return await client.post(f"/api/hook/signals/{sid}/read?t=bad")

    res = asyncio.run(run())
    assert res.status_code == 403 and read_at(sid) is None


def test_hook_ok_sets_read_at(api, tmp_db, read_at):
    import asyncio

    seed_sig_context(tmp_db)
    sid, day = tmp_db.execute("SELECT id, trade_date FROM signals").fetchone()
    secret = ensure_secret(tmp_db)
    token = sign(secret, "read", sid, day_end_ts(day))

    async def run():
        async with api() as client:
            return await client.post(f"/api/hook/signals/{sid}/read?t={token}")

    assert asyncio.run(run()).status_code == 200
    assert read_at(sid) is not None


def test_hook_token_bound_to_signal_id(api, tmp_db, read_at):
    import asyncio

    seed_sig_context(tmp_db, code="sh600519")
    seed_sig_context(tmp_db, code="sh600000")
    a, b = [r[0] for r in tmp_db.execute("SELECT id FROM signals ORDER BY id")]
    secret = ensure_secret(tmp_db)
    token = sign(secret, "read", b, day_end_ts(20261030))

    async def run():
        async with api() as client:
            return await client.post(f"/api/hook/signals/{a}/read?t={token}")

    assert asyncio.run(run()).status_code == 403 and read_at(a) is None


def test_hook_yesterday_token_403(api, tmp_db, read_at):
    import asyncio

    seed_sig_context(tmp_db, trade_date=20261029)
    sid, day = tmp_db.execute("SELECT id, trade_date FROM signals").fetchone()
    secret = ensure_secret(tmp_db)
    token = sign(secret, "read", sid, day_end_ts(day))          # 昨日 23:59:59 已过期

    async def run():
        async with api() as client:
            return await client.post(f"/api/hook/signals/{sid}/read?t={token}")

    assert asyncio.run(run()).status_code == 403 and read_at(sid) is None


def test_watch_write_rejects_foreign_origin(api, CFG):
    import asyncio

    async def run():
        async with api() as client:
            bad = await client.post("/api/watch", json={"code": "sh600519"},
                                    headers={"Origin": "https://evil.example"})
            good = await client.post("/api/watch", json={"code": "sh600519"},
                                     headers={"Origin": f"https://{CFG.notify.public_host}"})
            listed = await client.get("/api/watch")
            deleted = await client.delete("/api/watch/sh600519",
                                          headers={"Origin": f"https://{CFG.notify.public_host}"})
            return bad, good, listed, deleted

    bad, good, listed, deleted = asyncio.run(run())
    assert bad.status_code == 400
    assert good.status_code == 200 and listed.json()["rows"][0]["code"] == "sh600519"
    assert deleted.json()["removed"] == 1


def test_same_origin_requires_exact_https_origin(api, CFG):
    """只认 `https://{public_host}` 精确 Origin：裸 host、http、带尾斜杠一律 400。"""
    import asyncio

    host = CFG.notify.public_host

    async def run():
        async with api() as client:
            return [await client.post("/api/watch", json={"code": "sh600519"},
                                      headers={"Origin": origin})
                    for origin in (f"http://{host}", host, f"https://{host}/", f"https://{host}")]

    statuses = [r.status_code for r in asyncio.run(run())]
    assert statuses == [400, 400, 400, 200]


def test_auth_localhost_only(api, monkeypatch):
    """远程来源必须被拒；本机**显式开启后**才给登录页（v0.2.209）。"""
    import asyncio

    # 原来"来源是 127.0.0.1 就直接发 30 天会话"，等于任何 loopback 通道
    # （端口转发、host 网络、SSRF、同机进程）都是整站免密入口。
    # 现在默认要求和别人一样带一次性 token，本机免密必须显式打开。
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")

    app = api.app

    async def remote():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 443)),
                base_url="http://test") as client:
            return await client.get("/auth"), await client.post("/api/auth/start")

    blocked, started = asyncio.run(remote())
    assert blocked.status_code == 403 and started.status_code == 403

    async def local():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5555)),
                base_url="http://test") as client:
            page = await client.get("/auth")
            started = await client.post("/api/auth/start")
            return page, started

    page, started = asyncio.run(local())
    assert page.status_code == 200 and "扫码登录" in page.text
    token = started.json()["token"]

    async def with_token():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 443)),
                base_url="http://test") as client:
            return await client.get(f"/auth?token={token}")

    assert asyncio.run(with_token()).status_code == 200       # 一次性 token 可经隧道进来


def test_auth_status_requires_valid_token(api):
    """无 token / token 不对 → 403（轮询接口不再向任何人泄露登录状态）。"""
    import asyncio

    async def run():
        async with api() as client:
            return await client.get("/api/auth/status"), await client.get("/api/auth/status?token=bad")

    no_token, bad = asyncio.run(run())
    assert no_token.status_code == 403 and bad.status_code == 403


def test_auth_token_one_time_and_mints_short_session(api):
    """一次性 token 第二次 /auth → 403；首次消费换成 ≤5 分钟的 session token。"""
    import asyncio
    import re
    import time

    app = api.app

    async def start_local():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5555)),
                base_url="http://test") as client:
            return (await client.post("/api/auth/start")).json()["token"]

    token = asyncio.run(start_local())
    assert 0 < app.state.auth_tokens[token] - time.time() <= 300

    async def open_twice():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 443)),
                base_url="http://test") as client:
            return (await client.get(f"/auth?token={token}"),
                    await client.get(f"/auth?token={token}"))

    first, second = asyncio.run(open_twice())
    assert first.status_code == 200 and second.status_code == 403

    m = re.search(r'const TOKEN = "([^"]+)"', first.text)
    assert m is not None, "登录页必须把 session token 注入给轮询脚本"
    session_token = m.group(1)
    assert 0 < app.state.auth_sessions[session_token] - time.time() <= 300

    async def status(tok: str):
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 443)),
                base_url="http://test") as client:
            return await client.get(f"/api/auth/status?token={tok}")

    assert asyncio.run(status(session_token)).status_code == 200
    assert asyncio.run(status(token)).status_code == 403      # 一次性 token 已被消费


def test_status_shape(api, tmp_db):
    import asyncio

    async def run():
        async with api() as client:
            return (await client.get("/api/status")).json()

    body = asyncio.run(run())
    assert set(body) == {"version", "services", "counts", "pools", "upstream_1h", "notify_ok",
                         "notify_last_error", "disk_used_pct", "maintenance", "budget_exhausted",
                         # 维护模式现在有 TTL，状态页要能回答"还有几小时恢复"（v0.2.209）
                         "maintenance_left_h",
                         # 首页「agent 最后活动 N 分钟前」：口径与 watchdog 规则 3 同一份
                         "agent_last_turn_at", "agent_turn_stale_min",
                         # **主源/备源命中统计**（v0.2.188）：降级时接口照样 200，
                         # 只有对比源名才看得出精度在悄悄下降
                         "sources",
                         # 收盘后没有新回合是预期，前端不能只按分钟数标红
                         "in_session"}
    assert set(body["services"]) == {"api", "jobs", "agent"}
    assert body["services"]["jobs"]["last_beat_at"] is None
    assert set(body["upstream_1h"]) == {"pool", "sector", "market", "eod", "auction",
                                        "members", "backfill"}
    assert body["upstream_1h"]["pool"] == 0                  # 缺键补 0，不 500


def test_status_reads_calls_by_scope(api, tmp_db):
    import asyncio

    tmp_db.execute("INSERT OR REPLACE INTO service_heartbeat(service, last_beat_at, detail)"
                   " VALUES ('jobs', ?, ?)", (T0.isoformat(), json.dumps({"calls_by_scope": {"pool": 7}})))
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/status")).json()

    body = asyncio.run(run())
    assert body["upstream_1h"]["pool"] == 7 and body["upstream_1h"]["market"] == 0
    assert body["services"]["jobs"]["stale_s"] == 0


def test_status_notify_down_then_recovers(api, tmp_db):
    import asyncio

    def insert_push(ts, kind, status, body=None, level="P2"):
        tmp_db.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, status, trade_date, body)"
            " VALUES (?,?,?,?,1,?,20261030,?)",
            (ts, kind, level, f"x-{ts}-{kind}", status, body))
        tmp_db.commit()

    insert_push("2026-10-30T09:00:00+08:00", "push_channel_down", "failed", "ntfy 500")

    async def run():
        async with api() as client:
            down = (await client.get("/api/status")).json()
            return down

    down = asyncio.run(run())
    assert down["notify_ok"] is False and down["notify_last_error"] == "ntfy 500"

    insert_push("2026-10-30T09:30:00+08:00", "agent_note", "accepted")
    assert asyncio.run(run())["notify_ok"] is True


def test_confirm_result_does_not_count_as_success(api, tmp_db):
    import asyncio

    tmp_db.execute("INSERT INTO push_log(ts, kind, level, seq_id, segment, status, trade_date, body)"
                   " VALUES ('2026-10-30T09:00:00+08:00','push_channel_down','P2','pcd',1,'failed',20261030,'down')")
    tmp_db.execute("INSERT INTO push_log(ts, kind, level, seq_id, segment, status, trade_date)"
                   " VALUES ('2026-10-30T09:30:00+08:00','confirm_result','P2','cr',1,'accepted',20261030)")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/status")).json()

    assert asyncio.run(run())["notify_ok"] is False       # 确认回调从没经过 ntfy


def test_maintenance_flag(api, tmp_db):
    import asyncio

    tmp_db.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES ('maintenance.flag','1')")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/status")).json()

    assert asyncio.run(run())["maintenance"] is True


def test_healthz(api):
    """`/healthz` 免鉴权，且**带出版本号**：排障第一个问题就是「线上是哪一版」。

    版本号来自 `core/version.py` 这唯一来源，不是镜像 tag 也不是环境变量。
    """
    import asyncio

    from core.version import VERSION

    async def run():
        async with api() as client:
            return await client.get("/healthz")

    body = asyncio.run(run()).json()
    assert body["ok"] is True
    assert body["version"] == VERSION


def test_spa_fallback_excludes_server_routes(api, monkeypatch):
    # 本机免密默认已关闭（v0.2.209）：这条用例测的是"路由不被 SPA 吃掉"，
    # 与鉴权无关，所以显式打开，而不是依赖默认行为。
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")
    import asyncio

    async def run():
        async with api() as client:
            return (
                await client.get("/api/nope"),
                await client.get("/healthz"),
                await client.get("/auth"),
                await client.get("/api/auth/status"),
            )

    api_404, health, auth, auth_status = asyncio.run(run())
    # /api/nope 绝不能被 SPA 回落吞掉（前端拿到 200 + HTML 会把 JSON 解析炸掉）
    assert api_404.status_code == 404 and "text/html" not in api_404.headers.get("content-type", "")
    # /healthz 免鉴权即可，正文必须带版本（见 test_healthz）
    assert health.json()["ok"] is True and health.json()["version"]
    # /auth 是服务端登录页（不是 SPA 回落）：正文必须是「扫码登录」而不是 index.html
    assert auth.status_code == 200 and "扫码登录" in auth.text
    assert auth_status.status_code == 403      # status 受保护：无 token 不再泄露登录状态


def test_spa_prefixes_do_not_shadow_frontend_routes(api):
    """/authors/1、/auth-log、/healthzzz 是前端自己的路由，回落 index.html 而不是 404 JSON。

    **`web/dist` 是构建产物、不入库**（见 .gitignore）。没构建过时 `api/routes.py`
    的 SPA 回落按设计返回 404「前端产物不存在」——那是正确行为，不是要靠这条测试
    抓的缺陷。所以这里显式跳过，而不是断言 200：否则测试会依赖「本地碰巧构建过」，
    CI 上必红（第一次跑 CI 就是这么红的）。
    """
    import asyncio

    if not (Path("web/dist/index.html")).exists():
        pytest.skip("web/dist 未构建（make test-web 或镜像构建后才有）")

    async def run():
        async with api() as client:
            return {p: await client.get(p) for p in ("/authors/1", "/auth-log", "/healthzzz")}

    for path, resp in asyncio.run(run()).items():
        assert resp.status_code == 200 and "text/html" in resp.headers["content-type"], path
        assert "选股盯盘" in resp.text, path


def test_pool_factors_returned_as_object(api):
    """库里存 JSON 文本；原样返回会让前端 factorsOf 拿到字符串。"""
    import asyncio

    async def run():
        async with api() as client:
            return await client.get("/api/pool")

    body = asyncio.run(run()).json()
    for row in body["rows"]:
        assert row["factors"] is None or isinstance(row["factors"], dict)


def test_watch_pct_threshold_rejects_bool(api, CFG):
    """`True` 是 int 的子类，会被存成 1.0 当阈值。"""
    import asyncio

    async def run():
        async with api() as client:
            headers = {"Origin": f"https://{CFG.notify.public_host}"}
            return [await client.post("/api/watch", json=body, headers=headers)
                    for body in ({"code": "sh600519", "pct_threshold": True},
                                 {"code": "sh600519", "pct_threshold": "Infinity"},  # JSON 允许

                                 # 合法值按**比例**写：0.035 = 3.5%
                                 {"code": "sh600519", "pct_threshold": 0.035})]

    bad_bool, bad_inf, ok = asyncio.run(run())
    assert bad_bool.status_code == 422 and bad_inf.status_code == 422
    assert ok.status_code == 200


def test_status_in_session_excludes_lunch_break(api, tmp_db):
    """午休期间 `in_session` 必须是 False——与 agent 的唤醒规则同一口径。

    接口算午休的话，12:00 返回 true，前端就会按「交易时段内超 15 分钟没回合」
    把正常午休标红（实机验证过：11:29 最后一回合 → 12:00 显示红色）。
    """
    import asyncio

    async def run():
        async with api() as client:
            return (await client.get("/api/status")).json()

    body = asyncio.run(run())
    assert body["in_session"] is False, "午休（或非交易时段）被判成交易中"


# ---- 访问口令（D25 的鉴权终于接上了）----------------------------------


def test_protected_route_requires_password(api, tmp_db, monkeypatch):
    """设置口令后，**未带凭据**访问业务接口必须 401。

    之前 `/auth` 那套 session 只用在 `/api/auth/status` 自己身上，
    所有业务接口（含 `/api/status`、`/api/pool`、`/api/chat`）**完全裸奔**，
    外网任何人可读。这里把口令真正挂到路由上。
    """
    import asyncio

    monkeypatch.setenv("SS_WEB_USER", "u")
    monkeypatch.setenv("SS_WEB_PASS", "p")

    async def run():
        async with api() as client:
            return await client.get("/api/status")

    r = asyncio.run(run())
    assert r.status_code == 401, f"未带凭据竟返回 {r.status_code}"
    assert r.headers.get("www-authenticate", "").lower().startswith("basic")


def test_protected_route_accepts_correct_password(api, tmp_db, monkeypatch):
    import asyncio
    import base64

    monkeypatch.setenv("SS_WEB_USER", "u")
    monkeypatch.setenv("SS_WEB_PASS", "p")
    cred = base64.b64encode(b"u:p").decode()

    async def run():
        async with api() as client:
            return await client.get("/api/status", headers={"Authorization": f"Basic {cred}"})

    assert asyncio.run(run()).status_code == 200


def test_wrong_password_rejected(api, tmp_db, monkeypatch):
    import asyncio
    import base64

    monkeypatch.setenv("SS_WEB_USER", "u")
    monkeypatch.setenv("SS_WEB_PASS", "p")
    cred = base64.b64encode(b"u:wrong").decode()

    async def run():
        async with api() as client:
            return await client.get("/api/status", headers={"Authorization": f"Basic {cred}"})

    assert asyncio.run(run()).status_code == 401


def test_healthz_stays_open_for_docker(api, tmp_db, monkeypatch):
    """`/healthz` 必须免鉴权：docker healthcheck 不带凭据，挡了会被判 unhealthy。"""
    import asyncio

    monkeypatch.setenv("SS_WEB_USER", "u")
    monkeypatch.setenv("SS_WEB_PASS", "p")

    async def run():
        async with api() as client:
            return await client.get("/healthz")

    assert asyncio.run(run()).status_code == 200


def test_no_password_configured_keeps_open(api, tmp_db, monkeypatch):
    """没配口令时保持开放（本机开发/内网），不把自己锁在门外。"""
    import asyncio

    monkeypatch.delenv("SS_WEB_PASS", raising=False)

    async def run():
        async with api() as client:
            return await client.get("/api/status")

    assert asyncio.run(run()).status_code == 200


def test_api_disk_used_pct_matches_df_on_ext4(monkeypatch):
    """**分子分母都要对**，且必须与 `df` 同口径。

    ext4 给 root 保留 5%。踩过两次，都在**真实 ext4 才暴露**：
     ① 分子写成 `blocks-bavail` → 保留块被算成"已用"，报 90.1%（df 84.6%）
     ② 分母写成 `blocks` → 保留块进分母，报 85.5%
    macOS 的 HFS/APFS 没有保留块（`f_bfree == f_bavail`），
    三种写法在本机结果相同——所以必须**造出保留块**来测。
    """
    import os as _os

    class FakeStat:
        # 100G 盘：已用 80G、非 root 可用 10G、保留 10G
        f_frsize = 1
        f_blocks = 100 * 2**30
        f_bfree = 20 * 2**30          # 含保留块
        f_bavail = 10 * 2**30         # 不含保留块
    monkeypatch.setattr(_os, "statvfs", lambda p: FakeStat())

    from api.routes import _disk_used_pct
    got = _disk_used_pct("data")
    assert abs(got - 88.9) < 0.2, f"应该是 used/(used+free)=88.9%，实际 {got:.1f}%"
    # 该 fixture 下错误的写法只有两种，各自对应一个真会出现的错法：
    assert abs(got - 90.0) > 1, f"分子用了 blocks-bavail（保留块算成已用）：{got:.1f}%"
    assert abs(got - 80.0) > 5, f"分母用了 blocks（保留块进分母）：{got:.1f}%"
    # 读不到时必须是 None，不能是 0（0 会让所有告警阈值失效）
    monkeypatch.setattr(_os, "statvfs", lambda p: (_ for _ in ()).throw(OSError("boom")))
    assert _disk_used_pct("data") is None


def test_public_deploy_without_password_refuses_to_start(monkeypatch, tmp_path):
    # `import api.main` 会在**模块级**构造 app 并连数据库，默认路径是
    # `/app/data/market.db`（容器内的 bind mount）。本地/CI 没这个目录，
    # import 直接 OSError —— 看起来像被测逻辑坏了，其实是 import 副作用。
    # 这两条只想测 `_warn_if_placeholder_config` 这个纯函数，把库指到 tmp 即可。
    monkeypatch.setenv("SS_DB_PATH", str(tmp_path / "t.db"))
    """**公网部署 + 口令缺失 = 拒绝启动，不能 fail-open。**

    `api/auth.py` 的中间件在口令为空时 `return await call_next(request)`
    ——全站放行。表现是"一切正常、页面能用"，日志里一条 warning 没人会看。
    届时 `/api/status`、`/api/push-log` 全量可读，`/api/chat` 能烧 LLM 预算。

    路径写错、`chmod` 不对、迁移机器漏建 web.env，任何一处都会静默变成这样。
    """
    import importlib

    import api.main as api_main

    monkeypatch.delenv("SS_WEB_PASS", raising=False)

    class _Cfg:
        class notify:
            public_host = "stock.mysite.dev"        # 真域名，不是 RFC 2606 占位值

    with pytest.raises(SystemExit) as exc:
        api_main._warn_if_placeholder_config(_Cfg())
    assert "SS_WEB_PASS" in str(exc.value)
    assert "拒绝启动" in str(exc.value)


def test_local_dev_without_password_still_starts(monkeypatch, caplog, tmp_path):
    monkeypatch.setenv("SS_DB_PATH", str(tmp_path / "t.db"))   # 同上：避开 /app
    """本地开发（public_host 还是占位域）不该被拦——否则跑不起来。"""
    import api.main as api_main

    monkeypatch.delenv("SS_WEB_PASS", raising=False)

    class _Cfg:
        class notify:
            public_host = "stock.example.com"      # RFC 2606 占位域

    api_main._warn_if_placeholder_config(_Cfg())   # 不抛


def test_watch_delete_missing_returns_404_not_ok(api, CFG):
    """删除一只不在自选里的票 = 404，不是 `{"ok": true}`（2026-11-28）。

    原先一律返回 200 + `{"ok": True}`，前端据此显示「已删除」。
    如果 code 拼错了（多一位、少一位），读者看到「已删除」而实际什么都没发生 ——
    他会以为已经删干净了，下次打开还在。

    三种结局必须能分开：删掉了 / 本来就没有 / 删除失败。
    """
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}"}

    async def run():
        async with api() as client:
            return await client.delete("/api/watch/sh999999", headers=hdr)

    r = asyncio.run(run())
    assert r.status_code == 404, f"删除不存在的票返回了 {r.status_code}，会让前端说「已删除」"
    assert "不在自选里" in r.json()["detail"]


def test_watch_delete_twice_second_is_404(api, CFG):
    """连删两次：第一次 200，第二次 404（那条信息本身是准确的）。"""
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}"}

    async def run():
        async with api() as client:
            await client.post("/api/watch", json={"code": "sh600519"}, headers=hdr)
            first = await client.delete("/api/watch/sh600519", headers=hdr)
            second = await client.delete("/api/watch/sh600519", headers=hdr)
            return first, second

    first, second = asyncio.run(run())
    assert first.status_code == 200 and first.json()["removed"] == 1
    assert second.status_code == 404


def test_settings_survives_missing_config_files(api):
    """配置文件**不存在** = 确实没配，返回空对象（不该 500）。"""
    import asyncio

    async def run():
        async with api() as client:
            return await client.get("/api/settings")

    r = asyncio.run(run())
    assert r.status_code == 200
    assert set(r.json()) == {"strategy", "markets"}


def test_settings_reports_corrupt_config_instead_of_empty(api, tmp_path, monkeypatch):
    """配置文件**坏了**必须说出来，不许返回空对象（2026-11-28）。

    原先 `except (OSError, Exception): return {}` 把"文件不存在"和"文件
    解析失败"混成同一个空字典 —— 设置页显示两个 `{}`，读者会以为
    "这个系统没有配置"。同一条主线的服务端版本：空字典有资格被当成结论，
    读失败没有。
    """
    import asyncio
    from pathlib import Path

    # 造一个缩进坏掉的 YAML
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    (cfgdir / "strategy.yaml").write_text("a:\n  b: 1\n   c: 2\n", encoding="utf-8")
    (cfgdir / "markets.yaml").write_text("cn_main: true\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)

    async def run():
        async with api() as client:
            return await client.get("/api/settings")

    r = asyncio.run(run())
    assert r.status_code == 500, f"坏掉的配置返回了 {r.status_code}，页面会显示成空配置"
    assert "解析失败" in r.json()["detail"]


def test_unhandled_exception_hides_internals_but_logs_a_trace(api, tmp_db, caplog):
    """兜底异常：响应脱敏 + 日志留全栈（2026-11-28）。

    原实现 `{"detail": str(exc)}` 有两个问题：
      1. 信息泄漏 —— `str(exc)` 常带绝对路径、表名、SQL 片段；
      2. **没有日志** —— 500 只在浏览器出现过，服务端一个字都没留，
         运维只能听用户说"出错了"，无从检索。

    与看门狗那个 `except: pass` 是同一种病：**故障发生了，但没人能看见**。
    """
    import asyncio
    import logging

    # 让 latest_pool_date 抛一个带敏感内容的异常
    import api.routes as R

    async def run():
        app = api()._transport.app
        # 直接换掉路由函数的依赖：用 monkeypatch 风格临时替换
        return app

    app = asyncio.run(run())
    # 通过一个必然抛错的请求触发：非法的 limit 已被 FastAPI 拦住，
    # 所以这里直接调用 handler 本身来验证行为（不依赖具体路由）。
    handler = None
    for h in app.exception_handlers.values():
        if h.__name__ == "_unhandled":
            handler = h
            break
    assert handler is not None, "没有注册兜底异常处理器"

    class FakeReq:
        method = "GET"
        url = type("U", (), {"path": "/api/boom"})()

    with caplog.at_level(logging.ERROR, logger="api"):
        resp = asyncio.run(handler(FakeReq(), RuntimeError("/app/data/market.db is locked")))

    body = resp.body.decode()
    assert resp.status_code == 500
    # 对外：不泄露路径/原始消息
    assert "market.db" not in body, f"响应里泄露了内部细节：{body}"
    assert "服务内部错误" in body
    # 编号必须出现在响应里，运维才能对照
    import re
    m = re.search(r"req=|编号 ([0-9a-f]{8})", body)
    assert m or re.search(r"[0-9a-f]{8}", body), f"响应里没有可追溯的编号：{body}"
    # 对内：日志里有完整堆栈
    assert any("未处理异常" in r.message for r in caplog.records), "500 没有写日志"
    assert any("market.db" in str(r.exc_info) for r in caplog.records if r.exc_info), (
        "日志里没有原始异常（运维查不到根因）")


def test_watch_add_rejects_non_ascii_code(api, CFG):
    """含换行/空白的 code 必须 422（2026-11-29，P1）。

    原判据只有 `len(code) < 6`，于是 `"sh6005\n19"`、六个空格、
    `"abcdefgh"` 都能入库。watch_stock 的 code 会被 `jobs/snapshot.py`
    **原样拼进上游请求 URL**，含换行的值让 httpx 抛 `InvalidURL` ——
    它不是 `httpx.HTTPError` 子类，`core/http.py` 接不住，最终是
    每轮 pool 快照全部失败、60 秒后发 P0。

    而写这条数据的请求当时拿到的是 `{"ok": true}`。
    一条脏数据换一个永久故障，两边都看不出来。
    """
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}"}

    async def post(code):
        async with api() as client:
            return await client.post("/api/watch", json={"code": code}, headers=hdr)

    # 裸六位也在这一组：`classify_market` 对 600519 返回 None（"没有前缀
    # 就没有市场信息，不要猜"），它会被并进上游请求但永远取不到报价，
    # 于是这只票的所有告警静默 —— 而用户看到的是「已加入」。
    for bad in ("sh6005\n19", "      ", "abc def", "sh600519;drop", "中文代码",
                "a" * 30, "600519", "abcdefgh", "sh6005"):
        r = asyncio.run(post(bad))
        assert r.status_code == 422, f"{bad!r} 被接受了（{r.status_code}），会打进快照 URL"

    for good in ("sh600519", "sz000002", "bj430047"):
        assert asyncio.run(post(good)).status_code == 200, f"{good!r} 应该被接受"


def test_watch_add_rejects_malformed_body_as_422_not_500(api, CFG):
    """畸形请求体是 422，不是 500（2026-11-29）。

    原先直接 `await request.json()`：非法 JSON / 空 body / 数组都会抛到
    全局兜底 -> 500「服务内部错误」+ 一条未处理异常堆栈。
    输入错误被呈现成服务坏了。
    """
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}", "Content-Type": "application/json"}

    async def run():
        async with api() as client:
            return [await client.post("/api/watch", content=body, headers=hdr)
                    for body in (b"not json", b"", b"[1,2]", b'"hello"')]

    for r in asyncio.run(run()):
        assert r.status_code == 422, f"畸形 body 返回了 {r.status_code}（应为 422）"


def test_watch_add_is_idempotent_and_keeps_existing_config(api, CFG, tmp_db):
    """重复加入同一只票不能清掉它的 note / pct_threshold（2026-11-29）。

    原先 `INSERT OR REPLACE`：请求体没带的列被写成 NULL，source 被改成
    'manual'。pct_threshold 是这只票的告警阈值，清掉后回到按市场默认值，
    界面与接口都不提示。重复加入本应幂等。
    """
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}"}

    tmp_db.execute(
        "INSERT INTO watch_stock(code, note, pct_threshold, source, added_at)"
        " VALUES ('sh600519', '重要', 0.03, 'westock', '2026-01-01T00:00:00+08:00')")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return await client.post("/api/watch", json={"code": "sh600519"}, headers=hdr)

    assert asyncio.run(run()).status_code == 200
    row = tmp_db.execute(
        "SELECT note, pct_threshold, source FROM watch_stock WHERE code='sh600519'").fetchone()
    assert row[0] == "重要", f"重复加入清掉了 note：{row[0]!r}"
    assert row[1] == 0.03, f"重复加入清掉了阈值：{row[1]!r}"


def test_watch_add_rejects_non_positive_threshold(api, CFG):
    """阈值为 0 或负数必须拒（2026-11-29）。

    `watch_rules` 的判据是 `abs(chg) >= pct_threshold`：阈值 <= 0 时对
    任何有效行情都成立 —— 这只票每个 tick 都产生信号，不是"更灵敏"，
    是永远触发。
    """
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}"}

    async def run():
        async with api() as client:
            return [await client.post("/api/watch",
                                      json={"code": "sh600519", "pct_threshold": v}, headers=hdr)
                    for v in (0, -5, -0.01, 5, 10)]

    for v, r in zip((0, -5, -0.01, 5, 10), asyncio.run(run())):
        # 5 / 10 是"按百分比填"的常见错误：存进去会被当成 500% / 1000%，
        # 这条票的阈值告警静默失效。也要拒。
        assert r.status_code == 422, f"阈值 {v} 被接受了（应为比例，10% 填 0.10）"


def test_pct_threshold_is_a_ratio_not_a_percent(api, CFG, tmp_db):
    """阈值存的是**比例**（0.10 = 10%），不是百分比（2026-11-29，P2）。

    `watch_rules` 里是 `abs(price/prev - 1) >= pct_threshold`，
    `config/strategy.yaml` 的注释写着"百分比/幅度类参数一律以比值存
    （0.5% → 0.005，12% → 0.12）"，默认值是 0.05。

    我第一版校验写成 `(0, 100]` 并注释"单位：百分比" —— 用户填 5
    （想设 5%）会存成 5.0，判据拿它和 chg（如 0.05）比，永远不成立：
    这条票的阈值告警**静默失效**，界面还显示"阈值 5%"。
    单位写错不会报错，只会让功能不出声。
    """
    import asyncio

    hdr = {"Origin": f"https://{CFG.notify.public_host}"}

    async def post(v):
        async with api() as client:
            return await client.post("/api/watch",
                                     json={"code": "sh600519", "pct_threshold": v},
                                     headers=hdr)

    # 按百分比填的常见错误值必须被拒
    for wrong in (5, 10, 3.5):
        assert asyncio.run(post(wrong)).status_code == 422, \
            f"{wrong} 被当成比例收下了 —— 它会变成 {wrong * 100}% 阈值，告警永不触发"

    # 比例必须收下，且原样存
    assert asyncio.run(post(0.1)).status_code == 200
    row = tmp_db.execute(
        "SELECT pct_threshold FROM watch_stock WHERE code='sh600519'").fetchone()
    assert row[0] == 0.1, f"0.10 没有原样存：{row[0]!r}"


def test_status_counts_are_today_only(api, tmp_db, CFG):
    """首页「今日活动」的三个计数必须是**今日**（2026-11-29，P1）。

    原先是无条件 `count(*)`：event_log 由 cleanup 保留 30 天、signals
    根本不清，于是那三枚徽章实际是「30 天事件数」「建库以来信号数」。
    而日志页的同一组数字是按 trade_date 过滤的 —— 同一概念两个口径，
    且首页那个每天都错（首日之后必然远大于当日）。
    """
    import asyncio

    for _d, _ts in ((20261030, "2026-10-30"), (20260105, "2026-01-05")):
        tmp_db.execute(
            "INSERT INTO event_log(ts, trade_date, market, kind, scope, payload, salience, dedupe_key)"
            " VALUES (?, ?, 'cn_main', 'x', 'stock', '{}', 1.0, ?)",
            (f"{_ts}T09:30:00+08:00", _d, f"k{_d}"))
        tmp_db.execute(
            "INSERT INTO signals(ts, trade_date, market, code, kind, level, event_id, seq, payload)"
            " VALUES (?, ?, 'cn_main', 'sh600519', 'x', 'info', 1, 1, '{}')",
            (f"{_ts}T09:31:00+08:00", _d))
    tmp_db.commit()

    async def run():
        async with api() as client:
            return await client.get("/api/status")

    c = asyncio.run(run()).json()["counts"]
    assert c["event_log"] == 1, f"事件数不是今日口径：{c['event_log']}"
    assert c["signals"] == 1, f"信号数不是今日口径：{c['signals']}"


def test_signals_defaults_to_today_not_all_history(api, tmp_db):
    """不传 date 应返回**今天**，不是全库历史（2026-11-29，P1）。

    signals 表没有任何清理规则，会一直累积；前端 Signals 页只显示
    `ts.slice(11,19)`，于是一条上个月的信号会显示成「09:31:00」，
    与今天的无法区分。
    """
    import asyncio

    tmp_db.execute(
        # 注意夹具的"今天"是 20261030（FixedClock），所以这里必须插别的日期
        "INSERT INTO signals(ts, trade_date, market, code, kind, level, event_id, seq, payload)"
        " VALUES ('2026-01-05T09:31:00+08:00', 20260105, 'cn_main', 'sh600519', 'x', 'info', 1, 1, '{}')")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return await client.get("/api/signals")

    assert asyncio.run(run()).json()["rows"] == [], "默认返回了历史信号，不是今天"


def test_signals_date_zero_does_not_return_everything(api, tmp_db):
    """`date=0` 不许被当成「没传」，也不许返回全库历史（2026-11-29，P2）。

    两种改法都能接受：返回空（那天没有）或 422（日期不合法）。
    不可接受的是**静默返回全量** —— 调用方以为在看 0 号那天。
    现在走 `Query(ge=19000101)` 的 422。
    """
    import asyncio

    tmp_db.execute(
        # 注意夹具的"今天"是 20261030（FixedClock），所以这里必须插别的日期
        "INSERT INTO signals(ts, trade_date, market, code, kind, level, event_id, seq, payload)"
        " VALUES ('2026-01-05T09:31:00+08:00', 20260105, 'cn_main', 'sh600519', 'x', 'info', 1, 1, '{}')")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return await client.get("/api/signals?date=0")

    r = asyncio.run(run())
    assert r.status_code == 422, (
        f"date=0 返回了 {r.status_code}；它要么该 422，要么该是空列表，"
        "绝不能是「全库历史」")


def test_huge_date_is_422_not_500(api):
    """超大整数日期必须是 422，不是 500（2026-11-29，P2）。

    原先没有上下界，FastAPI 正常解析任意精度整数，绑进 SQLite 时抛
    OverflowError -> 兜底 500「服务内部错误」。
    """
    import asyncio

    async def run():
        async with api() as client:
            return [await client.get(p) for p in
                    ("/api/signals?date=99999999999999999999999999",
                     "/api/pool?date=99999999999999999999999999")]

    for r in asyncio.run(run()):
        assert r.status_code == 422, f"超大日期返回了 {r.status_code}（应为 422）"


def test_hook_read_out_of_range_id_is_403_not_500(api):
    """超范围 id 必须 403（2026-11-29，P2）。

    这条路由在 SELF_SIGNED_PREFIXES 里对公网匿名放行。原先只有
    `row is None -> 403`，超 int64 的 id 让 sqlite3 抛 OverflowError
    -> 500 + 带堆栈的 error 日志。匿名者因此能刷日志，也能从
    「500 vs 403」区分出参数越界 —— 而这条路由的前提是「统一 403，
    不给任何存在性探针」。
    """
    import asyncio

    async def run():
        async with api() as client:
            return await client.post("/api/hook/signals/99999999999999999999999999/read?t=bad")

    assert asyncio.run(run()).status_code == 403


def test_turns_are_capped_and_say_so(api, tmp_db):
    """回合列表要有上限，且截断必须说出来（2026-11-29，P1）。

    `agent_turn` 在空转日会爆炸式增长（watchdog.py 的记录：单日 17998 行）。
    按实测每回合约 428 字节，一次响应约 7.7MB，而前端每 30 秒拉一次 ——
    **最需要看日志的那一天，排障页每半分钟拖 7.7MB**，恰好把排障能力压死。

    而"只看到最近 500 条"必须明确说出来，否则会被当成
    "这一天只有 500 个回合"。
    """
    import asyncio

    for _ in range(600):
        tmp_db.execute(
            "INSERT INTO agent_turn(ts, wake_kind, context_digest, tool_calls,"
            " rounds, decision, why, fallback, market) VALUES (?,?,?,?,?,?,?,?,?)",
            ("2026-10-30T10:00:00+08:00", "heartbeat", "d", "[]", 1,
             "silent", "", 0, "cn_main"))
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/agent-log?date=20261030")).json()

    body = asyncio.run(run())
    assert len(body["turns"]) <= 500, f"回合没截断：{len(body['turns'])}"
    assert body["turns_truncated"] is True, "截断了但没说 —— 会被当成只有这么多回合"


def test_alert_reports_undelivered_as_not_sent(api, tmp_db, CFG):
    """`_alert` 必须看 dispatcher 的返回值（2026-11-29，P2）。

    dispatcher 的契约：True = 真的发了；False = 维护模式/去重跳过/
    **发布失败**/演练。原先无条件返回 True —— 把"没送达"报告成"已发出"，
    而 check() 的调用方按这个结果记录"已经告警过"。
    """
    from datetime import datetime
    from api import watchdog
    from core.clock import FixedClock

    class _FailDispatcher:
        def alert(self, kind, text, level="P0"):
            return False            # ntfy 挂了 / 演练

    now = datetime(2026, 10, 30, 10, 0, tzinfo=SH)
    sent = watchdog._alert(tmp_db, FixedClock(now), _FailDispatcher(),
                           "llm_down", "x", now)
    assert sent is False, f"未送达被报告成已发出：{sent!r}"


def test_corrupt_heartbeat_detail_is_logged_not_silent(api, tmp_db, caplog):
    """`service_heartbeat.detail` 坏掉时必须留痕（2026-11-29）。

    原先 `except ValueError: pass`，于是 `calls_by_scope` 全 0 ——
    界面上看是"今天没调用任何接口"，而那是一个具体结论。
    """
    import asyncio

    tmp_db.execute(
        "INSERT INTO service_heartbeat(service, last_beat_at, detail)"
        " VALUES ('jobs', '2026-10-30T10:00:00+08:00', '{ 坏掉的 json')")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return await client.get("/api/status")

    import logging
    with caplog.at_level(logging.WARNING, logger="api"):
        r = asyncio.run(run())
    assert r.status_code == 200, "坏 detail 不该让整个 status 挂掉"
    assert any("detail" in rec.message for rec in caplog.records), (
        "detail 解析失败被静默吞掉了，界面上只会显示「今天没调用」")


def test_chat_session_id_out_of_int64_is_422_not_500(api, CFG):
    """超范围 `session_id` 必须 422（2026-11-30，P2）。

    Pydantic 的 `int` 接受任意精度整数，而它会被绑进 SQLite 的 INTEGER
    参数 —— 超过 int64 时 sqlite3 抛 OverflowError，落到兜底处理器
    变成 500「服务内部错误」。那本该是 4xx。
    """
    import asyncio

    async def run():
        async with api() as client:
            return await client.post(
                "/api/chat",
                json={"session_id": 10 ** 30, "text": "hi"},
                headers={"Origin": f"https://{CFG.notify.public_host}"})

    assert asyncio.run(run()).status_code == 422


# --- 下面是 main 独有的测试（PR 分支没有），合并时补回 ---

def test_opt_out_does_not_apply_when_password_is_set(monkeypatch):
    """设了口令就不存在"豁免"这回事：不配豁免也不该有任何告警。"""
    import api.main as api_main

    monkeypatch.setenv("SS_WEB_PASS", "x")
    monkeypatch.delenv("SS_ALLOW_OPEN_WEB", raising=False)

    class _Cfg:
        class notify:
            public_host = "stock.mysite.dev"

    api_main._warn_if_placeholder_config(_Cfg())


# --- 下面是 main 独有的测试（PR 分支没有），合并时补回 ---

def test_pool_exposes_adj_box_so_the_adj_chart_can_draw_it(api, tmp_db):
    """**`/api/pool` 必须回 `box_*_adj`**（v0.2.194）。

    详情页可以切到「前复权」，那时 K 线是复权价。原来接口只回 raw 箱体，
    前端就只能画 raw 线——两者差着几倍因子，实机偏差 6%~19%。
    库里有这两列，只是接口没回。
    """
    import asyncio

    tmp_db.execute(
        "INSERT OR REPLACE INTO pool(trade_date, market, code, rank, score, factors, box_days,"
        " box_high_adj, box_low_adj, box_high_raw, box_low_raw, close_raw, box_vol_mean, pos_in_box)"
        " VALUES (20261030,'cn_main','sh600519',1,90,'{}',40,30.0,27.0,10.0,9.0,9.5,1000.0,0.5)")
    tmp_db.commit()

    async def run():
        async with api() as client:
            return (await client.get("/api/pool?date=20261030")).json()

    body = asyncio.run(run())
    r = body["rows"][0]
    assert r["box_high_adj"] == 30.0 and r["box_low_adj"] == 27.0
    assert r["box_high_raw"] == 10.0 and r["box_low_raw"] == 9.0


# --- 下面是 main 独有的测试（PR 分支没有），合并时补回 ---

def test_public_deploy_can_opt_out_explicitly(monkeypatch, caplog):
    """`SS_ALLOW_OPEN_WEB=1` 是"知道自己在做什么"的显式豁免，且必须写明网页不鉴权。

    背景（v0.2.243）：README 的快速开始让人把 `public_host` 改成真域名。有人在本机
    看效果时改了域名却没配口令，`api` 就会在 `restart: unless-stopped` 下无限重启，
    原来没有任何出口。
    """
    import api.main as api_main

    monkeypatch.delenv("SS_WEB_PASS", raising=False)
    monkeypatch.setenv("SS_ALLOW_OPEN_WEB", "1")

    class _Cfg:
        class notify:
            public_host = "stock.mysite.dev"

    with caplog.at_level("WARNING"):
        api_main._warn_if_placeholder_config(_Cfg())     # 不抛
    assert any("完全不鉴权" in r.getMessage() for r in caplog.records), \
        "豁免生效时没有日志说明网页不鉴权"


# --- 下面是 main 独有的测试（PR 分支没有），合并时补回 ---

def test_status_exposes_source_degradation(api, tmp_db):
    """**降级要能从 /api/status 看出来**（v0.2.188）。

    接口一直 200、但源从主源换成备源时，精度会悄悄下降——只看状态码
    永远发现不了。这里断言两个方向：jobs 心跳带了统计就透出，
    没带（旧进程）就是 null，不能 500。
    """
    import asyncio

    from core.db import connect as _connect

    conn = _connect(tmp_db) if not hasattr(tmp_db, "execute") else tmp_db
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO service_heartbeat(service, last_beat_at, detail)"
            " VALUES ('jobs', '2026-12-01T10:00:00+08:00', ?)",
            ('{"sources": {"primary_hits": 90, "fallback_hits": 10,'
             ' "fallback_ratio": 0.1, "upstream_dead": false}}',))

    async def run():
        async with api() as client:
            return (await client.get("/api/status")).json()

    body = asyncio.run(run())
    assert body["sources"]["fallback_hits"] == 10
    assert body["sources"]["fallback_ratio"] == 0.1


# --- 下面是 main 独有的测试（PR 分支没有），合并时补回 ---

def test_status_reuses_one_connection_per_request(tmp_db, CFG):
    """**一个请求只建一次连接**（v0.2.194）。

    `/api/status` 原来逐个 `one()` 调用，每次都走 `conn_factory()`；
    生产侧是"每次新建 SQLite 连接"，一个请求 **16 次建连**。
    建连要重新打开文件、设 PRAGMA，比查询本身贵得多。
    """
    import asyncio

    from api.routes import create_app
    from core.clock import FixedClock
    from tests.conftest import _API_T0, OfflineChatLlm  # noqa: PLC2701 —— 与 api fixture 同源

    made = []

    def factory():
        made.append(1)
        return tmp_db

    app = create_app(CFG, factory, FixedClock(_API_T0), chat_llm=OfflineChatLlm())
    made.clear()                      # 建 app 本身也会取连接，不算进请求

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as c:
            return await c.get("/api/status")

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert len(made) <= 2, (
        f"/api/status 建了 {len(made)} 次连接；应该复用一条（日历缓存另算）")
