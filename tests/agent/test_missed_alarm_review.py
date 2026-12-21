"""当天没跑成的闹钟，盘后用**真实收盘数据**补答。

2026-11-27：14:32 预算断粮后 19 个闹钟停在 `pending`，问的几乎都是
"飞利信是否收在 3.9954 上方""涨停家数守没守住 300"——答案 15:05 就在库里。
原机制次日按日期作废，**永远没人回答**。用户只看到 agent 下午莫名其妙哑了。

补答**不调模型**：从日线与快照拼事实清单，零成本、可复核。
"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from agent import review
from core.clock import FixedClock
from core.db import connect, migrate
from tests.helpers import SH


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "r.db")
    migrate(c)
    with c:
        c.execute("INSERT INTO stock_meta(code, name, market, industry, updated_at) VALUES ('sz300287','飞利信','cn_gem','x','2026-11-27')")
        c.execute("INSERT INTO stock_meta(code, name, market, industry, updated_at) VALUES ('sh600426','华鲁恒升','cn_main','x','2026-11-27')")
        c.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                  " VALUES ('sz300287', 20261126, 3.7, 3.75, 3.68, 3.72, 1, 1, 't')")
        c.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                  " VALUES ('sz300287', 20261127, 3.69, 4.05, 3.69, 4.01, 1, 1, 't')")
        c.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                  " VALUES ('sh600426', 20261126, 18.0, 18.0, 17.9, 17.94, 1, 1, 't')")
        c.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                  " VALUES ('sh600426', 20261127, 17.99, 18.0, 17.08, 17.94, 1, 1, 't')")
        c.execute("INSERT INTO snapshot_cache(scope, as_of, payload) VALUES ('market', '2026-11-27T15:05:15+08:00', ?)",
                  (json.dumps({"rows": [
                      {"code": "a", "price": 11.0, "prev_close": 10.0, "up": 11.0, "down": 9.0},
                      {"code": "b", "price": 9.0, "prev_close": 10.0, "up": 11.0, "down": 9.0}]}),))
        # EOD 完成标记：`jobs` 的 eod（含出池）真的跑完才写它。
        # v0.2.257 起收盘补答以它为准，不再只看“当天有没有任意一行日线”。
        c.execute("INSERT INTO job_state(name, value) VALUES ('eod.20261127', 'done')")
    return c


def test_codes_are_extracted_from_notes():
    assert review.codes_in(["看 sh600426 下沿", "再看 sh600426", "sz300287 上沿"]) == \
        ["sh600426", "sz300287"]


def test_prices_are_not_mistaken_for_codes():
    """note 里全是 3.9954 这种价位，不能被当成代码。"""
    assert review.codes_in(["飞利信 3.9954 上沿、华鲁恒升 17.6128 下沿"]) == []


def test_names_are_resolved_to_codes(conn):
    got = review.named_codes(conn, ["看飞利信能否收回上沿，华鲁恒升是否跌破"])
    assert set(got) == {"sz300287", "sh600426"}


def test_close_prices_and_pct_are_reported(conn):
    body, codes = review.build(conn, ["看飞利信 3.9954 上沿、华鲁恒升 17.6128 下沿"], 20261127)
    assert "飞利信 收 4.01" in body
    assert "+7.80%" in body, f"涨跌幅算错：{body}"     # 3.72 -> 4.01
    assert "华鲁恒升 收 17.94 +0.00%" in body
    assert set(codes) == {"sz300287", "sh600426"}


def test_breadth_is_included(conn):
    body, _ = review.build(conn, ["涨停家数是否守住 300"], 20261127)
    assert "涨停 1" in body and "跌停 1" in body


def test_no_data_means_no_message(conn):
    """**绝不发空消息**：没有收盘数据时返回空串，调用方据此不推。"""
    body, _ = review.build(conn, ["随便一句话"], 20260101)
    assert body == ""


def test_targets_are_included_even_if_note_has_no_name(conn):
    body, codes = review.build(conn, ["收盘核对"], 20261127, targets=["sz300287"])
    assert "sz300287" in codes or "飞利信" in body


# ---- 接入 close_sweep ---------------------------------------------------

def _boss(conn, pushed):
    from agent.main import AgentMain

    class _Pusher:
        def agent_note(self, decision, grounded, code=None, target=None, **kw):
            pushed.append((decision.body, kw))
            return "seq-1"

    m = AgentMain.__new__(AgentMain)
    m.deps = SimpleNamespace(conn=conn, pusher=_Pusher())
    m.clock = FixedClock(datetime(2026, 11, 27, 15, 30, tzinfo=SH))
    return m


def test_missed_alarms_are_answered_after_close(conn):
    with conn:
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-27T14:32:13','cn_main','pending','看飞利信能否收回 3.9954','x')")
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-27T15:00:00','cn_main','pending','华鲁恒升 17.6128 守住没','x')")
    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)
    assert len(pushed) == 1, "没有推补答"
    body, kw = pushed[0]
    assert "2 条回访没跑成" in body
    assert "飞利信 收 4.01" in body
    assert kw.get("exempt_from_total_cap") is True, "收尾通知不该挤占行情额度"
    assert kw.get("exempt_from_channel_b_cap") is True, "收尾通知仍占通道 B 行情名额"


def test_answer_is_idempotent(conn):
    with conn:
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-27T14:32:13','cn_main','pending','看飞利信','x')")
    pushed = []
    boss = _boss(conn, pushed)
    now = datetime(2026, 11, 27, 15, 30, tzinfo=SH)
    boss._answer_missed_alarms(now, 20261127)
    boss._answer_missed_alarms(now, 20261127)
    assert len(pushed) == 1, "重复调用推了两次"


def test_only_todays_alarms_are_answered(conn):
    with conn:
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-26T14:32:13','cn_main','pending','昨天的','x')")
    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)
    assert pushed == [], "把昨天（已过时）的闹钟也算进来了"


def test_stale_snapshot_is_not_reported_as_today(conn):
    """**快照日期必须是当天**：`snapshot_cache` 只有一行"最后一个快照"，
    不校验的话盘后补答会把昨天的涨停数报成今天的。"""
    with conn:
        conn.execute("UPDATE snapshot_cache SET as_of = ? WHERE scope = 'market'",
                     ("2026-11-26T15:05:00+08:00",))
    body, _ = review.build(conn, ["涨停家数守住没"], 20261127)
    assert "涨停" not in body, f"拿昨天的广度冒充今天：{body}"


def test_stocks_are_prioritised_over_indexes(conn):
    """**个股优先**：2026-11-27 实测 19 条闹钟里 4 条挂在指数上，把 6 个名额
    占满，真正被反复问的「飞利信」「史丹利」一个都没出现。

    指数涨多少用户自己看得见；个股守没守住某条线才是 agent 答应回访的事。
    """
    with conn:
        conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                     " amount, source) VALUES ('sh000001', 20261127, 3500, 3610, 3467, 3606, 1, 1, 't')")
        conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                     " amount, source) VALUES ('sz399006', 20261127, 2200, 2444, 2199, 2443, 1, 1, 't')")
    body, codes = review.build(
        conn, ["看飞利信", "看华鲁恒升", "创业板指回撤"], 20261127,
        targets=["sh000001", "sz399006", "sz300287", "sh600426"])
    assert codes[:2] == ["sz300287", "sh600426"], f"指数占了前面的名额：{codes}"
    assert any(c.startswith(("sh000", "sz399")) for c in codes[2:]), "指数被整个丢掉了"


def test_index_only_still_reports(conn):
    """只有指数时也要能出内容，不能因为"个股优先"就整条不推。"""
    with conn:
        conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                     " amount, source) VALUES ('sh000001', 20261127, 3500, 3610, 3467, 3606, 1, 1, 't')")
    body, codes = review.build(conn, ["看大盘"], 20261127, targets=["sh000001"])
    assert "sh000001 收 3606" in body


def test_most_asked_stock_wins_a_slot(conn):
    """**按被问次数排**，不是按名字长短。

    11-27 的 19 条闹钟里「飞利信」出现在 12 条上，是绝对主角；按长度排序时
    它和别的 3 字名一样长，被挤出了 6 个名额（实测）。
    """
    with conn:
        for code, name in (("sh688373", "盟科药业"), ("sz300003", "乐普医疗"),
                           ("sh601818", "中粮资本")):
            conn.execute("INSERT INTO stock_meta(code, name, market, industry, updated_at)"
                         " VALUES (?,?,'cn_main','x','2026-11-27')", (code, name))
            conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                         " amount, source) VALUES (?, 20261127, 10, 11, 9, 10, 1, 1, 't')", (code,))
    notes = ["看飞利信能否收回上沿"] * 12 + [
        "盟科药业是否推近上沿", "乐普医疗量比", "中粮资本上沿"]
    codes = review.named_codes(conn, notes, limit=2)
    assert codes[0] == "sz300287", f"最常被问的票没排第一：{codes}"


def test_answered_alarms_are_closed_immediately(conn):
    """补答后**立刻关掉闹钟**，别让它挂到下周被静默作废。

    不关的话：用户明明已经收到这 19 条的答案，库里却记成"过期取消"（
    `sweep_stale_alarms` 按日期作废），对不上账。
    """
    with conn:
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-27T14:32:13','cn_main','pending','看飞利信','x')")
    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)
    row = conn.execute("SELECT status, cancelled_reason FROM agent_schedule").fetchone()
    assert row[0] == "cancelled", "闹钟没关门"
    assert row[1] == "已用收盘数据补答", f"原因不明确：{row[1]}"


def test_other_days_alarms_are_not_touched(conn):
    """只关当天的，别把别的交易日的 pending 误伤。"""
    with conn:
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-30T10:00:00','cn_main','pending','下周一要问的','x')")
        conn.execute("INSERT INTO agent_schedule(due_at, market, status, note, created_at)"
                     " VALUES ('2026-11-27T14:32:13','cn_main','pending','看飞利信','x')")
    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)
    left = [tuple(r) for r in conn.execute(
        "SELECT substr(due_at,1,10), status FROM agent_schedule"
        " WHERE status = 'pending'").fetchall()]
    assert left == [("2026-11-30", "pending")], f"误伤了别的交易日：{left}"


# ---- v0.2.163：Codex 审查发现的三个状态机缺陷 ----------------------------
#
# 三个问题来自同一次只读审查，都发生在"补答没真正完成，但闹钟已经被关掉"这条路上。


def _add_alarm(conn, due, note, target=None, status="pending"):
    conn.execute(
        "INSERT INTO agent_schedule(due_at, market, status, note, target, created_at)"
        " VALUES (?, ?, ?, ?, ?, 'x')", (due, "cn_main", status, note, target))
    conn.commit()


def test_waits_until_todays_bars_land(conn):
    """**15:00 就触发、日线 15:05 才落库**：没等到就答，正文里一只票都没有。

    `close_sweep` 的条件是 `now.hour >= 15`，而 `eod` 的 cron 是 15:05。
    原来这一刻就会拿快照广度出一段正文，然后把当天所有闹钟关成"已补答"。
    """
    with conn:
        conn.execute("DELETE FROM daily_bars WHERE date = 20261127")
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")
    pushed = []
    status = _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 0, tzinfo=SH), 20261127)

    assert status == "wait", f"日线还没落库就往下走了：{status}"
    assert pushed == [], f"数据没到就推了消息：{pushed}"
    left = conn.execute("SELECT count(*) FROM agent_schedule WHERE status = 'pending'").fetchone()[0]
    assert left == 1, "数据没到就把闹钟关了"


def test_waits_when_data_lands_again(conn):
    """日线一落库，同一套逻辑立刻能出完整正文——证明 `wait` 是真的在等，不是坏掉。"""
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")
    pushed = []
    status = _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 6, tzinfo=SH), 20261127)

    assert status == "done"
    assert len(pushed) == 1
    assert "飞利信 收 4.01" in pushed[0][0], "日线在却只报了广度"


def test_stray_intraday_bar_does_not_trigger_answer(conn):
    """**当天有任意一行 bar != 日线已落库**（v0.2.257，生产实测 12-15/12-16）。

    现场：09:35 的 gap_heal 把 tencent 日线里**今天那根未定盘的 bar** 写进了
    `daily_bars`；15:00 收盘清扫的守门 `SELECT 1 FROM daily_bars WHERE date=?`
    被这一行满足 → 补答在 EOD（15:05）之前就发车，正文里一只票都没有（只有
    14:40 的板块/广度，却被标成「以上为收盘数据」），还把
    `review.missed_alarms.<日>` 记成已完成、15:05 之后不再重试。

    判据改成 `eod.<日>` 完成标记：它由 `jobs` 的 EOD（含出池）真跑完才写。
    """
    with conn:
        conn.execute("DELETE FROM daily_bars WHERE date = 20261127")
        conn.execute("DELETE FROM job_state WHERE name = 'eod.20261127'")
        # 盘中半成品 bar（gap_heal 写进来的那种），不是闹钟问的票
        conn.execute(
            "INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
            " VALUES ('sz000972', 20261127, 3.5, 3.55, 3.49, 3.52, 1, 1, 'tencent')")
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")
    pushed = []
    status = _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 0, tzinfo=SH), 20261127)

    assert status == "wait", f"只有盘中半成品 bar 就发补答了：{status}"
    assert pushed == [], "收盘数据没定型就推了消息"
    assert conn.execute("SELECT status FROM agent_schedule").fetchone()[0] == "pending", \
        "数据没定型就把闹钟关了"
    assert conn.execute("SELECT 1 FROM job_state WHERE name = 'review.missed_alarms.20261127'"
                        ).fetchone() is None, "提前写了幂等键，当天 15:05 之后不会再重试"


def test_answer_starts_once_the_eod_marker_lands(conn):
    """同一套数据，EOD 完成标记一出现就放行——证明 `wait` 是被标记解除的。"""
    with conn:
        conn.execute("DELETE FROM job_state WHERE name = 'eod.20261127'")
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")
    pushed = []
    boss = _boss(conn, pushed)
    assert boss._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 5, tzinfo=SH), 20261127) == "wait"

    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES ('eod.20261127','done')")
    assert boss._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 40, tzinfo=SH), 20261127) == "done"
    assert len(pushed) == 1 and "飞利信 收 4.01" in pushed[0][0]


def test_push_failure_keeps_alarms_pending(conn):
    """**推送没成功就不能关闹钟**：`agent_note` 在通道 B 上限 / ntfy 失败时返回 None。

    原来是"调用完就当发出去了"，用户什么也没收到，库里却记成"已补答"。
    """
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")

    class _Silent:
        def agent_note(self, *a, **k):
            return None                    # 上限/失败都是 None

    m = _boss(conn, [])
    m.deps = SimpleNamespace(conn=conn, pusher=_Silent())
    status = m._answer_missed_alarms(datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)

    assert status == "wait", "推送失败却当成做完了"
    left = conn.execute("SELECT count(*) FROM agent_schedule WHERE status='pending'").fetchone()[0]
    assert left == 1, "没发出去就把闹钟关了"


def test_only_covered_alarms_are_closed(conn):
    """**只关真被答到的**：正文最多点名 6 只，把没答到的也关掉就是替它撒谎。

    v0.2.257 起没答到的那条不能再留成 pending 等次日「跨交易日作废」——
    那等于用户承诺的回访被静默丢弃（生产 12-15~12-18 每天 3~11 条）。
    现在：摘要里点名说明它没能回答，并以准确原因关掉。
    """
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")     # 有日线
    _add_alarm(conn, "2026-11-27T14:40:00", "史丹利 7.81 守住没", target="sz002588")  # 无日线
    _add_alarm(conn, "2026-11-27T14:45:00", "涨停家数守住 300 没")           # 纯广度

    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)

    closed = {r[0]: r[1] for r in conn.execute(
        "SELECT note, cancelled_reason FROM agent_schedule WHERE status = 'cancelled'")}
    assert closed == {
        "看飞利信能否收回 3.9954": "已用收盘数据补答",
        "涨停家数守住 300 没": "已用收盘数据补答",
        "史丹利 7.81 守住没": "收盘补答未覆盖（已在摘要中说明）",
    }, closed
    assert conn.execute(
        "SELECT count(*) FROM agent_schedule WHERE status = 'pending'").fetchone()[0] == 0, \
        "没被答到的闹钟还留成 pending，次日会被「跨交易日作废」静默吞掉"
    body = pushed[0][0]
    assert "sz002588" in body, f"未覆盖的回访没在摘要里点名：{body}"
    assert "1 条回访这次没能回答" in body, body


def test_close_sweep_reports_not_ready(conn):
    """`close_sweep()` 的返回值决定要不要记「今天收尾完成」。"""
    with conn:
        conn.execute("DELETE FROM daily_bars WHERE date = 20261127")
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")
    boss = _boss(conn, [])
    boss.deps = SimpleNamespace(conn=conn, pusher=boss.deps.pusher)

    assert boss.close_sweep() is False, "数据没到就宣称收尾完成了"

    # 日线落库后，同一时刻再跑就能完成
    with conn:
        conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume, amount, source)"
                     " VALUES ('sz300287', 20261127, 3.69, 4.05, 3.69, 4.01, 1, 1, 't')")
    assert boss.close_sweep() is True, "数据到了仍说没完成"


# ---- 被拒的排期不能静默（v0.2.227，评审 P1）--------------------------------
#
# `_note_schedule_refused()` 原来只写 `agent.schedule.refused.<日>`，全仓无人
# 读取：模型在正文里可能已经答应"稍后回访"，而那条回访根本没排上，用户永远
# 等不到，收盘摘要也只字不提。


def _refused(conn, day, n):
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)",
                     (f"agent.schedule.refused.{day}", str(n)))


def test_refusals_are_reported_in_the_close_summary(conn):
    """当天有补答时，摘要里必须带上「N 条没排上」。"""
    _add_alarm(conn, "2026-11-27T14:32:13", "看飞利信能否收回 3.9954")
    _refused(conn, 20261127, 3)
    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)

    assert len(pushed) == 1, "没有推补答"
    body = pushed[0][0]
    assert "3 条" in body and "排期" in body, f"被拒的排期没有报出来：{body}"


def test_refusals_are_reported_without_pending_alarms(conn):
    """一条 pending 都没有、但有回访被拒时，也要单独说一声——否则就是静默。"""
    _refused(conn, 20261127, 2)
    pushed = []
    status = _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)

    assert status == "done"
    assert len(pushed) == 1, "被拒的回访没有任何通知"
    assert "2 条" in pushed[0][0] and "排期" in pushed[0][0]


def test_refusal_notice_is_idempotent(conn):
    """同一份「排期被拒」说明每天只发一次。"""
    _refused(conn, 20261127, 1)
    pushed = []
    boss = _boss(conn, pushed)
    now = datetime(2026, 11, 27, 15, 30, tzinfo=SH)
    boss._answer_missed_alarms(now, 20261127)
    boss._answer_missed_alarms(now, 20261127)
    assert len(pushed) == 1, f"重复推送了 {len(pushed)} 次"


def test_refusal_notice_retries_when_send_fails(conn):
    """推送失败不能写幂等键：下一轮还要再试。"""
    _refused(conn, 20261127, 1)

    class _Silent:
        def agent_note(self, *a, **k):
            return None

    m = _boss(conn, [])
    m.deps = SimpleNamespace(conn=conn, pusher=_Silent())
    now = datetime(2026, 11, 27, 15, 30, tzinfo=SH)
    assert m._answer_missed_alarms(now, 20261127) == "wait"
    assert conn.execute("SELECT 1 FROM job_state WHERE name = 'review.schedule_refused.20261127'"
                        ).fetchone() is None, "发送失败却写了幂等键"


def test_refusal_is_not_reported_twice(conn):
    """先单独通知、后又有补答摘要时，同一计数不能再报一次。

    15:00 窗口内可能先走「无 pending」分支，15:01-15:05 又排进一条今天到期
    的回访；15:06 补答摘要若无条件追加计数，用户会收到同一个数字两次。
    """
    _refused(conn, 20261127, 2)
    pushed = []
    boss = _boss(conn, pushed)
    assert boss._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 0, tzinfo=SH), 20261127) == "done"
    assert len(pushed) == 1, "被拒计数没有单独通知"

    _add_alarm(conn, "2026-11-27T15:01:00", "看飞利信能否收回 3.9954")
    assert boss._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 6, tzinfo=SH), 20261127) == "done"

    assert len(pushed) == 2, "补答摘要没发出"
    assert "另有 2 条回访因排期已满" not in pushed[1][0], (
        f"同一次被拒计数被报了两次：{pushed[1][0]}")


# ---- 指数与板块也要答得到（v0.2.235） ------------------------------------

def _sector_snapshot(conn, as_of="2026-11-27T15:05:00+08:00"):
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload)"
            " VALUES ('sector', ?, ?)",
            (as_of, json.dumps({"rows": [
                {"code": "new_slzp", "name": "塑料制品", "chg": 1.23, "members": 30},
                {"code": "new_qtxy", "name": "其它行业", "chg": -0.42, "members": 12}]})))


def test_sector_alarm_is_answered_from_the_sector_snapshot(conn):
    """板块回访（生产实测 `new_slzp`/`new_qtxy`）以前被当成股票去日线里查，
    查不到就永远不算「答到」，次日静默作废。板块涨跌幅就在收盘快照里。"""
    _sector_snapshot(conn)
    body, codes = review.build(conn, ["看塑料制品是否翻红"], 20261127, targets=["new_slzp"])
    assert "塑料制品 板块 +1.23%" in body, f"板块没被答到：{body!r}"
    assert "new_slzp" in codes


def test_stale_sector_snapshot_is_not_reported(conn):
    """和广度同一条规矩：快照不是当天的就不报，宁可答不到也不报错数。"""
    _sector_snapshot(conn, as_of="2026-11-26T15:05:00+08:00")
    body, codes = review.build(conn, ["看塑料制品"], 20261127, targets=["new_slzp"])
    assert "塑料制品" not in body and "new_slzp" not in codes


def test_indexes_get_their_own_slots_beyond_the_stock_cap(conn):
    """指数不能被 6 只个股挤掉（生产实测 2026-12-13：周五 2 条指数回访被截断，
    一直 pending 到周末，周一被静默作废）。"""
    with conn:
        for i in range(7):
            code = f"sz00{i:04d}"
            conn.execute("INSERT OR REPLACE INTO stock_meta(code, name, market, updated_at)"
                         " VALUES (?,?,'cn_gem','2026-11-27')", (code, code))
            conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                         " amount, source) VALUES (?, 20261127, 10, 10, 10, 10, 1, 1, 't')", (code,))
        conn.execute("INSERT INTO daily_bars(code, date, open, high, low, close, volume,"
                     " amount, source) VALUES ('sh000001', 20261127, 3500, 3610, 3467, 3606, 1, 1, 't')")
    targets = [f"sz00{i:04d}" for i in range(7)] + ["sh000001"]
    body, codes = review.build(conn, ["收盘核对"], 20261127, targets=targets)
    assert "sh000001 收 3606" in body, f"指数被 6 只个股挤掉了：{body!r}"
    assert "sh000001" in codes


def test_sector_alarm_is_closed_after_being_answered(conn):
    """答到了就要把闹钟关掉（带原因），否则周一照样静默作废。"""
    _sector_snapshot(conn)
    with conn:
        conn.execute("INSERT INTO agent_schedule(due_at, market, target, status, note, created_at)"
                     " VALUES ('2026-11-27T13:30:00','cn_main','new_slzp','pending','看塑料制品是否翻红','x')")
    pushed = []
    _boss(conn, pushed)._answer_missed_alarms(
        datetime(2026, 11, 27, 15, 30, tzinfo=SH), 20261127)
    row = conn.execute(
        "SELECT status, cancelled_reason FROM agent_schedule WHERE target = 'new_slzp'").fetchone()
    assert (row[0], row[1]) == ("cancelled", "已用收盘数据补答")


def test_a_sector_named_in_the_note_is_answered(conn):
    """正文点名的板块也要答（生产实测 2026-12-14：1501 号闹钟 target 挂的是
    农林牧渔，正文问的却是「电力 2.112%、医疗器械 1.971% 能否守住前 2」——
    只答 target 等于答非所问）。

    板块全名在快照里唯一（生产 209 个板块无重名），按全名精确匹配。
    """
    _sector_snapshot(conn)
    body, codes = review.build(
        conn, ["看塑料制品能否翻红，其它行业是否继续走弱"], 20261127,
        targets=["new_qtxy"])
    assert "塑料制品 板块 +1.23%" in body, f"正文点名的板块没被答到：{body!r}"
    assert "其它行业 板块 -0.42%" in body
    assert set(codes) >= {"new_qtxy", "new_slzp"}


def test_sector_named_in_the_note_but_absent_from_snapshot_is_skipped(conn):
    _sector_snapshot(conn)
    body, codes = review.build(conn, ["看半导体是否翻红"], 20261127, targets=["new_qtxy"])
    assert "半导体" not in body and "new_qtxy" in codes


def test_named_sectors_outrank_the_raw_target(conn):
    """正文点名的板块优先于 `target` 字段（v0.2.241）。

    2026-12-15 收盘补答实测：13 条未跑成闹钟的 `target` 里有 5 个板块
    （交通运输/上海本地/黄河三角/电商概念/碳中和），正文点名的却是
    华为海思/电子器件/科创50/华为鸿蒙/信息安全——按 target 优先只答上 1 个
    用户问到的问题。用户看到的是正文，点名优先。"""
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO snapshot_cache(scope, as_of, payload)"
            " VALUES ('sector', '2026-11-27T15:05:00+08:00', ?)",
            (json.dumps({"rows": [
                {"code": "new_qtxy", "name": "其它行业", "chg": -0.42, "members": 12},
                {"code": "new_slzp", "name": "塑料制品", "chg": 1.23, "members": 30},
                {"code": "new_dzqz", "name": "电子器件", "chg": -3.74, "members": 80},
                {"code": "new_hgss", "name": "化工行业", "chg": 0.51, "members": 60},
                {"code": "new_jdly", "name": "酒店旅游", "chg": 2.10, "members": 40}]}),))
    note = ("看塑料制品、电子器件能否翻红，化工行业是否放量，酒店旅游是否续涨；"
            "电子器件又提到一次")
    body, codes = review.build(conn, [note], 20261127, targets=["new_jdly"])
    assert "电子器件 板块" in body, "点名频次最高的板块应排第一"
    assert "塑料制品 板块" in body or "酒店旅游 板块" in body, "点名的板块没拿到名额"
    assert body.count("板块") == 3, f"板块只该占 3 个名额：{body!r}"
