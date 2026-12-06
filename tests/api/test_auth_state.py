"""**登录状态机必须能真的走到 `confirmed`**（v0.2.175）。

`/api/auth/start` 置 `waiting` 之后，**没有任何地方再改这个 state**，
而 `/api/auth/status` 的 `ok = (state == "confirmed")` —— 于是谁按这个接口轮询
都只会一直等下去，拿到一个永远不成立的承诺。后端登录页 `_AUTH_HTML` 正是靠
这个接口判断"已登录"，前端 `Auth.tsx`（已删）也是。
"""

import asyncio


def test_start_puts_state_in_waiting(api):
    """发起登录后状态是 `waiting`——这是状态机的起点，不是终点。"""

    async def run():
        async with api() as client:
            start = await client.post("/api/auth/start")
            assert start.status_code == 200, start.text
            token = start.json().get("token")
            assert token, start.text
            # 拿一次性 token 直接查 status 应该 403：它还不是 session
            probe = await client.get(f"/api/auth/status?token={token}")
            assert probe.status_code == 403, "一次性 token 不该被当成 session"
            return start

    asyncio.run(run())


def test_login_marks_session_confirmed(api, monkeypatch):
    """本机拿到 session 后，用这个 session 查 status 必须是 `ok: true`。

    走的是真实路径：`/auth`（127.0.0.1）→ 下发 session → `/api/auth/status`。

    v0.2.209：loopback 免密不再默认开启，这里显式打开（另有用例锁"默认拒绝"）。
    """
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")

    async def run():
        async with api() as client:
            # 测试客户端默认就是 127.0.0.1；已显式打开 SS_TRUST_LOOPBACK
            page = await client.get("/auth")
            assert page.status_code == 200, page.text
            import re

            m = re.search(r'const TOKEN = "([^"]+)"', page.text)
            assert m, "登录页里没有 session token"
            session = m.group(1)

            status = await client.get(f"/api/auth/status?token={session}")
            assert status.status_code == 200, status.text
            body = status.json()
            assert body.get("ok") is True, f"登录后仍报未确认：{body}"
            assert body.get("state") == "confirmed", body
            return body

    asyncio.run(run())


def test_status_without_session_is_403(api):
    """没有有效 session 一律 403，不能用 200+waiting 糊弄。"""

    async def run():
        async with api() as client:
            return await client.get("/api/auth/status?token=bogus")

    assert asyncio.run(run()).status_code == 403


def test_login_page_sets_a_usable_session_cookie(api, monkeypatch):
    """**配了口令时，登录页必须真的发一个能用的会话 Cookie**（v0.2.177）。

    前身只验证了 `/api/auth/status` 返回 `ok: true`——但那只是页面里的一段
    JS 状态，业务接口认的是 `ss_session` HMAC Cookie。没有 Cookie 的话
    "已登录"换不来任何访问权：手机端 `/api/status` 依旧 401。
    测试此前全绿，只因为 CI 与 fixture 都不设 `SS_WEB_PASS`，中间件整段放行。
    """
    monkeypatch.setenv("SS_WEB_PASS", "test-pass-123")
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")   # v0.2.209：本机免密需显式开启

    import re

    async def run():
        # **必须走 https**：会话 Cookie 是 `secure=True`（生产只有 https），
        # 用 http 客户端时 httpx 不会回传它 → 再怎么调都是 401。
        # 这类"测试环境与生产协议不一致"正是这条用例前身全绿的原因之一。
        import httpx

        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            page = await client.get("/auth")
            assert page.status_code == 200, page.text
            cookie = page.headers.get("set-cookie", "")
            assert "ss_session=" in cookie, f"登录页没有下发会话 Cookie：{cookie}"
            # 用这个 Cookie 访问需要口令的接口，必须能过
            got = await client.get("/api/status")
            assert got.status_code == 200, f"拿到 Cookie 仍然被拒：{got.status_code}"
            m = re.search(r"const TOKEN = \"([^\"]+)\"", page.text)
            assert m is not None, f"登录页里没有 session token：{page.text[:200]!r}"
            return got.status_code

    assert asyncio.run(run()) == 200


def test_loopback_is_not_trusted_by_default(api, monkeypatch):
    """默认**不允许** loopback 免密（v0.2.209）。

    这条用例是给未来的人看的：`/auth` 只要看到来源是 127.0.0.1 就发 30 天会话，
    等于"能从本机连上就等于登录"。当前拓扑里公网请求经 cloudflared 转发、
    源 IP 是容器 IP，走不到这条分支；但只要引入任何一种 loopback 通道
    （`ports:` 发布、host 网络、本地代理、SSRF、同机进程），它就是整站免密入口。
    """
    monkeypatch.delenv("SS_TRUST_LOOPBACK", raising=False)

    async def run():
        async with api() as client:          # 测试客户端来源就是 127.0.0.1
            return await client.get("/auth")

    resp = __import__("asyncio").run(run())
    assert resp.status_code == 403, "loopback 又被默认信任了"
