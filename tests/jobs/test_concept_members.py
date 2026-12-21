"""**概念板块的成分股名单要轮转补齐**（v0.2.194）。

`fetch_sector_list()` 只返回 49 个行业板块（`new_*`），而 `/api/sector` 的快照
有 221 个（其中 172 个是概念 `gn_*`）。概念在列表页显示"97 只"，点进去却是空白
——名单从没被抓过。一次抓完要约 400~500 次上游调用，而当日预算只剩几百；
所以按天补一小批，补齐后自然停止。

实机数据（2026-12-01）：`sector_member` 只有 49 个板块，快照 221 个。
"""


def _have(conn, sectors):
    with conn:
        for s in sectors:
            conn.execute(
                "INSERT OR REPLACE INTO sector_member(sector, code, updated_at)"
                " VALUES (?, 'sh600000', '2026-12-01T08:50:00+08:00')", (s,))


def test_picks_only_concepts_without_members(conn):
    from jobs.eod import concept_sectors_missing_members

    _have(conn, ["new_blhy", "gn_a"])
    codes = ["new_blhy", "new_cbzz", "gn_a", "gn_b", "gn_c"]
    got = concept_sectors_missing_members(conn, codes, limit=10)
    assert got == ["gn_b", "gn_c"], "行业板块不该走轮转（每日刷新已覆盖），已有名单的要跳过"


def test_respects_the_daily_limit(conn):
    from jobs.eod import concept_sectors_missing_members

    codes = [f"gn_{i}" for i in range(50)]
    got = concept_sectors_missing_members(conn, codes, limit=20)
    assert len(got) == 20, "没有限额会一次烧掉几百次上游调用"
    assert got == codes[:20], "顺序要稳定，否则每天都从同一批开始、后面的永远轮不到"


def test_returns_empty_once_everything_is_filled(conn):
    from jobs.eod import concept_sectors_missing_members

    codes = [f"gn_{i}" for i in range(5)]
    _have(conn, codes)
    assert concept_sectors_missing_members(conn, codes, limit=20) == [], (
        "补齐后还在返回，等于每天继续白花上游调用")


def test_handles_missing_snapshot_gracefully():
    """快照读不到时不该抛异常拖垮整个成员刷新。"""
    import pathlib

    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    start = src.index("def _sector_snapshot_codes(")
    body = src[start:src.index("def _own_connection(")]
    assert "return []" in body, "读不到快照要返回空列表，不能把 members_job 带崩"


def test_gives_up_on_sectors_that_keep_failing(conn):
    """**永久失败的板块不能每天重试**（v0.2.194，评审指出）。

    一个永久 403 或返回空成员的概念板块，每天消耗分页请求、每天失败一次，
    永远是"没补上"的状态，而没人知道为什么。连续失败后进放弃名单。
    """
    import json

    from jobs.eod import concept_sectors_missing_members

    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                     ("concept_members.skip", json.dumps(["gn_dead", "gn_empty"])))
    got = concept_sectors_missing_members(conn, ["gn_dead", "gn_empty", "gn_ok"], limit=10)
    assert got == ["gn_ok"], "放弃名单里的板块还在重试，等于每天白花请求"


def test_unreadable_skip_list_means_try_everything(conn):
    """读不到放弃名单就**全试**：一次读失败不该导致永久放弃一个板块。"""
    from jobs.eod import concept_sectors_missing_members

    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                     ("concept_members.skip", "这不是 JSON"))
    got = concept_sectors_missing_members(conn, ["gn_a", "gn_b"], limit=10)
    assert got == ["gn_a", "gn_b"]
