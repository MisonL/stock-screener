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
    """
    async def run():
        async with api() as client:
            # 测试客户端默认就是 127.0.0.1，等于"从 SSH 转发进来的本机访问"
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
