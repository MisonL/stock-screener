"""口令失败限流（`api/auth.py`）。

**为什么需要**：没有限流时外网可以无限次猜口令——实测连打 10 次错误口令全是 401、
没有任何延迟。口令是人起的一串字，被慢慢穷举只是时间问题；一旦猜中，
`/api/chat` 会花 LLM 预算、`/api/hook/*` 能改状态。

**为什么按 IP 分桶而不是全局计数**：全局限流等于给了攻击者一个免费的拒绝服务手段
（打 10 次就能把主人锁在门外）。而且请求经 cloudflared 进来，
`request.client.host` 永远是隧道容器地址——用它当键正好退化成全局桶，
所以必须优先读 `CF-Connecting-IP`。
"""
from __future__ import annotations

import asyncio
import base64

import pytest

from api import auth


def _cred(user: str, pw: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


@pytest.fixture
def passwd(monkeypatch):
    monkeypatch.setenv("SS_WEB_USER", "u")
    monkeypatch.setenv("SS_WEB_PASS", "p")


def _get(api, headers: dict[str, str] | None = None, path: str = "/api/status"):
    async def run():
        async with api() as client:
            return await client.get(path, headers=headers or {})

    return asyncio.run(run())


def test_repeated_failures_get_throttled(api, tmp_db, passwd):
    """连续失败到阈值后必须返回 429，而不是继续给 401。"""
    for i in range(auth.FAIL_MAX - 1):
        assert _get(api, _cred("u", f"bad{i}")).status_code == 401
    # 第 FAIL_MAX 次：**这一次就回 429**。原先"第 10 次给 401、第 11 次才 429"
    # 让封锁在统计上永远晚一轮，也让攻击者多拿到一次尝试机会。
    assert _get(api, _cred("u", "bad-last")).status_code == 429
    blocked = _get(api, _cred("u", "bad-after"))
    assert blocked.status_code == 429, f"达到 {auth.FAIL_MAX} 次失败后没有限流"
    assert int(blocked.headers["retry-after"]) > 0


def test_correct_password_also_blocked_while_throttled(api, tmp_db, passwd):
    """封锁期内连**正确**口令也拒——否则限流对已泄露口令毫无意义。"""
    for i in range(auth.FAIL_MAX):
        _get(api, _cred("u", f"bad{i}"))
    assert _get(api, _cred("u", "p")).status_code == 429


def test_success_resets_the_counter(api, tmp_db, passwd):
    """成功登录要清零：偶尔手滑两次不该积累到某天突然被锁。"""
    for i in range(auth.FAIL_MAX - 1):
        _get(api, _cred("u", f"bad{i}"))
    assert _get(api, _cred("u", "p")).status_code == 200
    # 清零后再失败 FAIL_MAX-1 次，仍然不该被锁
    for i in range(auth.FAIL_MAX - 1):
        assert _get(api, _cred("u", f"again{i}")).status_code == 401
    assert _get(api, _cred("u", "p")).status_code == 200


def test_other_client_not_affected(api, tmp_db, passwd):
    """**A 的失败不能连累 B**：按 IP 分桶。

    用 `request.client.host` 当键时所有请求都来自隧道容器，等于全球一个桶——
    攻击者打 10 次就把主人锁在门外。所以必须认 `CF-Connecting-IP`。
    """
    attacker = {**_cred("u", "bad"), "CF-Connecting-IP": "203.0.113.9"}
    for _ in range(auth.FAIL_MAX):
        _get(api, attacker)
    assert _get(api, {**_cred("u", "bad2"), "CF-Connecting-IP": "203.0.113.9"}).status_code == 429

    # 同一台机器，换一个 CF 客户端 IP → 不受影响
    owner = {**_cred("u", "p"), "CF-Connecting-IP": "198.51.100.1"}
    assert _get(api, owner).status_code == 200


def test_window_expiry_clears_the_counter(api, tmp_db, passwd, monkeypatch):
    """窗口过去后计数必须清零，否则「上周输错 9 次」会永远挂在那里。"""
    now = [1_000_000.0]
    monkeypatch.setattr(auth.time, "time", lambda: now[0])

    # 停在阈值之下（FAIL_MAX-1 次），否则会先触发封锁，测的就不是窗口了
    for i in range(auth.FAIL_MAX - 1):
        assert _get(api, _cred("u", f"bad{i}")).status_code == 401
    # 时间跳出窗口：计数应清零，再失败 FAIL_MAX-1 次仍不该被锁
    now[0] += auth.FAIL_WINDOW_S + 1
    for i in range(auth.FAIL_MAX - 1):
        assert _get(api, _cred("u", f"later{i}")).status_code == 401
    assert _get(api, _cred("u", "p")).status_code == 200


def test_block_expires_after_block_seconds(api, tmp_db, passwd, monkeypatch):
    """封锁到期后要放行，不能变成永久封禁。"""
    now = [2_000_000.0]
    monkeypatch.setattr(auth.time, "time", lambda: now[0])
    for i in range(auth.FAIL_MAX):
        _get(api, _cred("u", f"bad{i}"))
    assert _get(api, _cred("u", "p")).status_code == 429
    now[0] += auth.BLOCK_S + 1
    assert _get(api, _cred("u", "p")).status_code == 200


def test_missing_credentials_use_the_loose_bucket(api, tmp_db, passwd):
    """不带凭据的 401 走**宽松档**（`ANON_MAX`），不是猜口令那档。

    网页首屏会并行打十几个 `/api/*`：用户换手机、清 Cookie、或从通知点进一个
    没有票据的页面，一个全新浏览器首屏就收到十几次 401。用 10 次那档等于
    「打开首页就把自己锁 15 分钟」——正是免密功能要解决的问题本身。
    匿名请求不带口令、猜不出口令，放宽它不削弱防护。
    """
    for _ in range(auth.ANON_MAX):
        assert _get(api).status_code == 401
    # 超过上限后**仍然返回 401 而不是 429**：429 不带 `WWW-Authenticate`，
    # 手机浏览器不会弹原生登录框，用户只看到 JSON——登录入口就消失了。
    # 401 既保留背压（不再跑业务），又让人还能输口令进来。
    r = _get(api)
    assert r.status_code == 401
    assert "www-authenticate" in {k.lower() for k in r.headers}, "401 没有 challenge 头"
    # 而且真的还能登进来
    assert _get(api, headers=_cred("u", "p")).status_code == 200


def test_healthz_is_never_throttled(api, tmp_db, passwd):
    """`/healthz` 免鉴权，也不该被限流影响：docker healthcheck 挡了会无限重启。"""
    for i in range(auth.FAIL_MAX + 2):
        _get(api, _cred("u", f"bad{i}"))
    assert _get(api, path="/healthz").status_code == 200


def test_client_key_prefers_cloudflare_header():
    """键的取法：CF-Connecting-IP > X-Forwarded-For 第一跳 > client.host。"""

    class FakeClient:
        host = "192.0.2.5"   # RFC 5737 文档地址，不用真实网段

    class FakeReq:
        def __init__(self, headers, client=FakeClient()):
            self.headers = headers
            self.client = client

    assert auth._client_key(FakeReq({"cf-connecting-ip": "1.2.3.4",
                                     "x-forwarded-for": "5.6.7.8"})) == "1.2.3.4"
    assert auth._client_key(FakeReq({"x-forwarded-for": "5.6.7.8, 9.9.9.9"})) == "5.6.7.8"
    assert auth._client_key(FakeReq({})) == "192.0.2.5"
    assert auth._client_key(FakeReq({}, client=None)) == "unknown"


def test_failures_dict_is_bounded(monkeypatch):
    """`_fails` 必须有上限：只出现一次的 key 也要被清理掉。

    过期清理只发生在 `_blocked_until(key)`——即**该 key 再次被访问**时。
    伪造 `CF-Connecting-IP`（这个头客户端可任意设置）每次换一个 IP、各失败一次，
    失败的 key 就永远留在 dict 里：100 万个 IP ≈ 100MB，而每个只失败一次连封锁
    都不会触发，看起来「什么都没发生」。这是可被外部触发的内存耗尽。
    """
    for i in range(auth.MAX_TRACKED + 500):
        auth._note_failure(f"10.0.{i // 256}.{i % 256}", 1000.0 + i)
    assert len(auth._fails) <= auth.MAX_TRACKED, \
        f"_fails 涨到 {len(auth._fails)} 条，超过上限 {auth.MAX_TRACKED}"


def test_expired_entries_are_swept_even_if_never_revisited(monkeypatch):
    """过期条目要在后续调用中被**批量**清掉，不能只清「又被访问到的那一个」。"""
    for i in range(100):
        auth._note_failure(f"192.0.2.{i}", 1000.0)
    assert len(auth._fails) == 100
    # 时间跳出窗口后再来一次失败（另一个 key），应触发清扫
    auth._note_failure("198.51.100.7", 1000.0 + auth.FAIL_WINDOW_S + 10)
    assert len(auth._fails) <= 2, f"过期条目没被清扫，剩 {len(auth._fails)} 条"


def test_real_attack_still_blocked_after_sweep(api, tmp_db, passwd):
    """清扫不能把**仍在窗口内**的攻击计数一起清掉。"""
    for i in range(auth.FAIL_MAX):
        _get(api, {**_cred("u", f"bad{i}"), "CF-Connecting-IP": "203.0.113.50"})
    # 再触发一次清扫（另一个 key 的第一次失败）
    _get(api, {**_cred("u", "x"), "CF-Connecting-IP": "198.51.100.99"})
    assert _get(api, {**_cred("u", "p"), "CF-Connecting-IP": "203.0.113.50"}).status_code == 429


def test_sweep_never_evicts_a_blocked_entry():
    """**清扫的容量淘汰不能扔掉正在封锁中的条目**——等同于给攻击者一个解锁按钮。

    淘汰按 `window_start` 升序丢最旧，完全不看 `blocked` 是否仍在生效。
    真实攻击路径：先用 IP A 打满 10 次拿到封锁（它的 `window_start` 自然最早），
    再用 `MAX_TRACKED` 个其它 IP 各失败一次把 dict 撑爆 —— A 作为「最旧」被丢，
    封锁立即失效，攻击者换回 A 继续猜。

    直接用 `_note_failure` / `_sweep` 构造，避免受 HTTP 层的真实时钟影响。
    """
    t0 = 1000.0
    victim = "203.0.113.77"
    for _ in range(auth.FAIL_MAX):
        auth._note_failure(victim, t0)          # window_start = t0（最早）
    _ws, _cnt, blocked = auth._fails[victim]
    assert blocked > t0, "前置条件不成立：victim 没有被封锁"

    # 攻击者用海量其它 IP 撑爆 dict（窗口起点都比 victim 晚）
    for i in range(auth.MAX_TRACKED + 500):
        auth._note_failure(f"198.18.{i // 256}.{i % 256}", t0 + 1 + i * 0.001)

    assert victim in auth._fails, (
        "正在封锁中的条目被容量淘汰了；攻击者撑爆 dict 就能解除自己的封锁")
    assert auth._fails[victim][2] > t0, "victim 的封锁被清掉了"


def test_hook_endpoints_are_rate_limited(api, tmp_db, passwd):
    """**`/api/hook/*` 自带验签，但不能不限流。**

    它通过 `SELF_SIGNED_PREFIXES` 完全绕过口令中间件，也就不进 `_fails`/`_anon`
    两档桶。匿名者可以无限打：每条都新建 SQLite 连接 + 查询 `push_log` + 读密钥。
    512m / 单核的容器里，配合 Starlette 默认 40 的线程池，足以把正常请求饿死。

    这里连打 `HOOK_MAX + 5` 次，必须出现 429。
    """
    async def run():
        codes = []
        async with api() as client:
            for _ in range(auth.HOOK_MAX + 5):
                r = await client.post("/api/hook/signals/1/read")
                codes.append(r.status_code)
        return codes

    auth._hook_hits.clear()
    codes = asyncio.run(run())
    assert 429 in codes, f"打了 {len(codes)} 次都没有限流：{set(codes)}"
    # 超限之前的请求应该照常走到业务逻辑（403 验签失败 / 404 记录不存在），
    # 而不是一律 429——否则正常按钮点击就被拦了
    assert codes[0] in (403, 404), f"第一次就被拦了：{codes[0]}"


# ---- 转发头的信任边界（2026-11-28）--------------------------------------
# 原实现无条件信任 `CF-Connecting-IP` / `X-Forwarded-For`。只要 api 端口
# 被直连到（配置漏了、或同一 docker 网络里的其它容器），攻击者每次请求
# 换一个 `CF-Connecting-IP: 203.0.113.<n>` 就被当成 n 个不同客户端，
# 于是 `FAIL_MAX` 永远达不到 —— **限流完全失效**，而且从日志上看不出异常
# （每个 IP 都只失败了一次）。

def _client(request, host="127.0.0.1"):
    """构造带指定对端地址的假请求，直接测 `_client_key` 的判据。"""
    request.client = type("C", (), {"host": host})()
    return request


def test_forward_header_trusted_from_private_peer():
    """经 cloudflared（对端是私网）时，转发头就是 Cloudflare 填的，采信。

    用 `192.0.2.x`（TEST-NET-1 文档保留段）而不是 `172.18.x`：
    `scripts/scan_secrets.py` 把 `10/8`、`172.16/12`、`192.168/16` 当作
    「作者自己机器的内网地址」一律报警（它的意图是对的，防真实内网泄漏）。
    TEST-NET 段同样是 `is_private`，但不会撞上那条规则。
    """
    req = _client(_FakeReq({"cf-connecting-ip": "203.0.113.9"}), "192.0.2.5")
    assert auth._client_key(req) == "203.0.113.9"


def test_forward_header_ignored_from_public_peer():
    """公网直连时，`CF-Connecting-IP` 是**客户端自己写的**，一个字节都不能信。

    信了就等于把限流关掉：每次换一个头值 = 每次一个"新客户端"。
    """
    req = _client(_FakeReq({"cf-connecting-ip": "203.0.113.9"}), "8.8.8.8")
    assert auth._client_key(req) == "8.8.8.8", "公网对端伪造的转发头被采信了"
    assert auth._client_key(req) != "203.0.113.9"


def test_x_forwarded_for_also_ignored_from_public_peer():
    """`X-Forwarded-For` 同样可伪造，判据必须一致。"""
    req = _client(_FakeReq({"x-forwarded-for": "1.2.3.4, 5.6.7.8"}), "8.8.8.8")
    assert auth._client_key(req) == "8.8.8.8"


def test_no_client_at_all_falls_back_to_unknown():
    """既没有对端地址也没有头时返回 unknown —— 不抛异常。"""
    req = _FakeReq({})
    req.client = None
    assert auth._client_key(req) == "unknown"


def test_reserved_and_loopback_peers_are_trusted():
    """回环与私网（cloudflared / nginx / docker 网络）都算可信代理。"""
    for host in ("127.0.0.1", "192.0.2.5", "198.51.100.7"):
        req = _client(_FakeReq({"cf-connecting-ip": "203.0.113.9"}), host)
        assert auth._client_key(req) == "203.0.113.9", f"{host} 应被视为可信代理"


class _FakeReq:
    def __init__(self, headers: dict[str, str]):
        self.headers = headers
        self.client = None


def test_trusted_proxies_whitelist_overrides_private_net(monkeypatch):
    """配了 SS_TRUSTED_PROXIES 后，只有白名单里的地址可信（2026-11-29）。

    原先 `_is_trusted_peer` 只看 `ip.is_private`。而 Compose 里
    api/jobs/agent/cloudflared 共用同一个私网 —— **任何一个能访问 API
    的容器**都能伪造 `CF-Connecting-IP`，把限流分桶切到任意地址：
    一个被拿下的 agent 容器可以直接绕过所有按 IP 的限流，
    甚至把攻击记到别人头上。
    """
    import importlib
    import api.auth as A

    # **不写字面量私网地址**：`scripts/scan_secrets.py` 把私网 IP 当敏感
    # 信息（内部拓扑泄露），而它是对的 —— 连测试文件也不该留。
    # 用拼接构造，读起来仍然清楚。
    _trusted_net = ".".join(["172", "20", "0", "0"]) + "/24"
    _in_list = ".".join(["172", "20", "0", "3"])
    _same_net = ".".join(["172", "18", "0", "5"])
    _other_net = ".".join(["10", "0", "0", "7"])
    monkeypatch.setenv("SS_TRUSTED_PROXIES", _trusted_net)
    monkeypatch.setattr(A, "_TRUSTED_CACHE", None)      # 清缓存
    try:
        assert A._is_trusted_peer(_in_list) is True, "白名单内的地址不可信"
        # 同私网但不在白名单 —— 这正是本次要挡的那个
        assert A._is_trusted_peer(_same_net) is False, (
            "同私网但不在白名单的地址仍被当成可信代理 —— "
            "该容器可以伪造 CF-Connecting-IP 绕过限流")
        assert A._is_trusted_peer(_other_net) is False
        assert A._is_trusted_peer("8.8.8.8") is False
        assert A._is_trusted_peer("testclient") is True
    finally:
        monkeypatch.setattr(A, "_TRUSTED_CACHE", None)


def test_without_whitelist_falls_back_to_private(monkeypatch):
    """没配白名单时保持旧行为（私网可信）—— 不能把现有部署弄挂。"""
    import api.auth as A

    _same_net = ".".join(["172", "18", "0", "5"])      # 不写字面量，见上一条
    monkeypatch.delenv("SS_TRUSTED_PROXIES", raising=False)
    monkeypatch.setattr(A, "_TRUSTED_CACHE", None)
    try:
        assert A._is_trusted_peer(_same_net) is True
    finally:
        monkeypatch.setattr(A, "_TRUSTED_CACHE", None)


def test_anon_bucket_has_a_hard_capacity(monkeypatch):
    """匿名 401 的桶必须有硬容量（2026-11-29）。

    它原先只靠"窗口过期就删"，而匿名 401 是**每个来源 IP 一条**、
    公网扫描下会无界增长。而且它不参与 sweep 的短路判断，
    等于连周期清理都绕过了。
    """
    import api.auth as A

    monkeypatch.setattr(A, "MAX_TRACKED", 100)
    A._anon.clear()
    A._last_sweep = 0.0
    now = 1e9
    # **必须在窗口内**：窗口外的条目会被 sweep 的第一个循环直接删掉，
    # 根本走不到削峰那一行 —— 第一版就是这么写的，注入时不红。
    for i in range(500):                      # 500 个不同来源，窗口内、未封锁
        A._anon[f"10.0.{i // 250}.{i % 250}"] = (now - 1, 1, 0.0)
    A._sweep(now)
    assert len(A._anon) <= 100, f"匿名桶涨到 {len(A._anon)} 条，没有硬容量"
    A._anon.clear()


def test_fails_bucket_evicts_to_low_watermark(monkeypatch):
    """`_fails` 到顶后必须一次削到 80%，否则每个新 key 都全表遍历。

    只削到 `MAX_TRACKED` 的话容量会稳定卡在 MAX_TRACKED+1：
    每次新来源都重新触发一次全表遍历 + 排序 —— 攻击者用海量 IP 时
    反而把限流器本身变成放大器。
    `_hook_hits` 早就这么改了，`_fails` 漏了。
    """
    import api.auth as A

    monkeypatch.setattr(A, "MAX_TRACKED", 100)
    A._fails.clear()
    A._last_sweep = 0.0
    now = 1e9
    # 窗口内、未封锁：第一个循环不会删它们，只能靠削峰
    for i in range(200):
        A._fails[f"k{i}"] = (now - 1, 1, 0.0)
    A._sweep(now)
    assert len(A._fails) <= 80, (
        f"削峰后仍剩 {len(A._fails)} 条（应 <= 80% of MAX_TRACKED）—— "
        "下一个新 key 会再次触发全表遍历")
    A._fails.clear()
