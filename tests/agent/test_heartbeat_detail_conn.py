"""心跳线程取 `detail` 不得复用主循环的共享连接。

生产实测 2026-12-18 11:28:16，agent 日志：

```
WARNING agent 读预算余额失败（本轮按不可用处理）
  File "/app/agent/main.py", line 612, in _budget_exhausted_now
    rem_in, rem_out = self.deps.budget.remaining()
  File "/app/llm/budget.py", line 66, in _row
    return self.conn.execute(
sqlite3.InterfaceError: bad parameter or other API misuse
```

根因：`main()` 传给 `Heartbeat` 的 `detail_provider` 调的是
`boss._budget_exhausted_now()` / `boss._budget_unavailable()`，两者读的都是
主循环那条共享连接（`deps.conn` / `deps.budget.conn`）。而心跳是**独立 OS 线程**
（`agent/heartbeat.py` 的 `threading.Thread`，30 秒一次），与主循环线程、
`asyncio.to_thread` 的工作线程同时用同一条连接跑同一句 SQL——`check_same_thread=False`
只是关掉「同线程检查」，并没有把连接变成线程安全的。

后果不是"少一条日志"：`_budget_exhausted_now()` 读失败时 fail-closed 返回 True，
于是那一拍心跳往 `service_heartbeat.detail` 写下 `budget_exhausted: true`，
而 `api/watchdog.py` 正是用这个字段**静音** `agent_stalled` 与 `llm_down`
（额度用完是预期停止）——一次偶发竞态就能把真卡死的告警关掉 30 秒。

测试怎么把偶发竞态变成必现：主循环那条连接用 `check_same_thread=True` 建
（属于建它的那个线程），别的线程一碰就抛 `ProgrammingError`；同时
`conn_factory` 每次返回**新**连接（与生产 `make_conn_factory` 一致）。
于是「provider 复用共享连接」必然报错，而「provider 自己开连接」必然通过。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime

import pytest

from tests.agent.test_shadow_and_drill import _cfg
from tests.helpers import SH

T0 = datetime(2026, 10, 30, 10, 0, tzinfo=SH)


class _Stop(Exception):
    pass


class _FakeNtfy:
    def __init__(self, *a, **k):
        pass


class _FakeHeartbeat:
    """只截获构造参数：`start()` 直接抛，进程不真跑起来。"""

    def __init__(self, conn_factory, service="agent", every_s=30,
                 detail_provider=None, clock=None):
        _SEEN["detail_provider"] = detail_provider

    def start(self):
        raise _Stop


_SEEN: dict = {}


def _boot(tmp_path, monkeypatch, factory, *, budget_agent=None):
    from agent import main as agent_main

    _SEEN.clear()
    monkeypatch.setenv("NTFY_TOKEN", "dummy")
    monkeypatch.setattr(agent_main, "Heartbeat", _FakeHeartbeat, raising=False)
    monkeypatch.setattr("notify.ntfy.NtfyClient", _FakeNtfy)
    monkeypatch.setattr("mcp.westock.WestockMcp", lambda: None)
    monkeypatch.setattr("core.db.make_conn_factory", lambda **k: factory)
    monkeypatch.setattr("core.config.load_config",
                        lambda *a, **k: _cfg(shadow=True, budget_agent=budget_agent))
    from core.clock import FixedClock

    with pytest.raises(_Stop):
        agent_main.main(conn_factory=factory, clock=FixedClock(T0))
    return _SEEN["detail_provider"]


def _factory_for(db_path):
    """生产口径的连接工厂：每次一条**新**连接。"""

    def factory():
        conn = sqlite3.connect(db_path, check_same_thread=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    return factory


def _call_from_other_thread(provider) -> dict:
    out: dict = {}

    def beat():
        try:
            out["detail"] = provider()
        except BaseException as exc:                       # noqa: BLE001
            out["error"] = repr(exc)

    t = threading.Thread(target=beat)
    t.start()
    t.join(timeout=15)
    assert not t.is_alive(), "detail_provider 在心跳线程里卡住了"
    return out


def test_beat_detail_does_not_use_the_shared_connection(tmp_path, monkeypatch):
    """额度明明没用完，心跳线程取 detail 也不能报 `budget_exhausted: true`。

    现状（红）：provider 走 `deps.conn`，在别的线程上抛错 →
    `_budget_exhausted_now()` fail-closed 返回 True → 两个标记都是 True，
    于是 watchdog 会把 `agent_stalled` / `llm_down` 静音。
    """
    provider = _boot(tmp_path, monkeypatch, _factory_for(tmp_path / "hb.db"))
    out = _call_from_other_thread(provider)
    assert "error" not in out, f"provider 在心跳线程里抛错：{out.get('error')}"
    assert out["detail"] == {"budget_exhausted": False, "budget_write_failed": False}, (
        "心跳线程读了主循环的共享连接：读失败被当成「额度用完」，会静音卡死告警")


def test_beat_detail_still_reports_a_spent_budget(tmp_path, monkeypatch):
    """修完不能变成"恒 False"：库里的额度真用完时，照旧要报出来。"""
    db = tmp_path / "spent.db"
    seed = sqlite3.connect(db)
    seed.row_factory = sqlite3.Row
    from core.db import migrate

    migrate(seed)
    day = int(T0.strftime("%Y%m%d"))
    # **有限上限**：仓库默认 `llm.budget.agent` 现在是 `[0, 0]` = 不限（v0.2.256），
    # 拿默认值写满 `llm_budget` 在"不限"语义下根本判不出耗尽。这里自己钉一个。
    limits = (300_000, 40_000)
    seed.execute("INSERT OR REPLACE INTO llm_budget(day, pool, tokens_in, tokens_out)"
                 " VALUES (?, 'agent', ?, ?)", (day, limits[0], limits[1]))
    seed.commit()
    seed.close()

    provider = _boot(tmp_path, monkeypatch, _factory_for(db), budget_agent=limits)
    out = _call_from_other_thread(provider)
    assert "error" not in out, f"provider 在心跳线程里抛错：{out.get('error')}"
    assert out["detail"]["budget_exhausted"] is True, "额度用完要报给 watchdog 去静音停摆告警"


def test_beat_detail_reports_write_failed_separately(tmp_path, monkeypatch):
    """记账写库坏了要和「额度用完」分开报（第四轮评审的口径）。"""
    db = tmp_path / "wf.db"
    seed = sqlite3.connect(db)
    seed.row_factory = sqlite3.Row
    from core.db import migrate

    migrate(seed)
    seed.execute("INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                 ("budget.write_failed:agent",))
    seed.commit()
    seed.close()

    provider = _boot(tmp_path, monkeypatch, _factory_for(db))
    out = _call_from_other_thread(provider)
    assert "error" not in out, f"provider 在心跳线程里抛错：{out.get('error')}"
    assert out["detail"]["budget_write_failed"] is True
    assert out["detail"]["budget_exhausted"] is True, "记账坏了也要 fail-closed 视为不可用"
