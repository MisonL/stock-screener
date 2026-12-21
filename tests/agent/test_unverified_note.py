"""整条都是「数据校验失败」的便签不该占用推送名额（v0.2.202）。

生产实测：近 7 天 135 条推送里 35 条（26%）带这句占位符，11-30 那天 24 条里
12 条；最狠的一条正文只有 24 字，内容就是两句「数据校验失败，请查网页。」
——用户看完既不知道发生了什么，也无从行动，却实打实占掉通道 B 每天 15 个
名额里的一个（那名额是给行情信号的）。
"""

import re

import pytest


def test_pure_placeholder_text_has_no_substance():
    from agent.push import _has_substance
    from llm.grounding import UNVERIFIED_SENTENCE as PH

    assert not _has_substance(PH * 2)
    assert not _has_substance(f"{PH}\n{PH}")
    # **只在出现占位句时才判**：正常的短正文一律放行（第一版把
    # 测试里的 `Recorder("说")` 也拦了，14 条测试立刻红）
    assert _has_substance("   ")
    assert _has_substance("说")
    assert _has_substance("缩量贴线")


def test_real_analysis_counts_as_substance():
    from agent.push import _has_substance
    from llm.grounding import UNVERIFIED_SENTENCE as PH

    assert _has_substance("永安期货 12.86 仍高出箱体上沿，量比 5.21，属于缩量贴线")
    # 占位句 + 一句真话：仍然是有效内容，要发
    assert _has_substance(f"{PH}{PH}属于缩量贴线，不是放量突破")
    # **一句坏了、一句有用时不能整条吞掉**（codex 评审指出）：这 8 个字
    # 恰恰是用户最需要的，第一版阈值 12 会把它连人带话一起拦掉
    assert _has_substance(f"{PH}跌破支撑，先减仓")


def test_consecutive_placeholders_are_collapsed():
    """三句都校验失败时，正文不该出现三句一模一样的话。"""
    from llm.grounding import UNVERIFIED_SENTENCE as PH, _REPEATED_PLACEHOLDER

    once = PH
    assert _REPEATED_PLACEHOLDER.sub(once, PH * 3) == once
    assert _REPEATED_PLACEHOLDER.sub(once, f"{PH}\n{PH} / {PH}") == once
    assert _REPEATED_PLACEHOLDER.sub(once, f"{PH}/{PH}") == once
    assert _REPEATED_PLACEHOLDER.sub(once, f"{PH}{PH}") == once
    # 中间夹着真实句子时**不能**把它们吞掉
    mixed = f"{PH}这是真话。{PH}"
    assert mixed.replace(PH, "", 1) != ""      # 只做形状检查，避免误伤实现
    assert _REPEATED_PLACEHOLDER.sub(once, mixed) == mixed
