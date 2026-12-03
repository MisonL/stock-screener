"""**部署重启不该误报 `jobs_down` P0**（v0.2.198）。

2026-12-02 14:54:34 实测：`up -d --force-recreate` 之后，api 与 jobs 一起重启，
jobs 从"容器停"到"第一次心跳"要几十秒，而 watchdog 30 秒一轮、宽限期用的是
**持久化在库里的** `watchdog.first_check`（停在很久以前），等于没有宽限，
于是每部署一次就发一条 `jobs_down 盘中监控已停止`（P0）。

真正的风险不是这条噪声本身，而是**对它脱敏**：真停摆时没人会当回事。
"""

import pathlib
from datetime import datetime, timedelta

from api import watchdog
from core.clock import SH


def test_grace_rearms_for_a_new_process(monkeypatch, conn):
    """进程刚起时，即使库里的 first_check 很旧，也仍在宽限期内。"""
    old = (datetime.now(SH) - timedelta(days=30)).isoformat()
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('watchdog.first_check', ?)", (old,))
    # 进程刚起 5 秒
    monkeypatch.setattr(watchdog, "_PROCESS_START", datetime.now(SH) - timedelta(seconds=5))
    assert watchdog._grace_elapsed(conn, datetime.now(SH)) is False, \
        "api 刚重启就判死，部署期间必然误报"


def test_grace_expires_so_a_real_outage_is_still_caught(monkeypatch, conn):
    """但宽限期会过期：进程起来超过 STALE_S 后仍然要判。"""
    old = (datetime.now(SH) - timedelta(days=30)).isoformat()
    with conn:
        conn.execute("INSERT OR REPLACE INTO job_state(name, value)"
                     " VALUES ('watchdog.first_check', ?)", (old,))
    monkeypatch.setattr(
        watchdog, "_PROCESS_START",
        datetime.now(SH) - timedelta(seconds=watchdog.STALE_S + 5))
    assert watchdog._grace_elapsed(conn, datetime.now(SH)) is True, \
        "宽限期永不结束的话，真停摆就永远不报"
