"""**收盘后必须有人确认 EOD 真的落了盘**（v0.2.193）。

2026-12-01 的现场：15:05 的 EOD 撞锁失败、按设计不写 marker，
但容器此后没有重启——而补跑判据**只在 `startup_recovery` 里检查**。
于是整天没有任何人来发现这个缺口：没有 bar、没有选股池，
`/tmp/jobs_healthy` 照常刷新，Docker 显示 healthy，
`self_check`（08:55，看的是上一个交易日）也不会报。
"""

import ast
import pathlib


def _watchdog_body() -> str:
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    start = src.index("def eod_watchdog_job():")
    return src[start:src.index("def backup_health_job():")]


def test_watchdog_job_is_scheduled_after_the_eod_window():
    """必须排在 15:40 之后：EOD(15:05) + archive(15:30) 都跑完才判。"""
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    found = None
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "CronTrigger":
            text = ast.unparse(node)
            if "hour=15" in text and "minute=45" in text:
                found = text
    assert found, "没有排 15:45 的 EOD 终检"
    assert 'id="eod_watchdog"' in src


def test_watchdog_reuses_eod_job_instead_of_a_private_copy():
    """**必须复用 `eod_job`，不能只调 `run_eod`**（v0.2.193）。

    只补 `run_eod` 会留下"有 bar 但没有选股池"的半残状态——
    2026-12-01 的人工恢复就是手工补了两次（先 bars、再 after_close）。
    """
    body = _watchdog_body()
    assert "status = eod_job()" in body, "终检没有复用 eod_job，会漏掉出池"
    assert "run_eod(" not in body, "终检自己调了 run_eod，说明又写了一份"


def test_watchdog_skips_non_trading_days_and_quiet_when_done():
    """非交易日直接返回；marker 存在就一声不响（正常路径不打扰人）。"""
    body = _watchdog_body()
    assert "if not is_trading_day" in body, "非交易日没跳过，周末会白跑并误报"
    assert "return                                  # 正常路径" in body, (
        "marker 存在时没早早返回，会每天重复补跑一遍 EOD")


def test_watchdog_distinguishes_skip_from_failure():
    """被上游跳过要说一声（P1）；真失败由 `eod_job` 自己发 P0，不重复刷屏。"""
    body = _watchdog_body()
    assert 'status == "skipped"' in body and '"P1"' in body, (
        "上游没给数据时不说，用户只看到「今天没数据」没有理由")
    assert '"P0"' not in body, (
        "`eod_job` 失败时已发 P0，终检再发一条会重复刷屏")


def test_eod_job_returns_a_status_string():
    """`eod_job` 必须返回 `done`/`skipped`/`failed`，终检才能区分三种结局。"""
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    start = src.index("    def eod_job():")
    body = src[start:src.index("    def eod_watchdog_job():")]
    for token in ('return "failed"', 'return "done"', 'return "skipped"'):
        assert token in body, f"eod_job 没有 {token}，终检无法判断结局"
