"""**缺口必须有自动补拉**（v0.2.183）。

此前的闭环是断的：
- `backfill` 全仓**只存在于命令行**，没有任何调度点；
- EOD 的缺口判据是 `last_date < prev_day`，**只看最后一根 bar**。

于是"中间缺一天、后面又有 bar"的洞两边都看不见。生产实测三条
（sz002122 缺 20261120、sz002872 缺 20261123、sh603595 缺 20261125）
的 `max(date)` 都已经到 20261127，缺口就这么躺了 10 天、
`attempts` 恒为 0——运维看到这个数会得出完全相反的结论。
"""

import ast
import pathlib

import pytest

from jobs.main import GAP_HEAL_COUNT


def test_gap_heal_is_scheduled():
    """调度表里必须有 `gap_heal`：否则它只是一段没人调用的代码。"""
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    assert 'id="gap_heal"' in src, "gap_heal 没有挂到调度器"
    assert "gap_heal_job" in src


def test_gap_heal_only_touches_pending_codes():
    """**只补 `gap_pending` 点名的票**，不扫全宇宙。

    扫全宇宙的话，正常一天就是 5577 只 × 300ms ≈ 28 分钟，还会独占
    唯一的限速出口，把三个快照循环全饿死（上游被 WAF 封过一次）。
    """
    tree = ast.parse(pathlib.Path("jobs/main.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "gap_heal_job")
    calls = [ast.unparse(n) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    assert any("FROM gap_pending" in c for c in calls), "没有从 gap_pending 取待补列表"
    assert any("codes=pending" in c for c in calls), "没有只补 pending 这些票"


def test_gap_heal_uses_the_shared_http_outlet():
    """必须复用主源的 `http`，不能自己 new 一个。

    自己 new 会绕过限速器（等于给上游发双倍请求），并且让
    `upstream_calls` 少记一部分——这个项目的记账是最容易悄悄失效的东西。
    """
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "gap_heal_job")
    # `ast.unparse` 统一用单引号输出，别按源码里的双引号写断言
    body = ast.unparse(fn)
    assert "getattr(getattr(reg, 'primary', None), 'http', None)" in body, (
        "缺口自愈没有从主源拿共享的 http 出口")
    assert "Http(" not in body, "缺口自愈不该自己构造 Http 出口"


def test_gap_heal_count_covers_a_few_weeks():
    """取 60 根：要覆盖"中间缺一天"的洞，又不至于把单次补拉拖到分钟级。"""
    assert 30 <= GAP_HEAL_COUNT <= 250


def test_gap_heal_job_never_raises_on_query_failure():
    """查库失败要吞掉并记日志：调度器不能被一个巡检 job 拖死。"""
    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "gap_heal_job")
    body = ast.unparse(fn)
    assert "except Exception" in body, "缺口自愈没有兜底 except，一次查库失败会杀掉 scheduler"
