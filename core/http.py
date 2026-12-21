"""串行限速的上游 HTTP 客户端。

三条硬约束（§6.1.1、§6.2、§6.3）：

1. **相邻请求 ≥ 300ms、禁止并发**：`jobs` 进程只构造一个 `Http`，所有循环共用它。
   「串行」不是靠调用方自觉，而是靠这里的 `RateLimiter` 按主机族节流。
2. **绕过代理**：`trust_env=False`，永远不读 `HTTPS_PROXY`（VM 的全局代理指向台北）。
3. **固定浏览器 UA**：`python-httpx/x.y` 会被上游直接挡掉。

`get()` 的 `scope` 是必填参数（`pool/sector/market/eod/auction/members/backfill`）：
`jobs`/`backfill` 用它把每次请求写进 `upstream_calls`，而 `/api/status` 与验收的
「合计 ≤ 3000」按这个枚举统计——忘记传就得报错，不能静默落进一个没人统计的桶。

计数在 `finally` 里做：**失败的请求同样消耗上游配额**，只在成功路径计数会系统性
低估预算（回填的失败重试尤其明显）。
"""
from __future__ import annotations

import ipaddress
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlparse

import httpx

# 固定浏览器 UA（§6.3 要求必填）。调用方可以覆盖，但不能清空。
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 已废弃/会触发 WAF 的域名：请求根本不该发出去（§6.1.1）。
FORBIDDEN_HOSTS = frozenset({"web.ifzq.gtimg.cn"})

# WAF 拦截页的少量特征串。宁可少判：误判会把一次正常响应当故障。
_WAF_MARKERS = ("web应用防火墙", "访问被拦截", "请求被拦截", "blocked by waf")

_BLOCKED_STATUS = (403, 501)


class ForbiddenHost(Exception):
    """目标域名在禁用清单里（例如 `web.ifzq.gtimg.cn`）。"""


class UpstreamBlocked(Exception):
    """上游返回 403/501，或返回了 WAF 拦截页。"""


class UpstreamTimeout(Exception):
    """连接或读取超时。"""


class UpstreamError(Exception):
    """其它传输层/解析前的错误。"""


# ---- DNS 固定（IP 直连）--------------------------------------------------
#
# 上游的域名解析是**每个请求一次**：库里一算就是池子 3–5s、全市场 30s，
# 一天几万次 `getaddrinfo`。容器的 DNS 是 Docker 内嵌的 127.0.0.11，
# 它本身会抖动——生产 11-23/11-24 就有 28 条推送失败，错误是
# `[Errno -3] Temporary failure in name resolution`。
#
# 做法：**把一个域名钉到具体 IP**，连接时只换 IP、不换域名，于是
# TLS 的 SNI 与证书校验完全不变（`connect_tcp` 与 `start_tls` 的
# `server_hostname` 是两条独立参数）。挂了就换下一个 IP，全部换完再重新解析。
#
# **不钉单标签主机名**（`ntfy`、`api` 这种 docker compose 服务名）：
# 容器重建后 IP 必然变，钉住只会把自己锁死。

#: 钉住的有效期。太长会在 CDN 换 IP 后连不上，太短就失去意义。
DNS_PIN_TTL_S = 600.0
#: 每个域名最多同时保留几个候选 IP（轮流用）。
DNS_PIN_MAX_IPS = 2


def _pinnable(host: str) -> bool:
    """要不要给这个域名做 IP 固定。

    只钉**公网多标签域名**：`qt.gtimg.cn`、`hq.sinajs.cn` 这类。
    `ntfy` / `api` 这种 compose 服务名单标签，容器重建即换 IP，钉住必坏。
    IP 字面量本来就不需要解析，也跳过。
    """
    if not host or "." not in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False                       # 已经是 IP，没什么可钉
    except ValueError:
        return True


