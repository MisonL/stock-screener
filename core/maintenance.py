"""维护模式的**唯一**判定入口（v0.2.209）。

原来 `job_state('maintenance.flag') == '1'` 在三个地方各查各的
（`jobs/main.py`、`api/watchdog.py`、`api/routes.py`），而且**没有失效时间**：
置位之后 jobs 与 watchdog 的所有告警一律静默，忘清就是无限期 P0 失明。

现在统一成两条记录：

- `maintenance.flag`  = `'1'`   开/关（保持原语义，手工置位仍然有效）
- `maintenance.until` = ISO 时刻  到期时间

**没有 `until` 的老标记会被补一个 TTL**，而不是继续无限期生效——
这是自愈，不是破坏：默认 6 小时，足够一次回填/演练，短到不会忘记。

到期后判定自动变为"维护结束"，并写一条 `maintenance.expired_at`，
让状态页和日志都能回答"告警是什么时候恢复的"。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

#: 没写 `until` 时按这个时长兜底。回填全市场约 2-3 小时，6 小时留了余量。
DEFAULT_HOURS = 6.0

_SH, _CN = "Asia/Shanghai", timezone(timedelta(hours=8))


def _get(conn, name: str) -> str | None:
    row = conn.execute("SELECT value FROM job_state WHERE name = ?", (name,)).fetchone()
    return None if row is None else str(row[0])


def _put(conn, name: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, ?)", (name, value))


def _parse(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None                       # 坏值当"没有"，走兜底 TTL，不静默无限期
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=_CN)


def is_on(conn, clock) -> bool:
    """维护模式是否**此刻**生效。到期的标记会被自动结束。"""
    if _get(conn, "maintenance.flag") != "1":
        return False
    now = clock.now()
    until = _parse(_get(conn, "maintenance.until"))
    if until is None:
        # 老标记（没有 until）：补一个从"现在"起算的 TTL，宁可多给一次窗口，
        # 也不能让它继续无限期压着所有告警。
        until = now + timedelta(hours=DEFAULT_HOURS)
        _put(conn, "maintenance.until", until.isoformat())
        conn.commit()
        return True
    if now >= until:
        clear(conn, clock, expired=True)
        return False
    return True


def set_on(conn, clock, hours: float = DEFAULT_HOURS) -> datetime:
    """开启维护模式 `hours` 小时，返回到期时刻。"""
    until = clock.now() + timedelta(hours=float(hours))
    _put(conn, "maintenance.flag", "1")
    _put(conn, "maintenance.until", until.isoformat())
    conn.commit()
    return until


def clear(conn, clock, *, expired: bool = False) -> None:
    """关闭维护模式；`expired=True` 表示是到期自动结束，留痕备查。"""
    _put(conn, "maintenance.flag", "0")
    conn.execute("DELETE FROM job_state WHERE name = 'maintenance.until'")
    if expired:
        _put(conn, "maintenance.expired_at", clock.now().isoformat())
    conn.commit()


def remaining_hours(conn, clock) -> float | None:
    """还剩几小时；未开启或没有 until 返回 None。状态页用来提示"还有多久恢复"。"""
    until = _parse(_get(conn, "maintenance.until"))
    if until is None:
        return None
    return max(0.0, (until - clock.now()).total_seconds() / 3600.0)
