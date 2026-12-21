"""**通道 B 满了就不该再调模型**（v0.2.190，生产实测的浪费）。

`agent_note` 的日上限（`channel_b_daily_cap`=15）是在**生成完文本之后**才检查的。
而心跳/闹钟回合的便签永远 `critical=False`（`_finalize` 没有事件时
`_is_critical(None)` 恒为 False），所以额度一满，它们每一次都是
"花钱生成、立刻丢掉"。

2026-12-01 生产实测：174 个开口回合只有 16 条落地；第 16 条发出后仍有
**93 个**开口回合（45 心跳 + 40 闹钟 + 8 事件）在空转，
每次约 14.4k 输入 + 312 输出 token。
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.helpers import SH


class _Clock:
    def __init__(self, when):
        self._when = when

    def now(self):
        return self._when

    def today(self):
        return int(self._when.strftime("%Y%m%d"))


def _boss(conn, cap=15, when=None):
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(
        conn=conn,
        cfg=SimpleNamespace(agent=SimpleNamespace(channel_b_daily_cap=cap)))
    b.clock = _Clock(when or datetime(2026, 12, 1, 14, 0, tzinfo=SH))
    return b


def _note(conn, seq, status="accepted", segment=1, day=20261201):
    with conn:
        conn.execute(
            "INSERT INTO push_log(ts, kind, level, seq_id, segment, body, status, trade_date)"
            " VALUES ('2026-12-01T10:00:00+08:00','agent_note','P2',?,?,?,?,?)",
            (seq, segment, "x", status, day))


def test_gate_opens_only_after_cap(conn):
    b = _boss(conn, cap=15)
    for i in range(14):
        _note(conn, f"s{i}")
    assert b._channel_b_full() is False, "还没满就拦，会把正常盯盘关掉"
    _note(conn, "s15")
    assert b._channel_b_full() is True, "满 15 条后没有拦住，会继续白烧 token"


def test_suppressed_rows_do_not_count(conn):
    """被压/失败的行不算已推：否则"越压越压"，额度被自己的审计行吃掉。"""
    b = _boss(conn, cap=3)
    _note(conn, "a")
    for i in range(10):
        _note(conn, f"x{i}", status="suppressed")
    assert b._channel_b_full() is False


def test_segment_2_does_not_count(conn):
    """第二段是同一 seq 的更新，不占额度。"""
    b = _boss(conn, cap=2)
    _note(conn, "a")
    for i in range(5):
        _note(conn, "a", segment=2)
    assert b._channel_b_full() is False


def test_gate_fails_open_on_broken_config(conn):
    """读不到配置就**不拦**：宁可多花，也不能因为读配置失败把盯盘关掉。"""
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(conn=conn, cfg=SimpleNamespace(agent=SimpleNamespace()))
    b.clock = _Clock(datetime(2026, 12, 1, 14, 0, tzinfo=SH))
    assert b._channel_b_full() is False


def test_cap_skip_is_recorded_as_a_turn(conn):
    """跳过必须落 `agent_turn`：`api/watchdog` 的 `agent_stalled` 看的是
    "有没有新回合行"，不落库会误报 P1。"""
    b = _boss(conn, cap=1)
    _note(conn, "a")
    b._record_cap_skip(b.clock.now(), wake_kind="heartbeat")
    row = conn.execute(
        "SELECT wake_kind, decision, why FROM agent_turn ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == "heartbeat" and row[1] == "silent"
    assert "通道 B 日上限已满" in row[2]
    n = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.heartbeat.20261201'").fetchone()
    assert n is not None and int(n[0]) == 1


def test_heartbeat_and_alarm_both_gated():
    """结构化守卫：心跳与闹钟两条路径必须在**调模型之前**判断。"""
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    assert src.count("self._channel_b_full()") >= 2, "只接了一条路径"
    # 心跳：cap 判断必须在 `_run(self._trigger("heartbeat"` 之前
    # v0.2.227 起调用包进 `asyncio.to_thread(self._record_cap_skip, now, ...)`，
    # 字符串里不再有 `_cap_skip(now` 这个形状；按 wake_kind 定位。
    hb = src.index('wake_kind="heartbeat"')
    run_hb = src.index('await self._run(self._trigger("heartbeat"')
    assert hb < run_hb, "心跳的闸门放在了调模型之后，等于没接"


def test_alarm_skip_must_not_flood_agent_turn(conn):
    """**闹钟跳过不能写明细行**（v0.2.190，codex 评审发现）。

    闹钟是 2 秒轮询的，额度满时 `due_alarms()` 一直返回同一批。若每次写一行
    `agent_turn`，一小时 1800 行，会越过 `api/watchdog.py` 的
    `AGENT_TURN_CHURN_PER_HOUR = 1000`，**直接误报 P1 agent_churn**。
    """
    b = _boss(conn, cap=1)
    _note(conn, "a")
    for _ in range(50):          # 模拟 100 秒的轮询
        b._record_cap_skip(b.clock.now(), wake_kind="alarm", count_only=True)
    n = conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0]
    assert n == 0, f"闹钟跳过写了 {n} 行明细，会触发 agent_churn 误报"
    # 但计数必须有
    # **计数键必须与心跳区分**：闹钟是轮询次数，不是省下的模型调用次数。
    got = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.alarm_ticks.20261201'").fetchone()
    # v0.2.213：计数改为**有界缓冲**（每 20 次或每 60 秒落库），所以不再逐次精确。
    # 50 次轮询 = 首写 1 + 第 21 次写 20 + 第 41 次写 20 = 41，余 9 次仍在缓冲里。
    # 这条用例真正要钉的是上面 `agent_turn` 必须为 0 行；计数只要求"量级不失真"。
    assert got is not None and 41 <= int(got[0]) <= 50, f"量级失真：{got}"
    hb = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.heartbeat.20261201'").fetchone()
    assert hb is None, '闹钟轮询不该计进心跳的省下调用计数'


def test_heartbeat_skip_still_leaves_a_trace(conn):
    """心跳是分钟级，写明细是对的——否则"回合变少"无从解释。"""
    b = _boss(conn, cap=1)
    _note(conn, "a")
    b._record_cap_skip(b.clock.now(), wake_kind="heartbeat")
    assert conn.execute("SELECT count(*) FROM agent_turn").fetchone()[0] == 1


def test_alarm_skip_uses_count_only_in_source():
    """结构化守卫：闹钟那处必须传 count_only=True。"""
    import pathlib

    src = pathlib.Path("agent/main.py").read_text(encoding="utf-8")
    i = src.index('wake_kind="alarm", count_only=True')
    j = src.index("_channel_b_full()")
    assert i > j, "闹钟的 cap_skip 调用点不在闸门之后"


def test_cap_skip_counter_is_bounded_but_not_inflated(conn):
    """计数改为**有界缓冲**（v0.2.213）：每 20 次或每 60 秒落库一次。

    实测每次 UPSERT 2.31 ms，闹钟 2 秒轮询在额度满时全天要写约 10800 次
    = 25 秒的共享写锁时间 + 一万个事务。这个键唯一的消费者是回访文案里的
    「被额度挡住」，只需要"被挡过"和量级，不需要 2 秒精度。

    所以契约变成：**不多报、不漏报超过一个缓冲窗口**。这里钉住三条：
    首调用立刻可见；60 次轮询最多 60 次、且至少落库 3 次（1 + 20 + 40）；
    绝不允许把没发生的次数写进去。
    """
    b = _boss(conn, cap=1)
    _note(conn, "a")
    now = b.clock.now()
    for _ in range(60):
        b._record_cap_skip(now, wake_kind="alarm", count_only=True)
    got = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.alarm_ticks.20261201'").fetchone()
    assert got is not None, "首调用就该落一条，让「被挡过」马上可见"
    n = int(got[0])
    assert 1 <= n <= 60, f"计数越界：{n}"
    assert n >= 41, f"落库次数太少（{n}），量级已经失真"


def test_cap_skip_never_overcounts(conn):
    """**不许虚报**：只调了 3 次，就不能写出大于 3 的数。"""
    b = _boss(conn, cap=1)
    _note(conn, "a")
    for _ in range(3):
        b._record_cap_skip(b.clock.now(), wake_kind="alarm", count_only=True)
    got = conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.alarm_ticks.20261201'").fetchone()
    assert int(got[0]) <= 3


def test_cap_skip_flushes_after_time_gap(conn):
    """超过 60 秒没落库就必须把攒下的写进去，不能让计数只留在内存里。"""
    b = _boss(conn, cap=1)
    _note(conn, "a")
    t0 = b.clock.now()
    for _ in range(5):
        b._record_cap_skip(t0, wake_kind="alarm", count_only=True)
    first = int(conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.alarm_ticks.20261201'"
    ).fetchone()[0])
    assert first == 1, "5 次里只该落 1 次（其余在缓冲窗口内）"
    # 本地 `_Clock` 没有 advance，直接推进内部时刻
    b.clock._when = t0 + timedelta(seconds=61)
    b._record_cap_skip(b.clock.now(), wake_kind="alarm", count_only=True)
    second = int(conn.execute(
        "SELECT value FROM job_state WHERE name='agent.cap_skip.alarm_ticks.20261201'"
    ).fetchone()[0])
    assert second == 6, f"跨过 60 秒后应把攒下的 5 次一起落库，实得 {second}"


# ---- 上午要给下午留额度（v0.2.215）------------------------------------------
#
# 2026-12-07 实测：15 条名额在 09:2x 那几分钟全用光，之后 2854 次闹钟轮询全被挡，
# 下午 13:00-15:00 一条提示都发不出去，用户到 15:05 才知道。


def _morning_boss(conn, cap=15, morning=8, when=None):
    b = _boss(conn, cap=cap, when=when or datetime(2026, 12, 1, 10, 0, tzinfo=SH))
    b.deps.cfg.agent.channel_b_morning_cap = morning
    return b


def test_morning_cap_blocks_before_noon(conn):
    """上午只用掉 8 条就算满——剩下 7 条留给下午。"""
    b = _morning_boss(conn, cap=15, morning=8, when=datetime(2026, 12, 1, 10, 0, tzinfo=SH))
    for i in range(8):
        _note(conn, f"m{i}")
    assert b._channel_b_full() is True, "上午 8 条已满却没拦住，下午会被继续吃掉"


def test_morning_cap_does_not_block_afternoon(conn):
    """下午回到 15 条总量：8 条不该拦住下午的行情。"""
    b = _morning_boss(conn, cap=15, morning=8, when=datetime(2026, 12, 1, 14, 0, tzinfo=SH))
    for i in range(8):
        _note(conn, f"a{i}")
    assert b._channel_b_full() is False, "下午被上午的小上限误拦，等于把额度白扔"


def test_morning_cap_never_exceeds_total(conn):
    """配置写成比总量还大时不能突破总量。"""
    b = _morning_boss(conn, cap=5, morning=99, when=datetime(2026, 12, 1, 10, 0, tzinfo=SH))
    assert b._morning_cap(5) == 5


def test_morning_cap_zero_means_no_reserve(conn):
    """`channel_b_morning_cap: 0` 退回老行为（上午也用满总量）。"""
    b = _morning_boss(conn, cap=15, morning=0, when=datetime(2026, 12, 1, 10, 0, tzinfo=SH))
    assert b._morning_cap(15) == 15


def test_missing_morning_cap_key_defaults_to_half_plus_one(conn):
    """站点 agent.yaml 缺键时默认预留：15 → 8（2026-12-10 生产核实缺键）。

    `_morning_cap` 的 docstring 一直写着"默认一半多一点（15 → 8）"，
    但 `getattr(..., total)` 的回落是"不预留"——两处对不上。
    """
    b = _boss(conn, cap=15, when=datetime(2026, 12, 1, 10, 0, tzinfo=SH))
    assert b._morning_cap(15) == 8, "缺键时没有预留上午额度，注释说的默认值没生效"
    for i in range(8):
        _note(conn, f"d{i}")
    assert b._channel_b_full() is True, "上午 8 条用完后没有拦住"


def test_cap_skip_and_give_up_are_offloaded_from_the_loop():
    """满额通知与放弃回访都含推送，必须在工作线程里跑（v0.2.227，评审 P1）。

    `ntfy.publish` 默认超时 10 秒。`_record_cap_skip` 挂在 2 秒一轮的 `_once()`
    上：额度一满，每轮都可能同步发一条满额通知，主循环被拖住，
    心跳/闹钟/事件一起停摆。`_flush_give_up` 同类。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/main.py").read_text(encoding="utf-8"))
    once = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_once")
    threaded = set()
    for node in ast.walk(once):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "to_thread"):
            continue
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Attribute):
            threaded.add(first.attr)
    for name in ("_record_cap_skip", "_flush_give_up"):
        assert name in threaded, (
            f"{name} 仍在事件循环里同步推送（ntfy 一次可阻塞 10 秒），没放 asyncio.to_thread")


