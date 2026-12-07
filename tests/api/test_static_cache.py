"""静态资源的缓存策略（v0.2.216）。

原来 `FileResponse` 完全不带 `Cache-Control`：
- 文件名带内容哈希的 `assets/index-<hash>.js` 每次都要重新校验（可永久缓存）；
- 更糟的是 `index.html` 会被浏览器**启发式**缓存——发版后旧 HTML 指向已被
  删除的 JS，页面白屏，直到用户手动硬刷新。

这里用临时 dist 目录验证三种响应各自拿到什么头（dev 镜像里没有 web/dist，
所以自己造；`_dist` 是相对路径，按请求时的 cwd 解析）。
"""

import asyncio
from pathlib import Path

import pytest


def _make_dist(tmp: Path) -> None:
    (tmp / "web" / "dist" / "assets").mkdir(parents=True)
    (tmp / "web" / "dist" / "assets" / "index-abc123.js").write_text("console.log(1)", "utf-8")
    (tmp / "web" / "dist" / "index.html").write_text("<html></html>", "utf-8")


async def _get(api, path):
    async with api() as client:
        return await client.get(path)


def test_hashed_asset_is_cached_forever(api, monkeypatch, tmp_path):
    """带哈希的构建产物：一年 + immutable，发版换名字自然失效。"""
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")
    _make_dist(tmp_path)
    monkeypatch.chdir(tmp_path)
    resp = asyncio.run(_get(api, "/assets/index-abc123.js"))
    assert resp.status_code == 200
    cc = resp.headers.get("cache-control", "")
    assert "immutable" in cc, f"哈希资源没拿到 immutable：{cc!r}"
    assert "max-age=31536000" in cc


def test_spa_shell_must_revalidate(api, monkeypatch, tmp_path):
    """SPA 壳必须每次校验，否则发版后旧 HTML 指向已删除的 JS → 白屏。"""
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")
    _make_dist(tmp_path)
    monkeypatch.chdir(tmp_path)
    for path in ("/", "/signals"):
        resp = asyncio.run(_get(api, path))
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-cache", (
            f"{path} 的 Cache-Control 是 {resp.headers.get('cache-control')!r}，"
            "浏览器会启发式缓存旧的 index.html")


def test_non_hashed_static_is_not_cached_forever(api, monkeypatch, tmp_path):
    """`assets/` 之外的文件名不带哈希（favicon 之类），不能永久缓存。"""
    monkeypatch.setenv("SS_TRUST_LOOPBACK", "1")
    _make_dist(tmp_path)
    (tmp_path / "web" / "dist" / "favicon.ico").write_bytes(b"icon")
    monkeypatch.chdir(tmp_path)
    resp = asyncio.run(_get(api, "/favicon.ico"))
    assert resp.status_code == 200
    assert "immutable" not in resp.headers.get("cache-control", "")
