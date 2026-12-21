"""两条**正在实时损害运行质量**的缺陷（v0.2.186，审查发现）。

1. 配速拿"保守预扣"当真实用量：预扣对真实花费的倍率是 3.59 倍，于是
   2026-11-30 上午 10:19 就把心跳**和全部闹钟**掐了，而当天真实输出只用了 14%。
2. 闹钟/心跳回合推送不带 `trigger.target`：所有"回访某只票"的便签都退化成
   无标的市场便签，标题没股票名、同票去重失效。
"""

from datetime import datetime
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


def _boss(conn, limits=(1_000_000, 200_000), when=None):
    from agent.main import AgentMain

    b = AgentMain.__new__(AgentMain)
    b.deps = SimpleNamespace(conn=conn)
    b.deps.budget = SimpleNamespace(
        limit_in=limits[0], limit_out=limits[1],
        _used=lambda: (0, 0))                     # 预扣口径：装作一分没花
    b.clock = _Clock(when or datetime(2026, 11, 30, 10, 19, tzinfo=SH))
    return b


def _audit(conn, real_in, real_out, day="2026-11-30", pool="agent"):
    with conn:
        conn.execute(
            "INSERT INTO token_audit(ts, pool, real_in, real_out, estimated,"
            " reserve_in, reserve_out, attempt_seq) VALUES (?,?,?,?,0,0,0,1)",
            (f"{day}T10:00:00+08:00", pool, real_in, real_out))


def test_pacing_uses_real_usage_not_reservation(conn):
    """真实只用 14%，配速不该判"超前"。"""
    b = _boss(conn, limits=(1_000_000, 200_000))
    _audit(conn, real_in=100_000, real_out=28_000)   # 10% / 14%
    used = b._pace_used()
    assert used == pytest.approx(0.14, abs=0.01), f"配速用了 {used}，应看真实用量 0.14"


def test_pacing_falls_back_to_reservation_without_audit_rows(conn):
    """审计表没有当天行时**退回预扣口径**：读不到不能等于放开预算。"""
    b = _boss(conn, limits=(1_000_000, 200_000))
    b.deps.budget._used = lambda: (500_000, 100_000)   # 预扣 50% / 50%
    assert b._pace_used() == pytest.approx(0.5, abs=0.01)


def test_pacing_ignores_other_pools(conn):
    """只算 agent 池，chat 的用量不能挤占盯盘配速。"""
    b = _boss(conn, limits=(1_000_000, 200_000))
    _audit(conn, real_in=10_000, real_out=2_000)
    _audit(conn, real_in=900_000, real_out=180_000, pool="chat")
    assert b._pace_used() == pytest.approx(0.02, abs=0.01)


def test_alarm_target_is_a_stock_for_notes():
    from agent.loop import _is_stock_target

    assert _is_stock_target("sh600519") is True
    assert _is_stock_target("sz002122") is True


def test_index_and_sector_are_not_stock_targets():
    """指数/板块不能当股票传：否则 `push_log.code` 会写进一个指数代码，
    下游按股票聚合的地方（复盘、个股页）全乱。"""
    from agent.loop import _is_stock_target

    assert _is_stock_target("sh000001") is False     # 上证指数
    assert _is_stock_target("sz399001") is False     # 深证成指
    assert _is_stock_target("pt01") is False         # 板块
    assert _is_stock_target(None) is False
    assert _is_stock_target("") is False


def test_finalize_takes_target_from_trigger_when_no_events():
    """**结构化守卫**：`_finalize` 必须在没有事件时回落到 `trigger.target`。

    这个 bug 的形态正是"事件路径写对了、闹钟路径漏了"，所以必须断言分支本身。
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path("agent/loop.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              and n.name in ("_finalize", "finalize"))
    body = ast.unparse(fn)
    assert "getattr(trigger, 'target', None)" in body, (
        "闹钟/心跳回合没有回落到 trigger.target：便签会退化成无标的市场便签")


def test_pacing_uses_whichever_basis_is_higher(conn):
    """**配速必须取"预扣"与"真实"的较大者**（v0.2.191，生产实测）。

    硬上限判的是预扣余额。只看真实用量时，配速会一路放行心跳，
    直到预扣撞顶、硬上限把所有回合一刀切断——2026-12-01 实测：
    14:27 预扣 99.9% 而真实才 68%，收盘前 33 分钟彻底哑火。
    """
    b = _boss(conn, limits=(10_500_000, 1_100_000))
    b.deps.budget._used = lambda: (9_000_000, 300_000)     # 预扣 85.7%
    _audit(conn, real_in=2_000_000, real_out=100_000)      # 真实 19.0%
    assert b._pace_used() == pytest.approx(9_000_000 / 10_500_000, abs=0.01), (
        "配速漏掉了预扣口径：会一直放行到硬上限突然切断")


def test_pacing_still_catches_real_exceeding_reserved(conn):
    """反向：若真实用量反超预扣（估算偏低），max 也要抓住它。"""
    b = _boss(conn, limits=(1_000_000, 200_000))
    b.deps.budget._used = lambda: (100_000, 10_000)        # 预扣 10%
    _audit(conn, real_in=900_000, real_out=20_000)         # 真实 90%
    assert b._pace_used() == pytest.approx(0.90, abs=0.01)