def test_cap_exhausted_is_announced_once(conn):
    """当天第一次被挡时发一条豁免通知；同一天不再重复。"""
    b = _morning_boss(conn)
    pushed = []

    class _Pusher:
        def agent_note(self, decision, *_a, **_k):
            pushed.append(decision.body)
            return "seq-1"

    b.deps.pusher = _Pusher()
    now = b.clock.now()
    for _ in range(5):
        b._record_cap_skip(now, wake_kind="alarm", count_only=True)
    assert len(pushed) == 1, f"应只通知一次，实际 {len(pushed)} 次"
    # v0.2.226 起键按半天分（`.am`/`.pm`），上午的文案说的是上午额度，
    # 不再谎称"今天 15 条用完"——那会误导用户以为下午没推送了。
    assert "上午" in pushed[0] and "8 条" in pushed[0]
    assert "15 条名额已用完" not in pushed[0]


def test_cap_exhausted_notice_retries_when_send_fails(conn):
    """发送失败不能写幂等键：否则库里记着"通知过"，用户什么都没收到。"""
    b = _morning_boss(conn)
    calls = []

    class _Pusher:
        def agent_note(self, decision, *_a, **_k):
            calls.append(1)
            return None                      # 发送失败

    b.deps.pusher = _Pusher()
    now = b.clock.now()
    b._record_cap_skip(now, wake_kind="alarm", count_only=True)
    b.clock._when = datetime(2026, 12, 1, 10, 2, tzinfo=SH)
    b._record_cap_skip(b.clock.now(), wake_kind="alarm", count_only=True)
    assert len(calls) >= 2, "发送失败后没有重试，通知永远到不了"
    # v0.2.227 补：键已按半天拆成 `.am`/`.pm`，原来只查写死的旧键，
    # 断言恒真——发送失败却写了 `.am` 也照样绿。
    row = conn.execute(
        "SELECT 1 FROM job_state WHERE name LIKE 'agent.cap_notice.%'").fetchone()
    assert row is None, "发送失败却写了幂等键"


