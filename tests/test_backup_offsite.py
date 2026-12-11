"""`scripts/backup_offsite.py` 的守卫。

异地备份的每一次删除都发生在**别人的机器上**，所以这里钉的不是"能跑"，
而是三件事：
  1. 目的地只认绝对路径，没配就明确失败（不静默成功）；
  2. 半截文件绝不会以正式名字存在（先写 `.offsite-tmp`，sha256 对上才改名）；
  3. 清理只按 `market-YYYYMMDD.db` 整名匹配、只保留最新 N 份，
     目标目录里别的文件一个都不许动。
"""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import backup_offsite as off  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """用例不受本机环境变量影响。"""
    monkeypatch.delenv("SS_OFFSITE_DEST", raising=False)
    monkeypatch.delenv("SS_OFFSITE_KEEP", raising=False)


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# 目的地解析与保留策略（纯函数）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("dest,host,path", [
    ("/mnt/usb/backups", None, "/mnt/usb/backups"),
    ("qdm@backup-host:/srv/stock-backups", "qdm@backup-host", "/srv/stock-backups"),
    ("backup-host:/srv/x", "backup-host", "/srv/x"),
])
def test_parse_dest_accepts_absolute_paths(dest, host, path):
    assert off.parse_dest(dest) == (host, path)


@pytest.mark.parametrize("dest", ["", "   ", "relative/dir", "host:rel/path", ":path"])
def test_parse_dest_rejects_relative_or_empty(dest):
    with pytest.raises(off.OffsiteError) as ei:
        off.parse_dest(dest)
    assert ei.value.code == 3


def test_unconfigured_dest_fails_loudly_not_silently(tmp_path, capsys):
    """忘了配目标必须看得见：退出 3，且点名环境变量。"""
    assert off.main(["--data-dir", str(tmp_path)]) == 3
    err = capsys.readouterr().err
    assert "SS_OFFSITE_DEST" in err and "--dest" in err


def test_plan_prune_keeps_newest_and_ignores_foreign_names():
    names = ["market-20261201.db", "market-20261202.db", "market-20261203.db",
             "market-20261204.db", ".market-20261204.db.offsite-tmp",
             "market-20261204.db-shm", "market.db.pre-upgrade", "notes.txt"]
    # 4 份正式备份、keep=3 → 只删最旧的 01；sidecar/tmp/别人的文件都不算
    assert off.plan_prune(names, 3) == ["market-20261201.db"]
    assert off.plan_prune(names, 99) == []
    # 只有 1 份时 keep=1 不能删自己
    assert off.plan_prune(["market-20261201.db"], 1) == []


def test_select_latest_sorts_by_name_not_mtime(tmp_path):
    """按文件名日期，不按 mtime——拷贝/挂载会改 mtime。"""
    old = _write(tmp_path / "backups" / "market-20261209.db", b"old")
    new = _write(tmp_path / "backups" / "market-20261210.db", b"new")
    os.utime(old, (2_000_000_000, 2_000_000_000))     # old 反而"更新"
    assert off.select_latest(tmp_path / "backups") == new


def test_select_latest_without_backups_exits_1(tmp_path):
    (tmp_path / "backups").mkdir()
    with pytest.raises(off.OffsiteError) as ei:
        off.select_latest(tmp_path / "backups")
    assert ei.value.code == 1


# ---------------------------------------------------------------------------
# 本地目标：端到端
# ---------------------------------------------------------------------------