class DnsPin:
    """域名 → IP 的固定与轮换。

    **解析失败时保留旧结果**（这是它最大的价值）：Docker 内嵌 DNS 抖动时，
    只要之前解析成功过一次，后续请求仍然能连上，而不是整条链路一起失败。
    """

    def __init__(self, ttl_s: float = DNS_PIN_TTL_S, max_ips: int = DNS_PIN_MAX_IPS):
        self._lock = threading.Lock()
        self._ttl_s = ttl_s
        self._max_ips = max(1, int(max_ips))
        self._pins: dict[str, list[str]] = {}
        self._at: dict[str, float] = {}
        self._idx: dict[str, int] = {}

    def current(self, host: str) -> str | None:
        """当前该用哪个 IP；没有可用的返回 None（调用方回落到系统解析）。"""
        with self._lock:
            ips = self._pins.get(host)
            if not ips:
                return None
            if time.monotonic() - self._at.get(host, 0.0) > self._ttl_s:
                # 过期了不立刻丢弃：先当作可用，让 `ensure()` 去刷新。
                # 直接丢会让一次刷新失败就断掉整条链路。
                pass
            return ips[self._idx.get(host, 0) % len(ips)]

    def ensure(self, host: str) -> str | None:
        """保证有可用 IP：没有或已过期就重新解析。"""
        with self._lock:
            fresh = (self._pins.get(host)
                     and time.monotonic() - self._at.get(host, 0.0) <= self._ttl_s)
        if fresh:
            return self.current(host)
        return self.resolve(host)

    def resolve(self, host: str) -> str | None:
        """（重新）解析并把前 N 个 IP 钉住。**失败时保留旧结果**。"""
        try:
            infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        except OSError:
            # DNS 抖动：沿用上一次成功的 IP，这正是要抗的场景
            return self.current(host)
        ips: list[str] = []
        for info in infos:
            ip = info[4][0]
            if ip and ip not in ips:
                ips.append(ip)
        if not ips:
            return self.current(host)
        with self._lock:
            self._pins[host] = ips[: self._max_ips]
            self._at[host] = time.monotonic()
            self._idx[host] = 0
        return self._pins[host][0]

    def rotate(self, host: str) -> str | None:
        """换到下一个 IP；只有一个候选时返回 None（调用方去重新解析）。"""
        with self._lock:
            ips = self._pins.get(host) or []
            if len(ips) < 2:
                return None
            nxt = (self._idx.get(host, 0) + 1) % len(ips)
            self._idx[host] = nxt
            return ips[nxt]

    def pinned_hosts(self) -> dict[str, list[str]]:
        """当前钉住的结果（诊断/测试用）。"""
        with self._lock:
            return {h: list(v) for h, v in self._pins.items()}


def _make_pinned_backend(pin: DnsPin, inner):
    """把一个 `SyncBackend` 包成"连接时换 IP、握手仍用域名"的版本。

    httpcore 的 `connect_tcp(host, ...)` 与 `start_tls(..., server_hostname)` 是两个
    独立调用：前者决定 TCP 连到哪，后者决定 SNI 与证书校验用哪个名字。
    所以只改 `connect_tcp` 的 host **不会**破坏 TLS——这一点已用真实请求验证过。
    """
    try:
        from httpcore._backends.sync import SyncBackend
    except Exception:                                  # noqa: BLE001 —— 版本不符就不钉
        return inner

    class _PinnedSyncBackend(SyncBackend):
        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            if _pinnable(host):
                ip = pin.ensure(host)
                if ip:
                    return inner.connect_tcp(ip, port, timeout, local_address, socket_options)
            return inner.connect_tcp(host, port, timeout, local_address, socket_options)

    return _PinnedSyncBackend()


