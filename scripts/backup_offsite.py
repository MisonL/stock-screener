#!/usr/bin/env python3
"""把最新一份夜间备份推到**异地**（rsync over ssh，或本地另一个目录）。

## 为什么单独一个脚本、跑在宿主机上

· `jobs` 容器里没有 rsync/ssh，也不该拿到宿主机的私钥；
· 备份文件在宿主机的 `./data/backups`（bind mount），直接读得到；
· 机器只有一块盘：备份和生产库同盘，挡不住磁盘故障——这是它存在的理由。

## 用法

    # 远端（推荐）：user@host:/绝对路径
    python3 scripts/backup_offsite.py --dest qdm@backup-host:/srv/stock-backups

    # 本地另一个挂载点（U 盘/另一块盘）
    python3 scripts/backup_offsite.py --dest /mnt/usb/stock-backups --keep 3

    # 先看它打算做什么，不动任何东西
    python3 scripts/backup_offsite.py --dest ... --dry-run

建议用环境变量，cron 里不把目标写进命令行：

    SS_OFFSITE_DEST=qdm@backup-host:/srv/stock-backups \
    SS_OFFSITE_KEEP=7 \
        python3 scripts/backup_offsite.py

**没有配置目标时明确报错退出 3**，不静默成功：定时任务装了、目标忘了配，
必须在下一次看日志时就能发现，而不是"一直以为有异地副本"。

退出码：0 成功；1 没有可推的备份；2 传输/校验/远端操作失败；3 用法或配置错误。

## 安全边界

· 只推 `market-YYYYMMDD.db`；`.tmp`、`.pre-upgrade`、sidecar 一概不碰。
· 远端先写 `.<名字>.offsite-tmp`，**sha256 对上了才 `mv` 成正式名**：
  半截文件永远不会被当成一份可用备份；对不上就删掉远端那份、退出 2。
· 只删目标目录下、名字匹配 `market-YYYYMMDD.db`、且超出 `--keep` 的**普通文件**；
  不递归、不展开通配符、不 `rm -rf`。`--dry-run` 会先把要删的列出来。
· 目标目录里别人的文件一律不动（只按名字模式匹配）。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

#: 正式备份的命名（与 `jobs/backup.py` 一致）。**必须整名匹配**：
#: `.market-*.db.tmp`、`market-*.db-shm`、`market-*.db.pre-upgrade` 都不能命中。
BACKUP_RE = re.compile(r"^market-\d{8}\.db$")
#: 传输中的临时名；`.` 开头，任何按 `market-*.db` 的清理都不会把它当正式备份。
TMP_SUFFIX = ".offsite-tmp"
TMP_RE = re.compile(r"^\..*\.offsite-tmp$")

DEFAULT_KEEP = 7
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
#: 传输超时：1.3GB 在慢链路上也要给足；超时按失败处理（退出 2）。
TRANSFER_TIMEOUT_S = 3600
#: 最新备份超过这个时长就告警（stderr）。备份任务停了，异地副本会一直是旧的那份。
STALE_HOURS = 48


class OffsiteError(RuntimeError):
    """一次失败，带退出码。"""

    def __init__(self, msg: str, code: int = 2):
        super().__init__(msg)
        self.code = code


def parse_dest(dest: str) -> tuple[str | None, str]:
    """把 `--dest` 拆成 (host, 路径)。host 为 None 表示本地目录。

    只接受**绝对路径**（本地）或 `[user@]host:/绝对路径`（远端）：
    相对路径在 cron 里会以 `$HOME` 为基准，属于"看着像配了、其实写到别处"。
    """
    dest = (dest or "").strip()
    if not dest:
        raise OffsiteError(
            "没有配置异地目标：用 --dest 或环境变量 SS_OFFSITE_DEST 指定 "
            "user@host:/绝对路径（或本地绝对路径）", 3)
    if dest.startswith("/"):
        return None, dest
    if ":" in dest:
        host, path = dest.split(":", 1)
        if not host or not path.startswith("/"):
            raise OffsiteError(
                f"远端目标要写成 user@host:/绝对路径，收到：{dest!r}", 3)
        return host, path
    raise OffsiteError(
        f"目标必须是绝对路径或 user@host:/绝对路径，收到：{dest!r}", 3)


def select_latest(backups_dir: Path) -> Path:
    """最新一份正式备份。按文件名里的日期排，不按 mtime（拷贝会改 mtime）。"""
    if not backups_dir.is_dir():
        raise OffsiteError(f"备份目录不存在：{backups_dir}", 1)
    files = sorted((p for p in backups_dir.iterdir()
                    if p.is_file() and BACKUP_RE.match(p.name)),
                   key=lambda p: p.name)
    if not files:
        raise OffsiteError(
            f"{backups_dir} 里没有 market-YYYYMMDD.db —— "
            f"检查 SS_BACKUP_ENABLED 是否开启、夜间备份是否在跑", 1)
    return files[-1]


def plan_prune(names: list[str], keep: int) -> list[str]:
    """算出该删哪些名字：只认正式备份名，保留最新的 `keep` 份。

    排序按名字里的日期（`market-YYYYMMDD.db`），不按列目录顺序。
    """
    backups = sorted(n for n in names if BACKUP_RE.match(n))
    return backups[:-keep] if keep > 0 and len(backups) > keep else []


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 本地目标
# ---------------------------------------------------------------------------

def _local_push(src: Path, dest_dir: Path, keep: int, dry: bool) -> str:
    final = dest_dir / src.name
    tmp = dest_dir / f".{src.name}{TMP_SUFFIX}"
    src_sha = _sha256_file(src)
    if final.exists() and _sha256_file(final) == src_sha:
        result = "已经是最新（sha256 一致），跳过传输"
    else:
        if dry:
            result = f"将传输 {src.name} → {final}"
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, tmp)
            if _sha256_file(tmp) != src_sha:
                tmp.unlink(missing_ok=True)
                raise OffsiteError(f"本地拷贝校验失败：{tmp}", 2)
            os.replace(tmp, final)
            result = f"已推送 {src.name} → {final}"
    names = [p.name for p in dest_dir.iterdir()] if dest_dir.is_dir() else []
    stale = plan_prune(names, keep)
    if dry:
        for n in stale:
            print(f"[dry-run] 将删除旧备份 {dest_dir / n}")
    else:
        for n in stale:
            (dest_dir / n).unlink(missing_ok=True)
            print(f"已删除旧备份 {n}")
    return result


# ---------------------------------------------------------------------------
# 远端目标
# ---------------------------------------------------------------------------

def _ssh(host: str, cmd: str, *, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", *SSH_OPTS, host, cmd],
                          capture_output=True, text=True, timeout=timeout)


def _remote_list(host: str, dest_dir: str) -> list[str]:
    """目标目录下的文件名（含隐藏文件）。目录不存在时返回空。"""
    r = _ssh(host, f"ls -1a -- {shlex.quote(dest_dir)}")
    if r.returncode != 0:
        return []
    return [line.strip() for line in r.stdout.splitlines()
            if line.strip() not in ("", ".", "..")]


def _remote_sha(host: str, path: str) -> str | None:
    r = _ssh(host, f"sha256sum -- {shlex.quote(path)}")
    if r.returncode != 0:
        return None
    return r.stdout.split()[0] if r.stdout.split() else None


def _remote_push(src: Path, host: str, dest_dir: str, keep: int, dry: bool) -> str:
    final = f"{dest_dir}/{src.name}"
    tmp = f"{dest_dir}/.{src.name}{TMP_SUFFIX}"
    src_sha = _sha256_file(src)
    existing = _remote_sha(host, final)
    if existing == src_sha:
        result = "已经是最新（sha256 一致），跳过传输"
    elif dry:
        result = f"将传输 {src.name} → {host}:{final}"
    else:
        r = _ssh(host, f"mkdir -p -- {shlex.quote(dest_dir)}")
        if r.returncode != 0:
            raise OffsiteError(f"远端建目录失败：{r.stderr.strip()}", 2)
        rsync = ["rsync", "-a", "-e", "ssh " + " ".join(SSH_OPTS), "--",
                 str(src), f"{host}:{tmp}"]
        try:
            r = subprocess.run(rsync, capture_output=True, text=True,
                               timeout=TRANSFER_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise OffsiteError(f"rsync 超时（{TRANSFER_TIMEOUT_S}s）", 2)
        if r.returncode != 0:
            raise OffsiteError(f"rsync 失败（退出 {r.returncode}）：{r.stderr.strip()}", 2)
        got = _remote_sha(host, tmp)
        if got != src_sha:
            # 半截/损坏的那份绝不能留在正式名下，也不能留在原地假装"传过"
            _ssh(host, f"rm -f -- {shlex.quote(tmp)}")
            raise OffsiteError(
                f"远端校验失败：本地 {src_sha[:12]}…，远端 {str(got)[:12]}…", 2)
        r = _ssh(host, f"mv -f -- {shlex.quote(tmp)} {shlex.quote(final)}")
        if r.returncode != 0:
            raise OffsiteError(f"远端改名失败：{r.stderr.strip()}", 2)
        result = f"已推送 {src.name} → {host}:{final}"

    names = _remote_list(host, dest_dir)
    stale = plan_prune(names, keep)
    # 上一轮中断留下的半截临时文件：一定没有被校验过，安全删
    stale += [n for n in names if TMP_RE.match(n) and n != f".{src.name}{TMP_SUFFIX}"]
    for n in stale:
        if dry:
            print(f"[dry-run] 将删除远端旧文件 {dest_dir}/{n}")
            continue
        r = _ssh(host, f"rm -f -- {shlex.quote(dest_dir + '/' + n)}")
        if r.returncode != 0:
            raise OffsiteError(f"删除远端 {n} 失败：{r.stderr.strip()}", 2)
        print(f"已删除远端旧文件 {n}")
    return result


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把最新备份推到异地")
    ap.add_argument("--data-dir", default="data",
                    help="宿主机上的数据目录（备份在其下 backups/，默认 data）")
    ap.add_argument("--dest", default=os.environ.get("SS_OFFSITE_DEST", ""),
                    help="user@host:/绝对路径 或本地绝对路径（也可用 SS_OFFSITE_DEST）")
    ap.add_argument("--keep", type=int,
                    default=int(os.environ.get("SS_OFFSITE_KEEP") or DEFAULT_KEEP),
                    help=f"异地保留几份（默认 {DEFAULT_KEEP}）")
    ap.add_argument("--dry-run", action="store_true", dest="dry",
                    help="只打印计划，不改任何东西")
    args = ap.parse_args(argv)

    try:
        if args.keep < 1:
            raise OffsiteError("--keep 必须 >= 1（0 会删掉刚推上去的那份）", 3)
        host, dest_dir = parse_dest(args.dest)
        src = select_latest(Path(args.data_dir) / "backups")
        age_h = (time.time() - src.stat().st_mtime) / 3600
        if age_h > STALE_HOURS:
            print(f"警告：最新的备份 {src.name} 已是 {age_h:.0f} 小时前 —— "
                  f"确认 SS_BACKUP_ENABLED 已开启、夜间备份在跑；"
                  f"这次推上去的仍是这份旧备份", file=sys.stderr)
        if host is None:
            out = _local_push(src, Path(dest_dir), args.keep, args.dry)
        else:
            out = _remote_push(src, host, dest_dir, args.keep, args.dry)
        print(out)
        return 0
    except OffsiteError as e:
        print(f"异地备份失败：{e}", file=sys.stderr)
        return e.code
    except (OSError, subprocess.SubprocessError) as e:
        print(f"异地备份失败：{e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