def test_local_dest_copies_atomically_and_verifies(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(off, "STALE_HOURS", 10 ** 9)   # 本用例不测陈旧告警
    src = _write(tmp_path / "data" / "backups" / "market-20261210.db", b"payload" * 100)
    dest = tmp_path / "offsite"

    assert off.main(["--data-dir", str(tmp_path / "data"), "--dest", str(dest)]) == 0

    out = dest / "market-20261210.db"
    assert out.exists() and out.read_bytes() == src.read_bytes()
    assert _sha(out) == _sha(src)
    assert not list(dest.glob("*.offsite-tmp")), "传输用的临时文件没清掉"


def test_local_dest_prunes_only_our_backups(tmp_path, monkeypatch):
    monkeypatch.setattr(off, "STALE_HOURS", 10 ** 9)
    _write(tmp_path / "data" / "backups" / "market-20261210.db", b"new")
    dest = tmp_path / "offsite"
    for d in range(1, 6):
        _write(dest / f"market-2026120{d}.db", b"old")
    foreign = _write(dest / "notes.txt", b"do not touch")
    _write(dest / "market-20261201.db-shm", b"sidecar")

    assert off.main(["--data-dir", str(tmp_path / "data"), "--dest", str(dest),
                     "--keep", "3"]) == 0

    left = sorted(p.name for p in dest.iterdir())
    # 6 份正式备份（01..05 + 10）、keep=3 → 只留最新的 04/05/10
    assert left == ["market-20261201.db-shm", "market-20261204.db",
                    "market-20261205.db", "market-20261210.db",
                    "notes.txt"], left
    assert foreign.read_bytes() == b"do not touch"


def test_local_dry_run_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(off, "STALE_HOURS", 10 ** 9)
    _write(tmp_path / "data" / "backups" / "market-20261210.db", b"new")
    dest = tmp_path / "offsite"
    _write(dest / "market-20260101.db", b"old")

    assert off.main(["--data-dir", str(tmp_path / "data"), "--dest", str(dest),
                     "--keep", "1", "--dry-run"]) == 0

    assert not (dest / "market-20261210.db").exists(), "dry-run 竟然真拷了"
    assert (dest / "market-20260101.db").exists(), "dry-run 竟然真删了"


def test_keep_below_one_is_refused_before_anything_moves(tmp_path, capsys):
    _write(tmp_path / "data" / "backups" / "market-20261210.db", b"new")
    dest = tmp_path / "offsite"
    assert off.main(["--data-dir", str(tmp_path / "data"), "--dest", str(dest),
                     "--keep", "0"]) == 3
    assert not dest.exists() or not any(dest.iterdir())


def test_stale_source_warns_but_still_pushes(tmp_path, capsys, monkeypatch):
    """备份任务停了，异地副本会一直是旧的——必须每次都说出来。"""
    src = _write(tmp_path / "data" / "backups" / "market-20261201.db", b"old")
    os.utime(src, (1_000_000_000, 1_000_000_000))
    dest = tmp_path / "offsite"

    assert off.main(["--data-dir", str(tmp_path / "data"), "--dest", str(dest)]) == 0
    err = capsys.readouterr().err
    assert "警告" in err and "SS_BACKUP_ENABLED" in err
    assert (dest / "market-20261201.db").exists(), "陈旧就不推了？该推的还是要推"


# ---------------------------------------------------------------------------
# 远端目标：用假 ssh/rsync 钉命令与校验行为
# ---------------------------------------------------------------------------

_FAKE_SSH = r"""#!/bin/sh
echo "ssh $*" >> "$FAKE_LOG"
cmd="$6"
eval "set -- $cmd"
case "$1" in
  ls)   dir="$4"; [ -d "$FAKE_REMOTE$dir" ] || exit 2; ls -1a "$FAKE_REMOTE$dir" ;;
  sha256sum) p="$3"; [ -f "$FAKE_REMOTE$p" ] || exit 1; sha256sum "$FAKE_REMOTE$p" ;;
  mkdir) mkdir -p "$FAKE_REMOTE$4" ;;
  mv)    mv -f "$FAKE_REMOTE$4" "$FAKE_REMOTE$5" ;;
  rm)    rm -f "$FAKE_REMOTE$4" ;;
  *)     echo "unexpected ssh cmd: $cmd" >&2; exit 9 ;;
esac
"""

_FAKE_RSYNC = r"""#!/bin/sh
echo "rsync $*" >> "$FAKE_LOG"
src="$5"; dest="$6"
rpath="${dest#*:}"
mkdir -p "$(dirname "$FAKE_REMOTE$rpath")"
if [ "${FAKE_RSYNC_CORRUPT:-0}" = "1" ]; then
  printf 'corrupted' > "$FAKE_REMOTE$rpath"
else
  cp "$src" "$FAKE_REMOTE$rpath"
fi
"""


@pytest.fixture
def fake_remote(tmp_path, monkeypatch):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    for name, body in (("ssh", _FAKE_SSH), ("rsync", _FAKE_RSYNC)):
        p = fake / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)
    remote = tmp_path / "remote"
    remote.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{fake}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_REMOTE", str(remote))
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setattr(off, "STALE_HOURS", 10 ** 9)
    return remote, log


