"""演示库生成器（`scripts/make_demo_db.py`）的契约测试。

两个必须守住的行为：

1. **确定性**：同一个 `--seed` 两次生成，池子的 code/score 必须逐行一致——它是
   README 截图的来源，截图和读者自己跑出来的不该是两个系统。
2. **出池走的是真入口**：`build_pool` 的因子链真跑过，池子非空且三个市场都有票。
   如果哪天有人为了"快"改成直接写 `pool` 表，这里会红——那时截图上的排名和分数
   就成了假数据。

另外锁一条：样本时间戳必须贴近生成时刻。写死历史时间的话，watchdog 会在启动
30 秒内判「jobs 心跳过期」真的发告警，演示日志页就不再干净（见 `_seed_events`）。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.clock import SH  # noqa: E402
from core.db import connect  # noqa: E402
from scripts.make_demo_db import build_demo_db  # noqa: E402

AS_OF = __import__("datetime").date(2026, 12, 16)
NOW = datetime(2026, 12, 16, 13, 20, tzinfo=SH)


def _pool_rows(db: Path):
    conn = connect(db)
    rows = conn.execute(
        "SELECT market, code, rank, score FROM pool WHERE trade_date = 20261216"
        " ORDER BY market, rank").fetchall()
    conn.close()
    return [tuple(r) for r in rows]


def test_demo_db_is_deterministic(tmp_path):
    a = build_demo_db(tmp_path / "a.db", AS_OF, 15, 42, now=NOW)
    b = build_demo_db(tmp_path / "b.db", AS_OF, 15, 42, now=NOW)

    assert a["pool"] == b["pool"], "同种子两次出池的规模不一致"
    assert _pool_rows(tmp_path / "a.db") == _pool_rows(tmp_path / "b.db"), \
        "同种子两次出池的名次/分数不一致"


def test_demo_db_has_a_real_pool_in_every_market(tmp_path):
    info = build_demo_db(tmp_path / "d.db", AS_OF, 15, 7, now=NOW)

    # 15 只：主板上限 10、创业板 3、科创板 1；每个市场至少一只进池形态
    assert info["pool_total"] > 0
    assert set(info["pool"]) == {"cn_main", "cn_gem", "cn_star"}, \
        f"三个市场都要有票，实际 {info['pool']}"
    conn = connect(tmp_path / "d.db")
    missing_adj = conn.execute(
        "SELECT count(*) FROM daily_bars b WHERE NOT EXISTS"
        " (SELECT 1 FROM daily_bars_adj a WHERE a.code = b.code AND a.date = b.date)").fetchone()[0]
    # 缺 adj 的票会被出池整只淘汰（`no_adj`），演示库里不该出现这种行
    assert missing_adj == 0
    stale = conn.execute("SELECT max(ts) FROM agent_turn").fetchone()[0]
    conn.close()
    # 最后一回合要贴近 now：否则 watchdog 一启动就判 agent_stalled
    assert datetime.fromisoformat(stale) >= NOW.replace(minute=0), stale


def test_demo_db_regenerates_over_an_existing_file(tmp_path):
    db = tmp_path / "d.db"
    db.write_bytes(b"not a database")
    info = build_demo_db(db, AS_OF, 12, 3, now=NOW)
    assert info["pool_total"] > 0, "覆盖旧文件后没有出池"