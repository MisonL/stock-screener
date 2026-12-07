"""`scripts/backup_once.py`（v0.2.220）。

自动备份停用后，这是唯一的应急备份入口，所以它本身必须可靠：
找不到库要报错退出（不是静默成功）、真的产出文件、`--keep` 生效。
"""

import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _make_db(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "market.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t(v) VALUES ('x')")
    conn.commit()
    conn.close()
    return db


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO / "scripts" / "backup_once.py"), *args],
                          capture_output=True, text=True, timeout=120)


def test_missing_db_fails_loudly(tmp_path):
    """库不存在必须**非零退出**：否则运维以为备份好了，实际什么都没有。"""
    r = _run("--data-dir", str(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "找不到数据库" in r.stderr


def test_backup_creates_a_verifiable_file(tmp_path):
    _make_db(tmp_path)
    r = _run("--data-dir", str(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    made = list((tmp_path / "backups").glob("market-*.db"))
    assert len(made) == 1, r.stdout
    # 备份必须是能打开的完整库，不是半截文件
    conn = sqlite3.connect(made[0])
    assert conn.execute("SELECT v FROM t").fetchone()[0] == "x"
    conn.close()
