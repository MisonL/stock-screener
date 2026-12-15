"""推送计数的单一出口（计划 Task 7 建 `channel_b_today`，Task 12 扩展）。

**口径只有一份**：batch1 的 `Dispatcher`、batch2 的注意力层、`/api/status` 都从这里
取数。任何一处另写一份 SQL，迟早出现「阈值被自己写出的 suppressed 行抬高」的正反馈。

三条共用规则：
- **只认 `status IN ('pending','accepted')`**：`suppressed` / `failed` 不是「已推」。
  把被压的算成已推，暴跌日写满 60 条被压行后后续全部熔断——「越压越压」。
- **第二段不是新通知**：它是同一 `seq_id` 的更新，用 `exclude_segments=(2,)` 排除。
- **确认卡/确认审计行不是通知**：交互卡与留痕行，用 `exclude_kinds` 排除。
"""
from __future__ import annotations

from dataclasses import dataclass

PUSHED_STATUS = ("pending", "accepted")
NON_PUSH_KINDS = ("confirm_card", "confirm_result")
#: 不占**推送总上限**（`notify.daily_cap`）的行。交互卡与审计行不是推送；
#: 运维通知（`agent_note_ops`）按设计豁免——但原来只豁免"它自己被挡"，
#: 没有豁免"它占名额"：59 条行情 + 1 条运维之后，`pushed_today` 数到 60，
#: 下一条 P1 被 dispatcher 压掉（v0.2.228，独立评审）。
QUOTA_EXEMPT_KINDS = (*NON_PUSH_KINDS, "agent_note_ops")
CHANNEL_A_KINDS = ("breakout", "breakdown")
#: 通道 B 便签的两种 kind。行情便签占额度；运维通知（收盘清扫、放弃回访、
#: 满额提示）不占——但两者共用一套 seq 编号，撞号会让 ntfy 把新通知当成
#: 旧消息的更新，所以 `agent_notes_today()` 必须把两种都数上。
AGENT_NOTE_KINDS = ("agent_note", "agent_note_ops")


@dataclass
class PushRow:
    """`push_log` 的一行。**必须含 `event_id`**：`.agent_note` 要「对原条发第二段」时
    靠它定位第一段——拿不到 event_id 就只能新开一条，用户会看到两条重复提醒。"""

    id: int
    ts: str
    code: str | None
    kind: str
    level: str
    seq_id: str
    segment: int
    status: str
    trade_date: int
    event_id: int | None


def _rows(conn, sql: str, params) -> list[PushRow]:
    return [PushRow(id=r[0], ts=r[1], code=r[2], kind=r[3], level=r[4], seq_id=r[5],
                    segment=r[6], status=r[7], trade_date=r[8], event_id=r[9])
            for r in conn.execute(sql, params).fetchall()]


