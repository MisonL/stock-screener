"""自选股接口的入参校验（v0.2.169）。

`code` 会被拼进上游查询串（`hq.sinajs.cn/list=<codes>`，逗号分隔），
所以必须校验成规范格式，不能只判长度。
"""

import asyncio


def _hdr(CFG):
    return {"Origin": f"https://{CFG.notify.public_host}"}


def test_watch_add_rejects_injection_shaped_code(api, CFG):
    """**`code` 会被拼进上游查询串**。

    原来只判 `len(code) >= 6`，于是 `sh600519&x=1`、`a,b`、`../../x` 一律放行：
    既不报错，又把脏数据写进 `watch_stock`，之后每次心跳都带着它去请求上游。
    """

    async def run():
        async with api() as client:
            return {
                bad: (await client.post("/api/watch", json={"code": bad},
                                        headers=_hdr(CFG))).status_code
                for bad in ["sh600519&x=1", "a,b", "../../etc/passwd",
                            "sh60051", "", "SH600519"]
            }

    got = asyncio.run(run())
    for code, status in got.items():
        assert status == 422, f"{code!r} 居然被接受了：{status}"


def test_watch_add_accepts_canonical_code(api, CFG):
    async def run():
        async with api() as client:
            return {
                good: (await client.post("/api/watch", json={"code": good},
                                         headers=_hdr(CFG))).status_code
                for good in ("sh600519", "sz300287", "bj830799")
            }

    got = asyncio.run(run())
    for code, status in got.items():
        assert status == 200, f"{code} 被误拒：{status}"


def test_watch_remove_validates_path_param(api, CFG):
    """删除路径的参数完全由调用方控制，也要校验。"""

    async def run():
        async with api() as client:
            return (await client.delete("/api/watch/notacode", headers=_hdr(CFG))).status_code

    assert asyncio.run(run()) == 422, "非法 code 居然走了删除"
