"""**配置漂移检测必须比较值，不能只判断键存在**（v0.2.186，审查发现）。

原来的检测是 `grep -q "<key>"`：`budget: [300000, 50000]` 与
`budget: [1500000, 700000]` 都算"键存在"，一声不吭。

于是一个**它自己注释里承诺要防**的事故（v0.2.71→v0.2.72：仓库把预算改成
1500000，站点仍是 300000，升级后正式模式打开、预算没跟上，当天 10:42 打满）
如果重演，这个检查依然会静默通过。
"""

from pathlib import Path

import yaml

from scripts.deploy import ROOT, _DRIFT_KEYS, config_drift_report


def _feed(overrides: dict[str, str] | None = None) -> str:
    """把仓库当前配置原文打包成远端脚本的输出格式。"""
    overrides = overrides or {}
    rels = sorted({r for r, _ in _DRIFT_KEYS})
    out = []
    for rel in rels:
        text = overrides.get(rel) or (ROOT / rel).read_text(encoding="utf-8")
        out.append(f"@@FILE {rel}\n{text}")
    return "\n".join(out)


def test_no_drift_when_site_matches_repo():
    """站点就是仓库默认值 → 不该报任何东西。"""
    assert config_drift_report(_feed()) == ""


def test_budget_value_change_is_detected():
    """**v0.2.71 事故形态**：站点预算停在旧值，必须报出来。"""
    llm = (ROOT / "config/llm.yaml").read_text(encoding="utf-8")
    site = llm.replace("agent: [5500000, 700000]", "agent: [300000, 50000]")
    assert site != llm, "替换没生效，说明仓库默认值变了，请同步更新这条用例"
    report = config_drift_report(_feed({"config/llm.yaml": site}))
    assert "llm.budget.agent" in report, report
    assert "300000" in report, report


def test_max_tokens_value_change_is_detected():
    llm = (ROOT / "config/llm.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(llm)
    data["llm"]["max_tokens"] = 800          # 站点旧值
    site = yaml.safe_dump(data, allow_unicode=True)
    report = config_drift_report(_feed({"config/llm.yaml": site}))
    assert "llm.max_tokens" in report, report


def test_missing_file_is_reported():
    """站点上没这个文件 → 新默认值不会生效，必须说。"""
    report = config_drift_report("@@FILE config/notify.yaml\np1_score: 0\n")
    assert "config/agent.yaml" in report, report
    assert "不存在" in report, report


def test_broken_yaml_is_reported_not_raised():
    """**提示模块绝不能抛**：它跑在部署成功之后，抛异常会让退出码变非零，
    值班会去回滚一个健康的版本。"""
    report = config_drift_report("@@FILE config/notify.yaml\n\tbroken: [unclosed\n")
    assert "解析失败" in report, report


def test_garbage_input_does_not_raise():
    for raw in ("", "random text", "@@FILE", "@@FILE not-a-real-file\nxx: 1"):
        config_drift_report(raw)          # 不抛即通过
