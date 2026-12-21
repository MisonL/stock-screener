"""响应压缩（v0.2.214）。

2026-12-07 实测 `/api/signals` 返回 40 KB 且**完全没有压缩**，而 Signals 页
每 10 秒轮询一次——开着页面一小时 14.4 MB 流量。手机端这几乎全是白跑。

这里钉三件事：中间件真的挂上了；大响应真的变小；小响应不被无谓压缩。
"""

import asyncio

import pytest


def test_gzip_middleware_is_installed(api):
    """结构化守卫：中间件必须在，且阈值不能是 0（否则每个小响应都付压缩开销）。"""
    from starlette.middleware.gzip import GZipMiddleware

    found = [m for m in api.app.user_middleware if m.cls is GZipMiddleware]
    assert found, "没有挂 GZipMiddleware——接口又回到完全不压缩的状态"
    assert found[0].kwargs.get("minimum_size", 0) >= 1024, (
        f"压缩阈值太小（{found[0].kwargs.get('minimum_size')}），"
        "健康检查这类小响应会被无谓压缩")


def _seed_signals(db, n=80):
    """造足够多的信号行，让响应真的超过 2 KB 阈值。

    不依赖夹具里恰好有多少数据——那取决于别的用例怎么 seed，
    靠它会让这条测试时绿时跳（跳过 = 没有证明）。
    """
    with db:
        for i in range(n):
            db.execute(
                "INSERT INTO signals(ts, trade_date, market, code, kind, level, event_id, seq, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                ("2026-12-07T10:00:00+08:00", 20261207, "cn_main", "sh600519",
                 "breakout", "P2", i + 1, i + 1,
                 '{"note":"这一行刻意放长一些，让响应稳定超过两 KB 的压缩阈值"}' * 2))


def test_large_response_is_compressed(api, tmp_db):
    """> 2 KB 的响应，带 `Accept-Encoding: gzip` 时必须真的压缩。"""
    _seed_signals(tmp_db)

    async def run():
        async with api() as client:
            # 路由默认只返回**今天**（PR #6 的日期作用域修复），而种子写的是
            # 20261207 —— 显式传日期，别让这条压缩测试依赖夹具的"今天"。
            return await client.get("/api/signals?date=20261207",
                                     headers={"Accept-Encoding": "gzip"})

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert len(resp.content) > 2048, f"造的样本只有 {len(resp.content)} 字节，说明 seed 没生效"
    assert resp.headers.get("content-encoding") == "gzip"


def test_small_response_stays_plain(api):
    """小响应不压缩：不值得，也会让 Content-Length 语义变复杂。"""
    async def run():
        async with api() as client:
            return await client.get("/healthz", headers={"Accept-Encoding": "gzip"})

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") != "gzip"
