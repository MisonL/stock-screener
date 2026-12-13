"""行业投影：`sector_member`（kind='industry'）→ `stock_meta.industry`。

生产实测 2026-12-11：`stock_meta.industry` **0/5583 有值**，而 `sector_member`
里 49 个行业板块覆盖 2904 只。写入侧从来没接过线——`attach_industry()` 读到空值
就静默降级，于是同板块合并与【同板块事件】在生产上从未生效。
"""
from jobs.eod import write_sector_members


def _industry(env, code):
    row = env.conn.execute(
        "SELECT industry FROM stock_meta WHERE code = ?", (code,)).fetchone()
    return row[0] if row else None


def test_members_write_projects_industry_into_stock_meta(env):
    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519", "sz000001"])])
    assert _industry(env, "sh600519") == "玻璃行业"
    assert _industry(env, "sz000001") == "玻璃行业"
    # 不在任何行业板块里的票保持 NULL，不编造
    assert _industry(env, "sh600080") is None


def test_industry_is_cleared_when_a_code_leaves_every_industry_sector(env):
    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519", "sz000001"])])
    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519"])])
    assert _industry(env, "sh600519") == "玻璃行业"
    assert _industry(env, "sz000001") is None


def test_concept_sectors_never_set_industry(env):
    write_sector_members(env.conn, [("gn_xny", "gn_xny", ["sh600519"])])
    assert _industry(env, "sh600519") is None


def test_dual_membership_picks_one_deterministically(env):
    """5 只票同时属于两个行业板块（生产实测），必须给出稳定答案。"""
    write_sector_members(env.conn, [
        ("new_ysjs", "有色金属", ["sh600519"]),
        ("new_mthy", "煤炭行业", ["sh600519"]),
    ])
    first = _industry(env, "sh600519")
    # 写入顺序反过来，结果不能变
    write_sector_members(env.conn, [
        ("new_mthy", "煤炭行业", ["sh600519"]),
        ("new_ysjs", "有色金属", ["sh600519"]),
    ])
    assert first == _industry(env, "sh600519") == "煤炭行业"   # sector 字典序最小


def test_empty_write_does_not_wipe_existing_industry(env):
    """抓取失败/空批不能把已有行业清空：投影只按库里的现状重算，不清表。"""
    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519"])])
    write_sector_members(env.conn, [])
    assert _industry(env, "sh600519") == "玻璃行业"


def test_projected_industry_reaches_event_payload(env):
    """写侧投影 + 读侧补齐，两段接上之后 payload 里才有 industry。"""
    from agent.attention import EventRow, attach_industry

    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519", "sz000001"])])
    events = [
        EventRow(id=1, ts="", trade_date=0, market="cn_main", kind="breakdown",
                 scope="stock", target=code, payload={}, salience=0.5)
        for code in ("sh600519", "sz000001")
    ]
    attach_industry(env.conn, events)
    assert [e.industry for e in events] == ["玻璃行业", "玻璃行业"]


# ---- 投影没落地时必须有人知道（这条链路一直静默断着，没有任何可见失败） ----

def test_gap_is_reported_when_membership_exists_but_nothing_lands(env):
    from jobs.eod import industry_projection_gap

    env.conn.execute("INSERT INTO sector_meta(sector,name,kind) VALUES ('new_blhy','玻璃行业','industry')")
    env.conn.execute("INSERT INTO sector_member(sector,code,updated_at) VALUES ('new_blhy','sh600519','x')")
    env.conn.commit()
    msg = industry_projection_gap(env.conn)
    assert msg is not None, "成分股有 sh600519、表里也有这只票，行业却是空的——必须报"


def test_no_gap_after_a_normal_projection(env):
    from jobs.eod import industry_projection_gap

    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519"])])
    assert industry_projection_gap(env.conn) is None


def test_no_gap_when_sector_table_is_empty(env):
    """还没有成分股（首装/抓取失败）不算投影坏了，别在启动第一天就发 P2。"""
    from jobs.eod import industry_projection_gap

    assert industry_projection_gap(env.conn) is None


def test_an_empty_member_list_does_not_wipe_sector_or_industry(env):
    """上游偶发空包不能当成「这个板块没成员了」：概念补齐那边已按失败处理，
    行业这边若照删，行业投影会把这些票的 industry 一起抹掉，同板块合并再次静默失效。"""
    write_sector_members(env.conn, [("new_blhy", "玻璃行业", ["sh600519"])])
    write_sector_members(env.conn, [("new_blhy", "玻璃行业", [])])
    assert env.count("sector_member", sector="new_blhy") == 1
    assert _industry(env, "sh600519") == "玻璃行业"
