"""校验失败的原因要落库：进程日志随部署清空，占位句率就没法追。

2026-12-15 当天 15 条便签里 8 条带「数据校验失败」，第二天查不到是哪类引用；
现在按（原因 + 工具 + 路径首段）计数进 `job_state: grounding.miss.<day>`。
"""
from datetime import datetime
from types import SimpleNamespace

from agent.loop import _grounding_miss_recorder
from core.clock import FixedClock
from core.db import connect, migrate
from tests.helpers import SH


def _env(tmp_path):
    conn = connect(tmp_path / "g.db")
    migrate(conn)
    clock = FixedClock(datetime(2026, 12, 15, 10, 0, tzinfo=SH))
    return conn, SimpleNamespace(conn=conn, clock=clock)


def test_misses_are_counted_by_reason_tool_and_path_head(tmp_path):
    conn, deps = _env(tmp_path)
    record = _grounding_miss_recorder(deps)
    record("path_missing", "get_sector_rotation", "data")
    record("path_missing", "get_sector_rotation", "data")
    record("value_differs", "get_quote", "data")
    row = conn.execute(
        "SELECT value FROM job_state WHERE name = 'grounding.miss.20261215'").fetchone()
    import json
    got = json.loads(row[0])
    assert got == {"path_missing|get_sector_rotation|data": 2,
                   "value_differs|get_quote|data": 1}


def test_recorder_never_breaks_the_turn(tmp_path):
    """写库失败要吞掉：诊断坏了不能反过来把回合搞挂。"""
    conn, deps = _env(tmp_path)
    record = _grounding_miss_recorder(deps)

    class Broken:
        def execute(self, *a, **kw):
            raise RuntimeError("db down")

    deps.conn = Broken()
    record("path_missing", "get_quote", "data")      # 不抛
