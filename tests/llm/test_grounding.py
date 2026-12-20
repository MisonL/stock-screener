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


def test_display_rounding_is_not_a_mismatch():
    """`32.9` 对 `32.94` 是**正确的四舍五入**，不能算错。

    原实现用 `1e-6` 相对容差，把这类正确引用判成 `value_differs`，整句被换成
    「数据校验失败，请查网页。」生产实测 2026-12-17：当天 150 次校验失败绝大多数
    是这个形状（声明 1.8 / 真值 1.7987720417222 等），31 条推送里 9 条（29%）
    带着占位句，而模型说的数本身没错。
    """
    assert not check(c("32.9（get_quote.data.price）"), {"get_quote": [{"data": {"price": 32.94}}]})


def test_production_rounding_shapes_are_accepted():
    """按当天真实被判错的样本逐条回核：全部应当通过。"""
    for claim, actual in (("1.8", 1.7987720417222), ("2.05", 2.0503640671751),
                          ("2.097", 2.0970615195697), ("4.31", 4.311385751829),
                          ("0.7", 0.69624472261314), ("-0.69", -0.69075451647184),
                          ("0.54", 0.53913801720563), ("1.9", 1.8998726415714)):
        assert not check(c(f"{claim}（get_sector_rotation.data.chg）"),
                         {"get_sector_rotation": [{"data": {"chg": actual}}]}), claim


def test_hallucinated_numbers_are_still_rejected():
    """容差只放宽到「按展示位数的四舍五入」，编造/串票的数字仍然必须打回。"""
    for claim, actual in (("12.76", 30.89), ("2.72", 1.71), ("7.86", 28.87),
                          ("7.92", 28.32), ("56", 22), ("2.97", 2.01)):
        bad = check(c(f"{claim}（get_quote.data.price）"),
                    {"get_quote": [{"data": {"price": actual}}]})
        assert bad and bad[0].reason == "value_differs", (claim, actual)


def test_more_decimals_than_the_tool_returned_is_rejected():
    """模型比工具还精确 = 引用的是别处的数，不能算一致。"""
    bad = check(c("32.943（get_quote.data.price）"), {"get_quote": [{"data": {"price": 32.94}}]})
    assert bad and bad[0].reason == "value_differs"


def test_truncation_style_mismatch():
    """32.99 展示两位对 33.00：等长截断会误判一致，展示位数容差不会。"""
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


def test_expression_with_negative_literal():
    """计算式里的负数字面量不能被 AST 白名单拒掉（2026-12-17 实测 20 条 path_missing）。"""
    assert not check(c("-3.2（计算: -1.5 + -1.7）"), {"x": [{}]})
    assert not check(c("-3.2（计算: 0 - 3.2）"), {"x": [{}]})


