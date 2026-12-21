"""静态门禁：**源码包的 pyflakes 必须零告警**。

为什么要有这条：`requirements-dev.txt` 里早就装了 `pyflakes`，但**从来没有人跑**，
于是源码里攒下 19 个问题（未用导入、变量遮蔽、无占位符 f-string）。其中
`core/datasource/sina.py` 的 `for field in (...)` 遮蔽了同名的取值工具函数
`field()`——这类问题不会让测试变红，只会在某天真的要用那个函数时炸。

本用例把「零告警」变成**回归项**：以后谁引入未用导入，`make test` 就红。

只查源码包，`tests/` 不查：测试里的未用导入/未用局部变量是脚手架，很多是
「为了触发副作用而接住返回值」，清零它们既无收益又要大量改写。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ["agent", "api", "jobs", "llm", "core", "notify", "mcp", "chat"]

pyflakes = pytest.importorskip("pyflakes", reason="需要 requirements-dev.txt 里的 pyflakes")


def test_source_packages_are_pyflakes_clean():
    cmd = [sys.executable, "-m", "pyflakes", *PACKAGES]
    out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=180)
    findings = [l for l in (out.stdout + out.stderr).splitlines() if l.strip()]
    assert findings == [], "源码出现静态问题（未用导入/未定义名/遮蔽）：\n" + "\n".join(findings)


def test_the_gate_itself_can_fail(tmp_path):
    """门禁必须**真的会红**：拿一个含未用导入的临时文件喂给 pyflakes。"""
    bad = tmp_path / "badmod.py"
    bad.write_text("import os\n", encoding="utf-8")
    out = subprocess.run([sys.executable, "-m", "pyflakes", str(bad)],
                         capture_output=True, text=True, timeout=60)
    assert "imported but unused" in (out.stdout + out.stderr), "pyflakes 没报未用导入，门禁形同虚设"