def test_reopen_window_keeps_room_for_the_close(conn):
    """13:00-14:00 单独封顶：第 11 条之后闸门就关，留 4 条给 14:00-15:00。

    2026-12-15 生产：上午封顶上线后每天 15 条都在 13:06/13:17/13:22 打满，
    之后到收盘闹钟轮询被挡了 6691 次，13 条回访只能留到 15:05 汇总里认账。
    """
    b13 = _boss(conn, cap=15, when=datetime(2026, 12, 1, 13, 30, tzinfo=SH))
    for i in range(10):
        _note(conn, f"r{i}")
    assert b13._channel_b_full() is False, "午后开盘还有 1 条，不该提前关闸"
    _note(conn, "r10")
    assert b13._channel_b_full() is True, "午后开盘的 11 条打满后没关闸，尾盘额度会被吃掉"

    b14 = _boss(conn, cap=15, when=datetime(2026, 12, 1, 14, 5, tzinfo=SH))
    assert b14._channel_b_full() is False, "14:00 后应恢复可用额度"
    for i in range(4):
        _note(conn, f"c{i}")
    assert b14._channel_b_full() is True, "日上限 15 条仍要生效"


def test_reopen_window_ignores_a_zero_reserve(conn):
    """运维把 channel_b_reopen_cap 配成 0 = 不为尾盘预留，13:00 后即可用完总量。"""
    b = _boss(conn, cap=15, when=datetime(2026, 12, 1, 13, 30, tzinfo=SH))
    b.deps.cfg.agent.channel_b_reopen_cap = 0
    for i in range(14):
        _note(conn, f"z{i}")
    assert b._channel_b_full() is False
    _note(conn, "z14")
    assert b._channel_b_full() is True