class RateLimiter:
    """串行限速器：保证同一家族相邻两次 `acquire()` 间隔 ≥ `min_interval_s`。

    `mono` / `sleep` 可注入（测试用假时钟，不真的睡）。
    """

    def __init__(
        self,
        min_interval_s: float,
        mono: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.min_interval_s = min_interval_s
        self.mono = mono
        self._sleep = sleep
        self._last: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            now = self.mono()
            if self._last is not None:
                wait = self.min_interval_s - (now - self._last)
                if wait > 0:
                    # 多睡 1µs：浮点累加会让「刚好 0.3」算成 0.29999999999999993，
                    # 下游的 ≥0.3 断言与上游的节流口径都按「不少于」理解。
                    self._sleep(wait + 1e-6)
            self._last = self.mono()


#: `strategy.direct_connection` 的进程内缓存。`Http` 每次构造都要用它，
#: 但 YAML 不会在运行期变，所以读一次就够（避免每建 client 都 load_config）。
_DIRECT_CACHE: bool | None = None


def direct_http() -> bool:
    """公开别名：`strategy.direct_connection`（§6.2 的"容器不走代理"开关）。

    四个出口（行情 Http、LLM、推送 ntfy、MCP westock）都读它。
    **只接一处是半接线**：配置说"走代理"却只有行情层听，
    LLM 仍直连——那比完全没有这个开关更误导（第七轮评审 S6）。
    """
    return _direct()


def _direct() -> bool:
    """`strategy.direct_connection` 是否为真（默认 True = 直连不走代理）。

    **v0.2.105 之前这个键全仓零读取**，`trust_env` 是写死的 `False`——
    改 YAML 完全无效。出代理事故时排查方向会被带偏（本项目专门有 §6.2）。
    """
    global _DIRECT_CACHE
    if _DIRECT_CACHE is None:
        try:
            from core.config import load_config
            _DIRECT_CACHE = bool(load_config().strategy.direct_connection)
        except Exception:                              # noqa: BLE001
            _DIRECT_CACHE = True                       # 安全侧：直连
    return _DIRECT_CACHE


@dataclass
class HttpCall:
    """一次上游请求的记录（测试用它算间隔、断言 Referer 与 scope）。"""

    url: str
    family: str
    scope: str
    ts_mono: float
    headers: dict = field(default_factory=dict)

    @property
    def ts(self) -> float:
        """兼容 `calls[-1].ts` 的读法；口径是单调时钟秒。"""
        return self.ts_mono


def _family_of(host: str) -> str:
    if host.endswith("gtimg.cn") or host.endswith("qq.com"):
        return "tencent"
    # **`quotes.sina.cn` 必须算进 sina 族**（v0.2.177，审查发现）：新浪日线的
    # `CN_MarketDataService.getKLineData` 就挂在这个域名上，而它既不是
    # `.sina.com.cn` 也不是 `.sinajs.cn` → family 变成裸主机名 →
    # `self._limiters.get(family)` 返回 None → **整段限速被跳过**。
    # 而 EOD 缺口补拉是在循环里逐只调 kline 的，主源变慢时全部落到这里。
    if host.endswith("sina.com.cn") or host.endswith("sinajs.cn") or host.endswith("sina.cn"):
        return "sina"
    return host


def _looks_like_waf(text: str) -> bool:
    # 去掉空白再比：拦截页里的「Web 应用防火墙」常带空格或换行。
    normalized = "".join(text.lower().split())
    return any(marker in normalized for marker in _WAF_MARKERS)


class Http:
    """所有上游请求的唯一出口。"""

    def __init__(
        self,
        limiters: dict[str, RateLimiter],
        timeout_s: float = 10,
        transport: httpx.BaseTransport | None = None,
        ua: str = BROWSER_UA,
        on_request: Callable[[str], None] | None = None,
    ):
        self._MAX_CALLS = 5000
        self._limiters = limiters
        self._on_request = on_request
        # **只保留最近 `_MAX_CALLS` 条**（v0.2.170）：这个列表是给测试断言间隔
        # 用的（`gaps()` / `call_count_for`），生产里没人读，却对**每一次**上游请求
        # 都 append 一份完整 URL 和 headers 副本。jobs 容器是长期驻留的：
        # 池内 3–5s、板块 15s、全市场 30s，一天就是几万条，跑到下次部署前
        # 能攒到几十万条、几十 MB，且永不回收。
        self.calls: list[HttpCall] = []
        # **DNS 固定**（v0.2.185）：把上游域名钉到具体 IP，连接时只换 IP、
        # 不换域名（TLS 的 SNI 与证书校验不受影响）。收益有三：
        # ① 不再每个请求都 `getaddrinfo`（一天几万次，Docker 内嵌 DNS 会抖）；
        # ② DNS 短暂失败时沿用上次成功的 IP，整条链路不至于一起断
        #    （生产 11-23/11-24 那 28 条推送失败就是 `[Errno -3] name resolution`）；
        # ③ 命中固定边缘节点，避免每次被调度到不同 CDN 节点触发风控。
        self.pin = DnsPin()
        self.client = httpx.Client(
            # §6.2：永不读代理环境变量。**值来自 `strategy.direct_connection`**
            # （v0.2.105 接线）— 此前这个键全仓零读取，这里是字面量 `False`，
            # 改 YAML 完全无效，出代理事故时排查方向会被带偏。
            # 缺配置时仍默认 `trust_env=False`（安全侧）。
            trust_env=not _direct(),
            timeout=timeout_s,
            transport=transport,
            headers={"User-Agent": ua},
        )
        self._install_pin()

    def _install_pin(self) -> None:
        """把固定 IP 的后端装到现有连接池上。

        **失败必须静默降级**：httpcore 的内部结构不是公开 API，版本一变就可能
        没有 `_pool`/`_network_backend`。装不上就退回系统解析——功能少一点，
        但绝不能因为一个优化让整个采集瘫掉。
        """
        try:
            pool = getattr(self.client, "_transport", None)
            pool = getattr(pool, "_pool", None)
            backend = getattr(pool, "_network_backend", None)
            if backend is None:
                return
            if type(backend).__name__ == "_PinnedSyncBackend":
                return
            pool._network_backend = _make_pinned_backend(self.pin, backend)
        except Exception:                              # noqa: BLE001 —— 优化失败不影响主流程
            return

    def _rotate_and_retry(self, url: str, headers: dict | None):
        """连接类失败后换一个钉住的 IP 再试一次。

        `挂了就换`：候选 IP 只有一个时返回 None，交给上层报错——反复重试
        同一个 IP 只会把一次失败拖成两次超时。
        """
        host = urlparse(url).hostname or ""
        if not _pinnable(host):
            return None
        nxt = self.pin.rotate(host)
        if nxt is None:
            nxt = self.pin.resolve(host)          # 候选用完了，重新解析一次
            if nxt is None:
                return None
        try:
            return self.client.get(url, headers=headers)
        except httpx.HTTPError:
            return None

    def get(self, url: str, headers: dict | None = None, encoding: str = "utf-8", scope: str | None = None) -> str:
        host = urlparse(url).hostname or ""
        if host in FORBIDDEN_HOSTS:
            raise ForbiddenHost(f"禁用域名，请求不该发出: {url}")
        if scope is None:
            # 签名上留 None 默认值只为让上面的禁用域名检查先报错；实际调用必须传。
            raise TypeError("Http.get() 缺必填参数 scope（pool/sector/market/eod/auction/members/backfill）")

        family = _family_of(host)
        limiter = self._limiters.get(family)
        try:
            if limiter is not None:
                limiter.acquire()
            ts_mono = limiter.mono() if limiter is not None else time.monotonic()
            self.calls.append(
                HttpCall(url=url, family=family, scope=scope, ts_mono=ts_mono, headers=dict(headers or {}))
            )
            if len(self.calls) > self._MAX_CALLS:
                # 一次砍掉 20%：避免每 append 一次就 memmove 整个列表
                del self.calls[: self._MAX_CALLS // 5]
            try:
                resp = self.client.get(url, headers=headers)
            except httpx.TimeoutException as exc:
                # **超时不换 IP**：超时多半是上游慢或本机出口拥塞，换节点只会
                # 把一次 10 秒的等待变成 20 秒，还会多打一次上游。
                raise UpstreamTimeout(f"上游超时: {url}") from exc
            except httpx.HTTPError as exc:
                # 连接类失败（DNS 失败/连接被拒/TLS 中断）才换 IP 重试：
                # 这类错误换一个边缘节点往往立刻就通。
                retry = self._rotate_and_retry(url, headers)
                if retry is None:
                    raise UpstreamError(f"上游请求失败: {url}: {exc}") from exc
                resp = retry

            if resp.status_code in _BLOCKED_STATUS:
                raise UpstreamBlocked(f"上游拒绝服务（{resp.status_code}）: {url}")
            text = resp.content.decode(encoding, errors="replace")
            if _looks_like_waf(text):
                raise UpstreamBlocked(f"上游返回 WAF 拦截页: {url}")
            return text
        finally:
            if self._on_request is not None:
                self._on_request(scope)

    def gaps(self, family: str) -> list[float]:
        """同一主机族相邻两次请求的时间差（测试断言没有 < 300ms 的间隔）。"""
        stamps = [c.ts_mono for c in self.calls if c.family == family]
        return [b - a for a, b in zip(stamps, stamps[1:])]
