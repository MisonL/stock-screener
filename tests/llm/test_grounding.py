"""出处标记抽取与服务端回核。"""
import inspect

import pytest

from llm import grounding

c = lambda s: grounding.extract(s)[0]          # noqa: E731
extract, check = grounding.extract, grounding.check

RET = {"get_pattern": [{"data": {"box_high": 33.10}}],
       "get_quote": [{"data": {"price": 32.94}}]}


def test_display_precision():
    assert not check(c("32.9（get_quote.data.price）"), {"get_quote": [{"data": {"price": 32.90}}]})


def test_precision_mismatch():
    assert check(c("32.9（get_quote.data.price）"), {"get_quote": [{"data": {"price": 32.94}}]})[0].reason == "value_differs"


def test_truncation_style_mismatch():
    """32.99 展示两位对 33.00：等长截断会误判一致，相对误差不会。"""
    bad = check(c("32.99（get_quote.data.price）"), {"get_quote": [{"data": {"price": 33.00}}]})
    assert bad and bad[0].reason == "value_differs"


def test_array_path():
    assert not check(c("11.2（get_kline.data.0.close）"), {"get_kline": [{"data": [{"close": 11.2}]}]})


def test_missing_path_fails():
    assert check(c("5（get_pattern.data.box_mid）"), {"get_pattern": [{"data": {}}]})[0].reason == "path_missing"


def test_computed_expression():
    assert not check(c("0.16（计算: get_pattern.data.box_high - get_quote.data.price）"), RET)


def test_computed_expression_uses_cjk_operators():
    assert not check(c("2（计算: 1 × 2）"), RET)


def test_expression_rejects_arbitrary_code():
    """AST 白名单：函数调用、下标越界以外的危险节点一律拒绝（不用 eval）。"""
    bad = check(c("1（计算: __import__('os').system('echo hi')）"), RET)
    assert bad and bad[0].reason == "path_missing"


def test_unmarked_number_flagged():
    assert extract("今天涨了 3.2%。")[1] == ["今天涨了 3.2%。"]


def test_marker_noise_not_flagged():
    """出处标记、6 位代码、日期、时刻都不能被当成「未溯源数字」。"""
    text = "9:35 的 600519 现价 32.90（get_quote.data.price），池子日期 20261030。"
    _, ungrounded = extract(text)
    assert ungrounded == []


def test_negative_and_percent_extracted():
    claims = c("跌了 -3.2%（get_quote.data.chg）")
    assert claims and claims[0].value == -3.2


def test_ctx_counts_as_tool():
    assert not check(c("10.06（ctx.event.price）"), {"ctx": [{"event": {"price": 10.06}}]})


def test_no_eval():
    src = inspect.getsource(grounding).replace("literal_eval", "literal")
    assert "eval(" not in src


def test_zero_actual_participates():
    """actual=0.0 是合法值，照常比；不能因为 0 就判 path_missing。"""
    bad = check(c("1（get_quote.data.price）"), {"get_quote": [{"data": {"price": 0.0}}]})
    assert bad and bad[0].reason == "value_differs"


