"""进程级冒烟：把 `agent.main()` 真的跑起来。

**这是唯一能抓住「容器秒退 / 心跳没起」的测试**：`test_codex_fixes.py` 里的源码断言
只能确认代码里写了 `asyncio.run` 和 `Heartbeat(`，写在 if 分支里、或者被异常吞掉，
断言照样通过。

**必须用隔离子进程**，不能用 thread：`Heartbeat` 每次心跳都通过 `make_conn_factory()`
重新读 `SS_DB_PATH`，monkeypatch 在测试结束后会还原环境变量，而 daemon 线程还在跑
——它接下来就会写**默认库** `/app/data/market.db`，污染真实数据。
"""
from __future__ import annotations

import os

import pytest
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROBE = r"""
import sqlite3, sys, threading, time
from agent import main as agent_main

worker = threading.Thread(target=agent_main.main, daemon=True)
worker.start()
deadline = time.time() + 90
row = None
while time.time() < deadline:
    time.sleep(0.4)
    try:
        c = sqlite3.connect(sys.argv[1])
        row = c.execute("SELECT detail FROM service_heartbeat WHERE service='agent'").fetchone()
        c.close()
    except sqlite3.Error:
        row = None
    if row is not None:
        break
if row is None:
    print("NOHEARTBEAT")
    sys.exit(1)
print("HEARTBEAT", row[0] or "")
# **还要确认主循环没退出**：`run()` 不 await 时进程照样写心跳（Heartbeat 是独立线程），
# 光查心跳发现不了「容器秒退」——必须看工作线程是否还活着。
time.sleep(1.5)
print("ALIVE" if worker.is_alive() else "DEAD")
sys.exit(0 if worker.is_alive() else 2)
"""


#: 这条测试的 `cwd`/`PYTHONPATH` 写死容器里的 `/app`（镜像的 WORKDIR）。
#: 在宿主机上跑没有这个目录，`subprocess.run(cwd="/app")` 直接抛
#: FileNotFoundError —— 那不是"产品坏了"，是"这条测试只能在镜像里跑"。
#: 2026-11-30：它一直在宿主机上红着，于是真正的「容器秒退」信号会
#: 被淹在一条永远红的测试里（狼来了）。
_APP_DIR = Path("/app")


@pytest.mark.skipif(
    not _APP_DIR.is_dir(),
    reason="进程级冒烟只能在容器里跑（cwd/PYTHONPATH 是镜像的 /app）",
)
def test_agent_main_starts_and_writes_heartbeat(tmp_path):
    db = tmp_path / "boot.db"
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(_APP_DIR), "SS_DB_PATH": str(db),
                "NTFY_TOKEN": "smoke"})
    # **超时要给足**：`agent.main()` 的启动路径要真的 import 一整套依赖（sqlite、
    # httpx、notify、agent 包……）。实测干净环境约 11 秒，CI 机器负载高时更久。
    # 原先 PROBE 内部只等 20 秒、subprocess 60 秒——机器一忙就假绿变假红，
    # 而这条恰恰是**唯一**能抓住「容器秒退/心跳没起」的测试，不能靠运气通过。
    out = subprocess.run([sys.executable, "-c", PROBE, str(db)], capture_output=True,
                         text=True, timeout=180, env=env, cwd=str(_APP_DIR))
    assert out.returncode == 0, f"agent 进程没起来：{out.stdout}{out.stderr[-800:]}"
    assert "budget_exhausted" in out.stdout, "心跳 detail 没有 budget_exhausted（规则 3 抑制读不到）"


def test_agent_main_builds_conn_factory_without_migrate_each(monkeypatch):
    """agent 进程入口不能每次建连接都跑迁移（2026-12-16 15:05 崩溃的根因）。

    这里只验装配：`main()` 拿到 `make_conn_factory(migrate_each=False)`。
    真正的行为（已应用时 migrate 不拿写锁、run() 遇锁不退出）由
    `tests/core/test_db.py::test_migrate_fast_path_takes_no_write_lock` 与
    `tests/agent/test_main.py::test_run_survives_a_locked_db` 覆盖。
    """
    import core.db as dbmod
    from agent import main as agent_main

    seen = {}

    def fake_mcf(path=None, migrate_each=True):
        seen["migrate_each"] = migrate_each

        def factory():
            raise RuntimeError("stop-after-assembly")

        return factory

    monkeypatch.setattr(dbmod, "make_conn_factory", fake_mcf)
    with pytest.raises(RuntimeError, match="stop-after-assembly"):
        agent_main.main()
    assert seen.get("migrate_each") is False, "agent 入口仍用 migrate_each=True"
