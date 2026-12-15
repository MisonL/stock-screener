"""`scripts/init_site.sh` 必须幂等，且不能覆盖用户已经填好的密钥。

2026-12-15：新用户要在宿主机手工建五个目录、touch 六个文件、chmod 六个文件；
少建任何一个，Docker 会建同名**空目录**顶替单文件 bind mount，容器里直接 EISDIR，
而报错只在容器日志里。脚本把这一步收成一条命令，但代价是它必须足够小心：
第二次运行（升级、补文件）不能把 `SS_WEB_PASS` 或 refresh_token 清成空文件。
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "init_site.sh"


def _run(home: Path, site: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, SS_HOME=str(home), SS_SITE_DIR=str(site))
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)


def test_creates_everything_the_compose_file_mounts(tmp_path):
    home = tmp_path / "cfg"
    site = tmp_path / "site"
    (site / "deploy" / "cf").mkdir(parents=True)
    (site / "deploy" / "cf" / "config.yml.example").write_text("tunnel: x\n")

    r = _run(home, site)
    assert r.returncode == 0, r.stderr

    for d in (home, home / "state", site / "data", site / "data" / "logs",
              site / "ntfy" / "cache", site / "ntfy" / "auth", site / "cf"):
        assert d.is_dir(), f"{d} 没建出来"
    for f in (home / "llm.env", home / "notify.env", home / "web.env",
              home / "state" / "westock.env", home / "wb_client.json",
              home / "wb_session.json"):
        assert f.is_file(), f"{f} 没建出来（compose 的 env_file/bind mount 会因此失败）"

    # 隧道配置从示例复制，且不会覆盖已有的
    assert (site / "cf" / "config.yml").read_text() == "tunnel: x\n"


def test_secrets_are_owner_only(tmp_path):
    home, site = tmp_path / "cfg", tmp_path / "site"
    _run(home, site)
    for f in (home / "llm.env", home / "web.env", home / "state" / "westock.env",
              home / "wb_client.json", home / "wb_session.json"):
        mode = stat.S_IMODE(f.stat().st_mode)
        assert mode == 0o600, f"{f} 权限是 {oct(mode)}，凭据文件必须 600"
    for d in (home, home / "state"):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, f"{d} 应该是 700"


def test_rerun_keeps_filled_secrets(tmp_path):
    """第二次运行（升级/补文件）不能把已填的密钥清空——那会让站点静默失去口令。"""
    home, site = tmp_path / "cfg", tmp_path / "site"
    _run(home, site)
    (home / "web.env").write_text("SS_WEB_PASS=s3cret\n")
    (home / "wb_session.json").write_text('{"refresh_token": "t"}')

    r = _run(home, site)
    assert r.returncode == 0, r.stderr
    assert (home / "web.env").read_text() == "SS_WEB_PASS=s3cret\n"
    assert (home / "wb_session.json").read_text() == '{"refresh_token": "t"}'


def test_does_not_clobber_existing_tunnel_config(tmp_path):
    home, site = tmp_path / "cfg", tmp_path / "site"
    (site / "deploy" / "cf").mkdir(parents=True)
    (site / "deploy" / "cf" / "config.yml.example").write_text("tunnel: example\n")
    (site / "cf").mkdir(parents=True)
    (site / "cf" / "config.yml").write_text("tunnel: real-uuid\n")

    _run(home, site)
    assert (site / "cf" / "config.yml").read_text() == "tunnel: real-uuid\n"


def test_refuses_to_run_when_a_path_is_a_directory(tmp_path):
    """Docker 用空目录顶替缺失的单文件——遇到这种现场必须停下来说清楚，不能继续。"""
    home, site = tmp_path / "cfg", tmp_path / "site"
    (home / "web.env").mkdir(parents=True)

    r = _run(home, site)
    assert r.returncode != 0, "路径是目录时必须失败，否则容器里仍然 EISDIR"
    assert "rm -rf" in r.stderr, f"没说清楚怎么处理：{r.stderr}"