async def test_enforce_rewrites_once():
    calls = []

    async def rewrite(text, bad):
        calls.append(len(bad))
        return "32.94（get_quote.data.price）"

    out = await grounding.enforce("32.9（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 32.94}}]}, rewrite)
    assert calls == [1] and out.failed is False and "32.94" in out.text


async def test_enforce_falls_back_after_second_mismatch():
    async def rewrite(text, bad):
        return text                                    # 重写无效

    out = await grounding.enforce("32.9（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 32.94}}]}, rewrite)
    assert out.failed is True and "数据校验失败，请查网页" in out.text


async def test_enforce_ok_passes_through_without_rewrite():
    called = []

    async def rewrite(text, bad):
        called.append(1)
        return text

    out = await grounding.enforce("32.94（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 32.94}}]}, rewrite)
    assert called == [] and out.failed is False


async def test_enforce_is_async():
    assert inspect.iscoroutinefunction(grounding.enforce)

def test_uses_this_turn_last_return():
    """口径：取该工具**本轮最近一次**返回（模型引用的是最新数据）。"""
    returns = {"get_quote": [{"data": {"price": 1.0}}, {"data": {"price": 2.0}}]}
    assert not check(c("2（get_quote.data.price）"), returns)
    assert check(c("1（get_quote.data.price）"), returns)


def test_kline_real_path_is_data_bars():
    """spec 与实现必须同口径：`get_kline` 的 data 是对象，K 线在 data.bars。"""
    returns = {"get_kline": [{"data": {"code": "sh600519", "adjust": "raw",
                                       "bars": [{"close": 11.2}]}}]}
    assert not check(c("11.2（get_kline.data.bars.0.close）"), returns)
    assert check(c("11.2（get_kline.data.0.close）"), returns)[0].reason == "path_missing"


# ---- 占位句必须留下诊断样本（v0.2.225）------------------------------------
#
# 2026-12-08：当天 24 条推送里 9 条（37%）带「数据校验失败」。原始句子被替换
# 之后**再也看不到**，想查是哪类数字对不上无从查起。这里钉住"留下样本"。


async def test_replaced_sentence_is_logged_for_diagnosis(caplog):
    import logging

    async def rewrite(text, bad):
        return text                                 # 重写无效，进兜底分支

    with caplog.at_level(logging.WARNING, logger="grounding"):
        out = await grounding.enforce("涨了 99.9（get_market_breadth.data.up）",
                                      {"get_market_breadth": [{"data": {"up": 2618}}]},
                                      rewrite)
    assert out.failed is True
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "占位句替换" in msgs, "替换了句子却没留诊断样本，37% 的根因永远查不出来"
    # **原句不能进日志**（v0.2.227 评审）：chat 也走这条路径，截断不等于脱敏。
    assert "涨了 99.9" not in msgs, "assistant 原句被写进日志——截断不是脱敏"
    # 但诊断信息要够定位：声明值、出处、真值
    assert "声明值" in msgs and "真值" in msgs and "get_market_breadth" in msgs


async def test_calc_expression_text_is_not_logged(caplog):
    """计算式也可能是模型原文（失败时未经 AST 校验），不能整段写日志。"""
    import logging

    async def rewrite(text, bad):
        return text                                 # 重写无效，进兜底分支

    with caplog.at_level(logging.WARNING, logger="grounding"):
        out = await grounding.enforce(
            "仓位 99.9%（计算：我的成本价 12.345 乘以 2）",
            {"get_quote": [{"data": {"price": 1.0}}]}, rewrite)
    assert out.failed is True
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "成本价" not in msgs, "计算式原文（可能含用户内容）被写进日志"
    assert "声明值" in msgs, "连声明值都没留，诊断价值也没了"


def test_row_keyed_path_on_a_list_resolves():
    """模型常把「行列表」当字典引用：`rows.new_dzqj.chg`。

    生产实测 2026-12-15：15 条便签里 8 条带「数据校验失败，请查网页。」，
    多数是这个形状——`rows` 是列表，校验器 `int("new_dzqj")` 失败 → path_missing
    → 整句被替换。出处是真的（那一行的 chg 就在工具返回里）。
    """
    returns = {"get_sector_rotation": [{"data": {"rows": [
        {"code": "new_slzp", "name": "塑料制品", "chg": 1.23},
        {"code": "new_hghy", "name": "化工行业", "chg": 0.51}]}}]}
    assert not check(c("1.23（get_sector_rotation.data.rows.new_slzp.chg）"), returns)
    assert not check(c("0.51（get_sector_rotation.data.rows.new_hghy.chg）"), returns)


def test_row_keyed_path_still_catches_a_wrong_value():
    """按行键取值不能变成「随便取一行」：值对不上照样要报。"""
    returns = {"get_sector_rotation": [{"data": {"rows": [
        {"code": "new_slzp", "chg": 1.23}]}}]}
    bad = check(c("9.99（get_sector_rotation.data.rows.new_slzp.chg）"), returns)
    assert bad and bad[0].reason == "value_differs"


def test_row_keyed_path_unknown_key_is_missing():
    returns = {"get_sector_rotation": [{"data": {"rows": [
        {"code": "new_slzp", "chg": 1.23}]}}]}
    bad = check(c("1.23（get_sector_rotation.data.rows.new_xxx.chg）"), returns)
    assert bad and bad[0].reason == "path_missing"


def test_row_keyed_path_matches_name_too():
    """模型有时写板块名而不是代码：`rows.塑料制品.chg`。"""
    returns = {"get_sector_rotation": [{"data": {"rows": [
        {"code": "new_slzp", "name": "塑料制品", "chg": 1.23}]}}]}
    assert not check(c("1.23（get_sector_rotation.data.rows.塑料制品.chg）"), returns)


def test_row_keyed_path_is_ambiguous_when_two_rows_share_a_name():
    """同名两行时不许猜：宁可 path_missing，也不能挑一个凑数。"""
    returns = {"get_sector_rotation": [{"data": {"rows": [
        {"code": "a", "name": "同一", "chg": 1.0},
        {"code": "b", "name": "同一", "chg": 2.0}]}}]}
    bad = check(c("2.0（get_sector_rotation.data.rows.同一.chg）"), returns)
    assert bad and bad[0].reason == "path_missing"




# ---- 校验失败要留下可持久化的样本（v0.2.240） -----------------------------
#
# 2026-12-15 当天 15 条便签里 8 条带占位句，但进程日志随部署清空，
# 事后再也查不到是哪类引用对不上。`on_miss` 让调用方把
# （原因 + 工具 + 路径首段）计数落库——不带原句、不带用户内容。

async def test_on_miss_is_called_for_surviving_mismatches():
    seen = []

    async def rewrite(text, bad):
        return text                       # 重写无效，进兜底

    out = await grounding.enforce(
        "市值 9.99（get_quote.data.market_cap）",
        {"get_quote": [{"data": {"market_cap": 1.0}}]}, rewrite,
        on_miss=lambda reason, tool, head: seen.append((reason, tool, head)))
    assert out.failed is True
    assert seen == [("value_differs", "get_quote", "data")]


async def test_on_miss_is_not_called_when_rewrite_fixes_it():
    seen = []

    async def rewrite(text, bad):
        return "市值 1.0（get_quote.data.market_cap）"

    out = await grounding.enforce(
        "市值 9.99（get_quote.data.market_cap）",
        {"get_quote": [{"data": {"market_cap": 1.0}}]}, rewrite,
        on_miss=lambda *a: seen.append(a))
    assert out.failed is False and seen == []


async def test_on_miss_is_optional():
    """不传回调时行为不变（chat 走这条）。"""
    async def rewrite(text, bad):
        return text

    out = await grounding.enforce("x 9.9（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 1.0}}]}, rewrite)
    assert out.failed is True
