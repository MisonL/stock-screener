"""SPA 静态资源的路径边界必须按分量判（v0.2.208 审查发现）。

原来的 `str(asset).startswith(str(dist))` 会把**同级目录**也当静态根：
`web/dist2/x`、`web/dist-backup/x` 都能通过。只要有人在 `web/` 下留个
`dist-*` 备份，它就能被当静态资源读出去。
"""

from pathlib import Path


def test_is_relative_to_rejects_sibling_directories(tmp_path):
    root = (tmp_path / "dist").resolve()
    root.mkdir()
    sibling = (tmp_path / "dist-backup").resolve()
    sibling.mkdir()
    (sibling / "secret.txt").write_text("不该被读出去", encoding="utf-8")

    asset = (sibling / "secret.txt").resolve()
    # 旧判据（字符串前缀）会**误判为真**，这正是缺陷本身
    assert str(asset).startswith(str(root)), "旧判据在这里确实会放行"
    # 新判据（路径分量）必须拒绝
    assert not asset.is_relative_to(root)


def test_is_relative_to_accepts_real_assets(tmp_path):
    root = (tmp_path / "dist").resolve()
    (root / "assets").mkdir(parents=True)
    f = (root / "assets" / "app.js").resolve()
    f.write_text("console.log(1)", encoding="utf-8")
    assert f.is_relative_to(root)


def test_dotdot_cannot_escape_after_resolve(tmp_path):
    root = (tmp_path / "dist").resolve()
    root.mkdir()
    outside = (tmp_path / "outside.txt")
    outside.write_text("x", encoding="utf-8")
    asset = (root / "../outside.txt").resolve()
    assert not asset.is_relative_to(root), "resolve 之后越界仍被判成根内"
