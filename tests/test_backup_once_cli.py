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


def test_keep_zero_is_rejected_before_anything_is_written(tmp_path):
    """`--keep 0/负数` 必须在动手前拒绝（v0.2.227 评审 P2）。

    原来的顺序是：写 `.tmp` → 校验 → `os.replace` 成正式备份 → `_prune`
    才抛 ValueError。用户看到 traceback，而一份"刚写好又被删/没删"的备份
    已经落盘，退出码还说不清到底成没成。
    """
    _make_db(tmp_path)
    r = _run("--data-dir", str(tmp_path), "--keep", "0")
    assert r.returncode == 2, f"应当按用法错误退出（2），实际 {r.returncode}：{r.stderr}"
    assert "--keep" in r.stderr
    assert not list((tmp_path / "backups").glob("market-*.db")), \
        "校验发生在备份写完之后，已经产出了一份文件"
    assert "Traceback" not in r.stderr


def test_keep_negative_is_rejected_too(tmp_path):
    _make_db(tmp_path)
    r = _run("--data-dir", str(tmp_path), "--keep", "-1")
    assert r.returncode == 2, r.stdout + r.stderr
    assert not list((tmp_path / "backups").glob("market-*.db"))
