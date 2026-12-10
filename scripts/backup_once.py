#!/usr/bin/env python3
"""手动备一份，然后走人。

自动备份已在 2026-12-07 停用（`SS_BACKUP_ENABLED` 默认关闭），但"停用自动化"
不等于"放弃所有退路"——改 schema、批量倒数据这类不可逆操作之前，跑一次这个：

    python3 scripts/backup_once.py --data-dir /app/data

容器里（生产）：

    docker exec stock-screener-jobs-1 python3 /app/scripts/backup_once.py --data-dir /app/data

它做的事和原来的夜间任务**完全一样**（`jobs.backup.backup_db`）：先写 `.tmp`、
`PRAGMA integrity_check` 通过后才改名，所以中途失败不会留下一份"看着正常"的坏备份。
轮转份数默认 5，可用 `--keep` 改。

退出码：0 成功；1 失败（校验没过/磁盘写满）；2 用法错误（如 `--keep < 1`，
什么都没动）；3 另一个备份正在跑（什么都没动）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.clock import SystemClock                      # noqa: E402
from jobs.backup import BACKUP_KEEP, BackupBusy, backup_db   # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="手动备份一次行情库")
    ap.add_argument("--data-dir", default="/app/data",
                    help="库所在目录（默认 /app/data；宿主机上是 <repo>/data）")
    ap.add_argument("--keep", type=int, default=BACKUP_KEEP,
                    help=f"保留最近几份（默认 {BACKUP_KEEP}）")
    args = ap.parse_args(argv)
    # **必须在备份之前拒绝**（v0.2.227 评审 P2）：原来的顺序是写 `.tmp` →
    # 校验 → `os.replace` 成正式备份 → `_prune` 才抛 ValueError。用户看到
    # traceback，而一份备份已经落盘，退出码也说不清到底成没成。
    if args.keep < 1:
        ap.error("--keep 必须 >= 1（0 或负数会在备份写好后把刚写的那份也删掉）")

    data_dir = Path(args.data_dir)
    db = data_dir / "market.db"
    if not db.exists():
        print(f"找不到数据库：{db}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        out = backup_db(conn, data_dir, keep=args.keep, clock=SystemClock())
    except BackupBusy:
        print("另一个备份正在进行（没拿不到锁），这次什么都没动", file=sys.stderr)
        return 3
    finally:
        conn.close()

    if out is None:
        print("备份失败：完整性校验没通过或磁盘写满，详见日志", file=sys.stderr)
        return 1
    size_mb = out.stat().st_size / (1024 * 1024)
    print(f"备份完成：{out}（{size_mb:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
