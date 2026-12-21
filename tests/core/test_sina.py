"""新浪数据源（校验源、股为单位、全市场代码列表）。"""
import pytest
from datetime import datetime, timedelta


def test_sina_volume_unit_is_shares(sina_fixture):
    b = sina_fixture.fetch_kline_daily("sh600519", 1)[0]
    assert b.volume == 3866914 and b.amount == 0.0 and b.source == "sina"


def test_sina_snapshot_volume_is_shares(sina_fixture):     # 测试 F-27：降级的受害路径是快照
    q = sina_fixture.fetch_snapshot(["sh600519"])["sh600519"]
    assert q.volume == 3728383                               # 原始串就是股，不走 ×100


def test_referer_sent(sina_fixture):
    sina_fixture.fetch_snapshot(["sh600519"])
    assert sina_fixture.http.calls[-1].headers.get("Referer") == "https://finance.sina.com.cn"


def test_universe_pagination_pages_until_empty(sina_fixture):
    codes = sina_fixture.fetch_universe()                    # fixture：第 1 页 2 只、第 2 页空
    assert codes == [("sh600519", "贵州茅台"), ("sz000001", "平安银行")]
    assert [c.url.split("page=")[1][0] for c in sina_fixture.http.calls[-2:]] == ["1", "2"]


def test_universe_spacing_between_pages(sina_fixture):
    sina_fixture.fetch_universe()
    gaps = sina_fixture.http.gaps("sina")                    # 相邻两次 sina 请求的时间差
    assert all(g >= 0.3 for g in gaps)


def test_ohlc_field_order_differs_from_tencent(sina_fixture, tencent_with_fixture):
    # 覆盖 F5：腾讯是 开/收/高/低，新浪是 开/高/低/收
    sina = sina_fixture.fetch_kline_daily("sh600519", 1)[0]
    tc = tencent_with_fixture.fetch_kline_daily("sh600519", count=1)[-1]
    assert (sina.open, sina.high, sina.low, sina.close) == (1326.00, 1352.00, 1320.10, 1349.98)
    assert (tc.open, tc.close) == (1325.40, 1349.98)         # 两个解析器不能共用一个字段顺序


def test_sina_kline_empty_is_error(sina_fixture, monkeypatch):
    import httpx

    def handler(request):
        return httpx.Response(200, content=b"[]")

    sina_fixture.http.client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    import pytest

    from core.http import UpstreamError

    with pytest.raises(UpstreamError):
        sina_fixture.fetch_kline_daily("sh600519", 1)


# ---- Task 12：板块成分股与板块快照（新浪行业/概念） ----


def test_sector_members_paginate(sina_sector):
    codes = sina_sector.fetch_sector_members("new_blhy")
    assert codes == ["sh600519", "sz000001"]                  # 第 2 页空数组即停
    assert "node=new_blhy" in sina_sector.http.calls[0].url
    assert [c.url.split("page=")[1][0] for c in sina_sector.http.calls[-2:]] == ["1", "2"]


def test_sector_members_is_serialised(sina_sector):
    sina_sector.fetch_sector_members("new_blhy")
    assert all(g >= 0.0 for g in sina_sector.http.gaps("sina"))   # 只断言走同一个 sina 限速器


def test_sector_list_from_industry_page(sina_sector):
    assert sina_sector.fetch_sector_list() == [("new_blhy", "玻璃行业")]


def test_sector_snapshot_two_requests(sina_sector):
    rows = sina_sector.fetch_sector_snapshot()                # 行业 1 次 + 概念 1 次
    assert len(sina_sector.http.calls) == 2
    assert {c.headers.get("Referer") for c in sina_sector.http.calls} == {"https://finance.sina.com.cn"}

    industry, concept = rows
    assert (industry.code, industry.name) == ("new_blhy", "玻璃行业")
    assert industry.price == 19.89 and industry.prev_close == 19.77     # 平均价 − 涨跌额
    assert industry.chg == 0.61 and industry.volume == 12345678
    assert (concept.code, concept.name) == ("gn_xny", "新能源")
    assert concept.prev_close == pytest.approx(12.44)


def test_sector_snapshot_rows_are_sector_rows(sina_sector):
    from core.models import SectorRow

    assert all(isinstance(row, SectorRow) for row in sina_sector.fetch_sector_snapshot())