def test_expression_with_dot_index_path():
    """提示词教模型写 `get_kline.data.bars.0.close`，计算式里这种写法也要能算。"""
    ret = {"get_kline": [{"data": {"bars": [{"close": 11.16}]}}]}
    assert not check(c("0.16（计算: get_kline.data.bars.0.close - 11.0）"), ret)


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
        return "30.89（get_quote.data.price）"

    out = await grounding.enforce("12.76（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 30.89}}]}, rewrite)
    assert calls == [1] and out.failed is False and "30.89" in out.text


async def test_enforce_falls_back_after_second_mismatch():
    async def rewrite(text, bad):
        return text                                    # 重写无效

    out = await grounding.enforce("12.76（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 30.89}}]}, rewrite)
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

def test_claims_match_any_envelope_from_this_turn():
    """口径：这条出处能在本轮**任一**信封里按路径查到，就算有出处。

    原实现只认该工具最后一个信封（`envs[-1]`）。一轮里多次调 `get_quote`
    （多标的一起看）时，引用前面那只票的价必被判 `value_differs`。
    生产实测 2026-12-18：当天 15 条带出处的推送 10 条（67%）被换成占位句，
    `grounding.miss.20261218` 里 `value_differs|get_quote|data` 53 次，
    日志样本全是同路径跨票（27.76 对 202.61）。
    """
    returns = {"get_quote": [{"data": {"price": 1.0}}, {"data": {"price": 2.0}}]}
    assert not check(c("2（get_quote.data.price）"), returns)
    assert not check(c("1（get_quote.data.price）"), returns)
    assert check(c("3（get_quote.data.price）"), returns)[0].reason == "value_differs"


def test_multi_stock_quote_citations_pass():
    """多标的回合：同一路径在每只票的信封里都有，任意一只的价都算有出处。"""
    returns = {"get_quote": [
        {"data": {"code": "sh600519", "price": 27.76}},
        {"data": {"code": "sz000001", "price": 11.11}},
        {"data": {"code": "sh601318", "price": 202.61}}]}
    assert not check(c("27.76（get_quote.data.price）"), returns)
    assert not check(c("11.11（get_quote.data.price）"), returns)
    assert not check(c("202.61（get_quote.data.price）"), returns)


def test_multi_envelope_rejects_a_number_from_nowhere():
    returns = {"get_quote": [{"data": {"price": 1.0}}, {"data": {"price": 2.0}}]}
    bad = check(c("9.9（get_quote.data.price）"), returns)
    assert bad and bad[0].reason == "value_differs"


def test_multi_envelope_expression_is_evaluated_per_envelope():
    """计算式按**同一只票**的信封一致取值，不能拿最后一只票的字段混算。"""
    returns = {"get_quote": [
        {"data": {"price": 13.16, "prev_close": 13.76}},
        {"data": {"price": 26.68, "prev_close": 26.0}}]}
    assert not check(c("-0.6（计算: get_quote.data.price - get_quote.data.prev_close）"), returns)
    assert not check(c("0.68（计算: get_quote.data.price - get_quote.data.prev_close）"), returns)
    bad = check(c("-12.84（计算: get_quote.data.price - get_quote.data.prev_close）"), returns)
    assert bad and bad[0].reason == "value_differs"


def test_multi_envelope_expression_with_two_tools():
    returns = {
        "get_quote": [{"data": {"price": 10.0}}, {"data": {"price": 20.0}}],
        "get_pattern": [{"data": {"box_high": 12.0}}],
    }
    assert not check(c("2（计算: get_pattern.data.box_high - get_quote.data.price）"), returns)
    assert not check(c("-8（计算: get_pattern.data.box_high - get_quote.data.price）"), returns)
    bad = check(c("5（计算: get_pattern.data.box_high - get_quote.data.price）"), returns)
    assert bad and bad[0].reason == "value_differs"


def test_percent_calculation_matches_ratio_scale():
    """「-4.07%（计算: (price-prev)/prev）」：算式得小数、展示成百分比是正常写法。

    生产实测 2026-12-18 14:04：声明值 -4.07 对真值 -0.04069767441860472，
    整句被换成占位句，而模型说的数本身没错。
    """
    ret = {"get_quote": [{"data": {"price": 68.4, "prev_close": 71.3}}]}
    assert not check(c("-4.07%（计算: (get_quote.data.price - get_quote.data.prev_close) "
                       "/ get_quote.data.prev_close）"), ret)


def test_percent_claim_can_cite_a_ratio_field():
    ret = {"get_quote": [{"data": {"turnover_rate": 0.0239}}]}
    assert not check(c("2.39%（get_quote.data.turnover_rate）"), ret)
    bad = check(c("9.99%（get_quote.data.turnover_rate）"), ret)
    assert bad and bad[0].reason == "value_differs"


def test_percent_relaxation_does_not_accept_a_wrong_number():
    ret = {"get_quote": [{"data": {"price": 27.76}}]}
    bad = check(c("2.39%（get_quote.data.price）"), ret)
    assert bad and bad[0].reason == "value_differs"


def test_calc_expression_with_parentheses_is_not_truncated():
    """计算式里带括号时不能在第一个右括号处截断。

    旧 `_CALC` 用 `[^）)]+` 抓式子：`(price - prev) / prev` 被抓成
    `(price - prev`，AST 解析 SyntaxError → path_missing。生产实测 2026-12-18
    有 17 条 `path_missing` 的计算式，长度 49 的样本正是这条被截断的形状
    （`(get_quote.data.price - get_quote.data.prev_close` 恰好 49 字符）。
    """
    ret = {"get_quote": [{"data": {"price": 68.4, "prev_close": 71.3}}]}
    text = ("跌 -4.07%（计算: (get_quote.data.price - get_quote.data.prev_close) "
            "/ get_quote.data.prev_close）")
    claims, ungrounded = extract(text)
    assert len(claims) == 1 and claims[0].expr.endswith("prev_close")
    assert not check(claims, ret)
    assert ungrounded == [], "带括号的计算式整体是出处标记，不应再被当成无出处数字"


def test_nested_calc_expression_evaluates():
    ret = {"get_quote": [{"data": {"price": 10.0, "prev_close": 8.0}}]}
    assert not check(c("25（计算: (get_quote.data.price - get_quote.data.prev_close) "
                       "/ get_quote.data.prev_close * 100）"), ret)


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


async def test_absence_claim_with_code_path_is_rejected_when_value_present():
    """生产 2026-12-18 10:22：模型说四只票价格“均为 None”，工具里全有值。

    `push_log` 1045 的四段 `get_quote.sh600506.data.price` 之类路径不是合法信封路径
    （信封根是 `get_quote.data.price`），但旧 extract 只抓「数字 + 出处」，这类
    “没有数字、只有路径的缺失声明”整句绕过校验，错误推送原样发出。
    """
    text = ("这批 4 只 watch_rule 的行情数据均未返回有效值：统一股份、岩山科技、"
            "中国神华、巨人网络的现价字段（get_quote.sh600506.data.price、"
            "get_quote.sz002195.data.price、get_quote.sh601088.data.price、"
            "get_quote.sz002558.data.price）实际均为 None，涨跌幅无从计算。")
    returns = {"get_quote": [
        {"data": {"code": "sh600506", "price": 15.24}},
        {"data": {"code": "sz002195", "price": 5.12}},
        {"data": {"code": "sh601088", "price": 50.99}},
        {"data": {"code": "sz002558", "price": 18.47}},
    ]}
    seen = []

    async def rewrite(s, bad):
        return s                              # 重写无效，走占位兜底

    out = await grounding.enforce(text, returns, rewrite,
                                  on_miss=lambda reason, tool, head: seen.append(
                                      (reason, tool, head)))
    assert out.failed is True
    assert "数据校验失败，请查网页" in out.text
    assert "实际均为 None" not in out.text
    assert seen and seen[0][0] == "absence_contradicted"


async def test_absence_claim_with_code_path_passes_when_value_is_none():
    """工具里确实是 None 时，缺失声明必须放行，不能把真缺数据也杀掉。"""
    text = "统一股份的现价字段（get_quote.sh600506.data.price）实际为 None。"
    returns = {"get_quote": [{"data": {"code": "sh600506", "price": None}}]}

    async def rewrite(s, bad):
        return s

    out = await grounding.enforce(text, returns, rewrite)
    assert out.failed is False
    assert "实际为 None" in out.text


async def test_absence_claim_about_rejection_reason_is_not_false_positive():
    """真实缺数据常见写法：`get_pattern.reason = reject_box_no_window`，不能误杀。"""
    text = "箱体上沿取不到（get_pattern.reason = reject_box_no_window），不给失效位。"
    returns = {"get_pattern": [{"ok": False, "data": None,
                                "reason": "reject_box_no_window"}]}

    async def rewrite(s, bad):
        return s

    out = await grounding.enforce(text, returns, rewrite)
    assert out.failed is False
    assert "箱体上沿取不到" in out.text


async def test_absence_word_in_other_clause_does_not_implicate_present_citation():
    """缺失词和出处不在同一分句时不认：`量比缺失，现价 15.24（get_quote.data.price）`
    里的出处说的是现价，不是缺失的量比。"""
    text = "量比字段缺失，现价 15.24（get_quote.data.price）照常。"
    returns = {"get_quote": [{"data": {"price": 15.24, "volume_ratio": None}}]}

    async def rewrite(s, bad):
        return s

    out = await grounding.enforce(text, returns, rewrite)
    assert out.failed is False


async def test_on_miss_is_optional():
    """不传回调时行为不变（chat 走这条）。"""
    async def rewrite(text, bad):
        return text

    out = await grounding.enforce("x 9.9（get_quote.data.price）",
                                  {"get_quote": [{"data": {"price": 1.0}}]}, rewrite)
    assert out.failed is True