def test_remote_push_verifies_then_renames(tmp_path, fake_remote):
    remote, log = fake_remote
    src = _write(tmp_path / "data" / "backups" / "market-20261210.db", b"payload" * 50)

    assert off.main(["--data-dir", str(tmp_path / "data"),
                     "--dest", "qdm@backup-host:/srv/bk"]) == 0

    final = remote / "srv" / "bk" / "market-20261210.db"
    assert final.exists() and final.read_bytes() == src.read_bytes()
    assert not list((remote / "srv" / "bk").glob("*.offsite-tmp")), "临时文件没改名/没清"
    calls = log.read_text()
    # **必须先传临时名、校验临时文件、再改名**：顺序错了就会出现
    # "正式名字下是半截文件"。注意要盯的是**临时文件那一次** sha256sum，
    # 而不是开头那次"目标是否已是最新"的预检。
    assert "rsync" in calls and "offsite-tmp" in calls
    tmp_sha = "sha256sum -- /srv/bk/.market-20261210.db.offsite-tmp"
    assert tmp_sha in calls, f"没有校验临时文件：\n{calls}"
    assert calls.index("rsync") < calls.index(tmp_sha) < calls.index("mv -f"), \
        f"传输/校验/改名的顺序错了：\n{calls}"


def test_remote_checksum_mismatch_deletes_and_fails(tmp_path, fake_remote, monkeypatch):
    remote, log = fake_remote
    _write(tmp_path / "data" / "backups" / "market-20261210.db", b"payload" * 50)
    monkeypatch.setenv("FAKE_RSYNC_CORRUPT", "1")

    assert off.main(["--data-dir", str(tmp_path / "data"),
                     "--dest", "qdm@backup-host:/srv/bk"]) == 2

    bk = remote / "srv" / "bk"
    assert not (bk / "market-20261210.db").exists(), "校验没过却留下了正式名字"
    assert not list(bk.glob("*.offsite-tmp")), "坏掉的临时文件没删"
    assert "rm -f" in log.read_text()


def test_remote_prune_only_touches_our_backup_names(tmp_path, fake_remote):
    remote, _ = fake_remote
    _write(tmp_path / "data" / "backups" / "market-20261210.db", b"new")
    bk = remote / "srv" / "bk"
    for d in ("01", "02", "03"):
        _write(bk / f"market-202612{d}.db", b"old")
    foreign = _write(bk / "keep-me.txt", b"x")
    _write(bk / "market-20261201.db-shm", b"sidecar")

    assert off.main(["--data-dir", str(tmp_path / "data"),
                     "--dest", "qdm@backup-host:/srv/bk", "--keep", "2"]) == 0

    left = sorted(p.name for p in bk.iterdir())
    # 4 份正式备份（01/02/03 + 10）、keep=2 → 只留最新的 03/10
    assert left == ["keep-me.txt", "market-20261201.db-shm",
                    "market-20261203.db", "market-20261210.db"], left
    assert foreign.read_bytes() == b"x"


def test_remote_skips_transfer_when_checksum_already_matches(tmp_path, fake_remote):
    """同一份已经推过就不重复搬 1.3GB。"""
    remote, log = fake_remote
    src = _write(tmp_path / "data" / "backups" / "market-20261210.db", b"same")
    _write(remote / "srv" / "bk" / "market-20261210.db", src.read_bytes())

    assert off.main(["--data-dir", str(tmp_path / "data"),
                     "--dest", "qdm@backup-host:/srv/bk"]) == 0

    calls = log.read_text()
    assert "rsync" not in calls, f"内容一致却仍然传输了：\n{calls}"
    assert (remote / "srv" / "bk" / "market-20261210.db").read_bytes() == b"same"