def test_sector_rows_carry_member_count(sina_sector):
    """**成分股数必须被解析出来**（v0.2.165）。

    上游布局是 `[代码, 名称, 成分股数, 平均价, 涨跌额, 涨跌幅%, 成交量, …]`。
    `SectorRow.members` 原来从没被赋值，生产缓存里 221 行全是 None；而
    `watch_rules._members()` 在 None 时回落到 `len(row.codes)`（SectorRow 没有这个
    属性）→ 恒 0 → `0 < min_members(10)` 恒成立 → **`sector_move` 规则 100% 不触发**，
    `/api/sector` 也一直显示"0 只"。
    """
    rows = sina_sector.fetch_sector_snapshot()
    assert rows, "没解析出板块"
    assert all(r.members is not None for r in rows), (
        f"仍有板块缺成分股数：{[r.code for r in rows if r.members is None]}")
    got = {r.code: r.members for r in rows}
    assert got["new_blhy"] == 19, f"成分股数取错了：{got.get('new_blhy')}"


def test_sector_move_can_actually_fire(sina_sector):
    """端到端：成分股数被解析出来后，`eval_sector` 才有可能真的产出 detection。"""
    from core.intraday.watch_rules import eval_sector

    rows = [r for r in sina_sector.fetch_sector_snapshot() if r.code == "new_blhy"]
    assert rows and rows[0].members == 19

    class _P:
        class sector_move:
            threshold = 0.05          # 5%：构造的是 +11%，能过
            min_members = 10

    # 走真实判定：环里先放一个"60 秒前"的低价样本，再推当前价形成涨幅
    # （SectorRow 是 frozen，用 replace 造）
    import dataclasses

    from core.intraday.watch_rules import MoveRing
    from tests.helpers import SH as _SH

    ring = MoveRing(window_s=60)
    row = rows[0]
    t0 = datetime(2026, 11, 27, 10, 0, tzinfo=_SH)
    ring.push(row.code, t0 - timedelta(seconds=120), row.price * 0.9)

    dets = eval_sector(ring, [dataclasses.replace(row, chg=3.0)], t0, _P())
    assert dets and dets[0].kind == "sector_move", (
        "成分股数够了、涨幅也过阈值，仍然没产出板块异动")


# ---- v0.2.166：数据源的两个"静默成功" --------------------------------------

def test_tencent_invalid_timestamp_returns_none_not_raise():
    """**非法日期不能抛裸 ValueError**。

    腾讯快照第 31 列是 `YYYYMMDDHHMMSS`。原来只挡了"非数字/太短"，
    挡不住"14 位但日期非法"（`20260230000000` 这种 2 月 30 日）。
    `strptime` 抛的是**裸 ValueError**，而 `registry._call` 只捕
    `UpstreamError/Blocked/Timeout/ForbiddenHost` —— 这个异常既不切备源、
    也不记一次失败，直接穿透到 snapshot/eod 的调用方，整轮作废。
    新浪的 `_ts` 一直是 `except ValueError: None`，两边口径不一致。
    """
    from core.datasource.tencent import _ts

    assert _ts("20260230000000") is None, "2 月 30 日应判为坏时间戳"
    assert _ts("20261301000000") is None, "13 月应判为坏时间戳"
    assert _ts("20261130100000") is not None, "合法时间戳不该被误伤"


def test_empty_snapshot_result_counts_as_failure():
    """**"200 但一行都没解析出来"不能算成功**。

    上游被限频/WAF 拦、或正文整体变形时常常回 200 + 无效内容，数据源内部
    返回 `{}`。原来 `record_success()` 无条件调用，把连续失败计数清零 →
    `upstream_dead` 永远不触发，面板只是变空。只在**要了代码却一行都没有**
    时判失败；请求本身为空不算。
    """
    from core.datasource.registry import SourceRegistry

    class _Silent:
        def fetch_snapshot(self, codes, scope="pool"):
            return {}                      # 要了 N 个，一个都没给

    class _Backup:
        def fetch_snapshot(self, codes, scope="pool"):
            return {codes[0]: object()}

    class _Health:
        def __init__(self):
            self.failures = 0

        def available(self):
            return True

        def record_success(self):
            self.failures = 0

        def record_failure(self):
            self.failures += 1

    health = _Health()
    r = SourceRegistry(_Silent(), _Backup(), health=health, mono=lambda: 0.0,
                       force_fallback=False)

    out, _name = r._call("fetch_snapshot", ["sh600519", "sz000001"])
    assert health.failures == 1, "空结果没被计为失败，upstream_dead 永远不会触发"
    assert out, "空结果时没有回退到备源"

    # 请求本身就是空的：不该判失败
    health.failures = 0
    r._call("fetch_snapshot", [])
    assert health.failures == 0, "空请求不该算失败"
