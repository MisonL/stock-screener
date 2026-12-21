"""**域名钉到固定 IP**（v0.2.185）。

动机来自运维同事的现场经验：直接访问域名容易被风控、DNS 还会抖，
所以把一个边缘 IP 定死、挂了再换。这里在容器内实现同样的效果
（不改 /etc/hosts，符合本项目的容器化定位）。

关键点：**只换 TCP 连到哪，不换 TLS 用哪个名字**。httpcore 的
`connect_tcp(host)` 与 `start_tls(server_hostname)` 是两个独立参数，
所以固定 IP 不会破坏 SNI 与证书校验——这一点用真实上游请求验证过。
"""

import socket

import pytest

from core.http import DnsPin, _pinnable


def test_public_domains_are_pinnable():
    for host in ("qt.gtimg.cn", "hq.sinajs.cn", "quotes.sina.cn"):
        assert _pinnable(host) is True


def test_compose_service_names_are_not_pinned():
    """**单标签主机名绝不能钉**：容器重建后 IP 必变，钉住会把自己锁死。"""
    for host in ("ntfy", "api", "jobs", "agent", "cloudflared"):
        assert _pinnable(host) is False


def test_ip_literals_are_not_pinned():
    # 用 RFC 5737 的文档保留地址，不要写真实的内网/生产 IP——
    # 仓库有密文扫描（`test_scan_secrets`），写真实地址会被正确拦下。
    for host in ("127.0.0.1", "192.0.2.10", "::1"):
        assert _pinnable(host) is False


def test_resolve_caches_and_reuses(monkeypatch):
    """解析一次之后不再打 `getaddrinfo`。"""
    calls = []

    def fake_gai(host, port, **kw):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
    pin = DnsPin(ttl_s=600)
    assert pin.ensure("qt.gtimg.cn") == "1.2.3.4"
    assert pin.ensure("qt.gtimg.cn") == "1.2.3.4"
    assert pin.ensure("qt.gtimg.cn") == "1.2.3.4"
    assert calls == ["qt.gtimg.cn"], f"重复解析了：{calls}"


def test_dns_failure_keeps_the_previous_ip(monkeypatch):
    """**DNS 抖动时沿用上次成功的 IP** —— 这正是它最大的价值。

    生产 11-23/11-24 的 28 条推送失败就是 `[Errno -3] name resolution`：
    解析一失败，整条链路就断。
    """
    state = {"fail": False}

    def fake_gai(host, port, **kw):
        if state["fail"]:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("9.9.9.9", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
    pin = DnsPin(ttl_s=0)                       # 立刻过期，强制走 resolve
    assert pin.resolve("qt.gtimg.cn") == "9.9.9.9"

    state["fail"] = True
    assert pin.resolve("qt.gtimg.cn") == "9.9.9.9", "DNS 失败后丢了已钉住的 IP"
    assert pin.current("qt.gtimg.cn") == "9.9.9.9"


def test_rotate_cycles_through_candidates(monkeypatch):
    def fake_gai(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ("1.1.1.1", "2.2.2.2")]

    monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
    pin = DnsPin(ttl_s=600, max_ips=2)
    assert pin.ensure("qt.gtimg.cn") == "1.1.1.1"
    assert pin.rotate("qt.gtimg.cn") == "2.2.2.2"
    assert pin.rotate("qt.gtimg.cn") == "1.1.1.1"


def test_rotate_returns_none_with_single_candidate(monkeypatch):
    """只有一个 IP 时返回 None：上层据此报错，而不是原地空转。"""
    def fake_gai(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
    pin = DnsPin(ttl_s=600)
    pin.ensure("qt.gtimg.cn")
    assert pin.rotate("qt.gtimg.cn") is None


def test_pin_install_degrades_silently():
    """装不上就退回系统解析：优化失败绝不能拖垮采集。"""
    from core.http import Http, RateLimiter

    h = Http({"tencent": RateLimiter(0.0)})
    # 故意把连接池打断，`_install_pin` 必须吞掉异常
    h.client._transport._pool._network_backend = None
    h._install_pin()                            # 不抛异常即通过
    assert h.pin.pinned_hosts() == {}