def default_morning_cap(total: int) -> int:
    """缺键时的上午封顶：**一半多一点**（15 → 8），与 `config/agent.yaml` 一致。

    2026-12-10 生产核实：站点 `agent.yaml` 是保留文件、没有这个键，而
    `load_config()` 不会用 `_EMPTY_AGENT` 补齐——原来 `getattr(..., total)`
    的回落等于"完全不预留"，与 v0.2.215 写下的说明相反，上午封顶一直没生效。

    显式配 `0` 仍然表示不预留（那是运维的选择，不是缺键）。
    """
    total = max(0, int(total))
    return min(total, total // 2 + 1) if total else 0


def channel_b_morning_cap(agent_cfg, total: int) -> int:
    """上午（13:00 前）实际可用的通道 B 条数。**算法只有一份**（v0.2.230）。

    - 缺键 → `default_morning_cap(total)`（15 → 8）；
    - 显式配 `0` 或负数 → 不预留，退回 `total`（那是运维的选择）；
    - 配坏值（`None` / 文本）→ 读失败，退回 `total`：宁可多发，
      也不能因为配置写错把盯盘的开口能力关掉；
    - 无论配多少，**永远不超过 `total`**。

    原来 `agent/main.py::_morning_cap` 与 `agent/push.py::agent_note` 各写一遍同样的
    判断（两处恰好等价），上下文再要显示「今天最多还能兑现几条回访」就是第三份——
    三份迟早分家，分家的表现是「告诉模型还能排，push 侧把它丢掉」。
    """
    total = max(0, int(total))
    try:
        val = int(getattr(agent_cfg, "channel_b_morning_cap", default_morning_cap(total)))
    except (TypeError, ValueError):
        return total
    if val <= 0:
        return total
    return min(val, total)


def default_reopen_cap(total: int) -> int:
    """13:00-14:00 相对上午**再多**放几条的缺键默认值：上午剩下的一半（15 → 3）。

    为什么要有这一段（v0.2.242，2026-12-15 生产实测）：上午封顶上线后
    （12-11 起），每天 15 条都在 **13:06 / 13:17 / 13:22** 就打满，
    之后到 15:00 一条便签都没有；当天 `agent.cap_skip.alarm_ticks` 记了
    **6691** 次——闹钟轮询被 `_channel_b_full` 全挡，13 条回访只能留到
    15:05 的收盘汇总里认账。尾盘（14:00-15:00）恰恰是「守没守住」见分晓的时段。

    15 条按 8（上午）+ 3（午后开盘）+ 4（尾盘）分：上午和午后开盘都很密，
    但尾盘那 4 条是唯一能当场回答问题、而不是事后认账的额度。
    """
    total = max(0, int(total))
    return max(0, total - default_morning_cap(total)) // 2


def channel_b_reopen_cap(agent_cfg, total: int) -> int:
    """13:00-14:00 相对上午**再多**放几条。

    - 缺键 → `default_reopen_cap(total)`（15 → 3）；
    - 显式配 `0` 或负数 → 不为尾盘预留，午后开盘即可用完 `total`（运维的选择）；
    - 配坏值（`None` / 文本）→ 读失败，用默认值；
    - 无论配多少，**永远不超过 `total`**。
    """
    total = max(0, int(total))
    try:
        val = int(getattr(agent_cfg, "channel_b_reopen_cap", default_reopen_cap(total)))
    except (TypeError, ValueError):
        return default_reopen_cap(total)
    if val <= 0:
        return total
    return min(total, val)


def channel_b_window_cap(agent_cfg, total: int, hour: int) -> int:
    """此刻通道 B 允许的**累计**条数（一天口径）。**窗口只有这一份定义**。

    三个窗口（v0.2.242）：

    - `hour < 13`      → 上午封顶（`channel_b_morning_cap`）
    - `13 <= hour < 14` → 上午封顶 + 午后开盘增量（`channel_b_reopen_cap`）
    - `hour >= 14`     → 日上限

    原来「13:00 前收紧到 morning_cap」这个判断在 `agent/main.py::_channel_b_full`、
    `agent/push.py::agent_note`、`agent/schedule.py::followup_room` 各写一遍；
    再加一个窗口就会变成 6 份。这里收成一处，三处都只调这一个函数——
    分家的表现是「闸门说还能发、推送侧把它丢掉」。
    """
    total = max(0, int(total))
    if hour < 13:
        return channel_b_morning_cap(agent_cfg, total)
    if hour < 14:
        return min(total, channel_b_morning_cap(agent_cfg, total)
                   + channel_b_reopen_cap(agent_cfg, total))
    return total


_COLS = "id, ts, code, kind, level, seq_id, segment, status, trade_date, event_id"


def recent_independent_push(conn, code: str, kind: str | None = None,
                            minutes: int = 30, now=None) -> PushRow | None:
    """该 code 最近 `minutes` 分钟内的**独立**推送（`segment=1`）。

    **`kind` 必须由调用方传**：只按 code 查会把「同一票先突破后跌破」误判成重复，
    把新事实压掉——那正是用户最需要看到的那条。
    """
    clock_now = now if now is not None else _now()
    since = clock_now.timestamp() - minutes * 60
    sql = (f"SELECT {_COLS} FROM push_log WHERE code = ? AND segment = 1"
           " AND status IN ('pending','accepted') AND ts >= ?")
    params: list = [code, _iso(since, clock_now)]
    if kind is not None:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY ts DESC, id DESC LIMIT 1"
    rows = _rows(conn, sql, params)
    return rows[0] if rows else None


def pushed_today(conn, kinds=None, channel: str | None = None, exclude_segments=(),
                 exclude_kinds=(), day: int | None = None) -> int:
    """当天**新通知**条数（按 `seq_id` 去重：合并批每只一行，按行数算会提前熔断）。

    `channel`：`'A'` → 策略层信号、`'B'` → 其余；`None` → 不按通道过滤。
    `push_log` 没有 `channel` 列，通道只能由 `kind` 判定。
    """
    today = day if day is not None else _today()
    sql = "SELECT count(DISTINCT seq_id) FROM push_log WHERE trade_date = ?"
    params: list = [today]
    sql += " AND status IN ('pending','accepted')"
    if channel == "A":
        sql += f" AND kind IN ({','.join('?' * len(CHANNEL_A_KINDS))})"
        params.extend(CHANNEL_A_KINDS)
    elif channel == "B":
        sql += f" AND kind NOT IN ({','.join('?' * len(CHANNEL_A_KINDS))})"
        params.extend(CHANNEL_A_KINDS)
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        params.extend(kinds)
    if exclude_kinds:
        sql += f" AND kind NOT IN ({','.join('?' * len(exclude_kinds))})"
        params.extend(exclude_kinds)
    if exclude_segments:
        sql += f" AND segment NOT IN ({','.join('?' * len(exclude_segments))})"
        params.extend(exclude_segments)
    return int(conn.execute(sql, params).fetchone()[0])


def last_agent_note_at(conn, day: int | None = None) -> str | None:
    """今天最后一条**已发出的行情便签**时间（无则 `None`）。

    与 `channel_b_today()` 同一口径（`agent_note` / `segment=1` / pending|accepted）：
    计数与间隔判断必须看同一批行，否则"算进去但不算间隔"会让节流忽紧忽松。
    **运维通知（`agent_note_ops`）不算**：它们不占行情额度，也不该把用户
    真正需要看的行情提醒静默 45 秒（v0.2.227，评审 P1）。
    """
    today = day if day is not None else _today()
    row = conn.execute(
        "SELECT max(ts) FROM push_log WHERE kind = 'agent_note' AND segment = 1"
        " AND trade_date = ? AND status IN ('pending','accepted')", (today,)).fetchone()
    return str(row[0]) if row and row[0] else None


def channel_b_today(conn, day: int | None = None) -> int:
    """今天**已推出去的**通道 B 条数（决定 B9/D8）。

    只计：`kind='agent_note'`、`segment=1`、`status IN ('pending','accepted')`。

    - `segment` 列是 `NOT NULL DEFAULT 1`，不存在 NULL，「NULL 或 1」是无效条件；
    - 被压（`suppressed`）与失败（`failed`）的行**不算已推**：把它们算进来，阈值会被
      自己写出的 suppressed 行越抬越高，形成「越压越压」的正反馈；
    - 模板通道 A 与第二段（`segment=2`）不计入。
    """
    today = day if day is not None else _today()
    row = conn.execute(
        "SELECT count(*) FROM push_log WHERE kind = 'agent_note' AND segment = 1"
        " AND trade_date = ? AND status IN ('pending','accepted')", (today,)).fetchone()
    return int(row[0]) if row else 0


def agent_notes_today(conn, day: int | None = None) -> int:
    """今天写过的便签条目数（**含被压的、含运维通知**）：`seq_id` 的 `n` 用它的下一号。

    与 `channel_b_today` 口径不同是有意的：序号必须单调且**跨 kind 唯一**，
    否则被压条目会撞号，运维通知也会和行情便签撞号——ntfy 会按同一 seq
    覆盖消息，用户看到的是两条通知互相顶掉。
    """
    today = day if day is not None else _today()
    marks = ",".join("?" * len(AGENT_NOTE_KINDS))
    row = conn.execute(
        f"SELECT count(*) FROM push_log WHERE kind IN ({marks}) AND trade_date = ?",
        (*AGENT_NOTE_KINDS, today)).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------- 内部


def _now():
    """**只为测试方便**的默认值。生产路径一律显式传 `now` / `day`。

    这里默认走 `SystemClock` 是唯一可接受的写法（policy 没有注入时钟的口子），
    代价是：凡是拿 `FixedClock` 的调用方，**必须显式传 day**，否则「今天」会
    与业务时钟差一天，日熔断与通道 B 计数全部错位。
    """
    from core.clock import SystemClock

    return SystemClock().now()


def _today() -> int:
    from core.clock import SystemClock

    return SystemClock().today()


def _iso(epoch: float, now) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(epoch, tz=now.tzinfo).isoformat()
