"""**降级必须可观测**（v0.2.188）。

`SourceRegistry` 的 docstring 原本写着「返回值第二个元素是实际使用的源名
（写 `fetch_log`）」——**这句承诺从未兑现**，`fetch_log` 里根本没有 source 列。

为什么这条要紧：降级链最典型的失效形态是**接口一直 200、但源悄悄换了**。
别的项目实测：金额从 `2077842937.27` 退到 `2077840000`，状态码全程 200，
只有对比两次响应才看得见。快照缓存里也只有"最后一帧用的谁"，
主源一天退 3 次再恢复，翻快照永远发现不了。
"""

from core.datasource.registry import HealthTracker, SourceRegistry


class _Src:
    def __init__(self, name, *, boom=False, result=None, delay=0.0):
        self.name = name
        self._boom = boom
        self._result = result if result is not None else {"sh600519": "x"}
        self._delay = delay
        self.calls = 0

    def fetch_snapshot(self, codes, scope="pool"):
        from core.http import UpstreamError

        self.calls += 1
        if self._boom:
            raise UpstreamError("boom")
        return self._result


def _reg(primary, fallback, **kw):
    return SourceRegistry(primary, fallback, health=HealthTracker(fail_threshold=3),
                          mono=lambda: 0.0, **kw)


def test_primary_hits_are_counted():
    reg = _reg(_Src("tencent"), _Src("sina"))
    for _ in range(5):
        assert reg.snapshot(["sh600519"])[1] == "tencent"
    st = reg.source_stats()
    assert st["primary_hits"] == 5 and st["fallback_hits"] == 0
    assert st["fallback_ratio"] == 0.0


def test_fallback_hits_are_counted_and_reason_recorded():
    """主源连挂 3 次后进冷却，之后全走备源——必须计数并记下原因。"""
    reg = _reg(_Src("tencent", boom=True), _Src("sina"))
    for _ in range(3):
        reg.snapshot(["sh600519"])
    st = reg.source_stats()
    assert st["fallback_hits"] == 3, st
    assert st["last_fallback"] is not None
    assert "UpstreamError" in st["last_fallback"]["reason"], st["last_fallback"]


def test_fallback_ratio_exposes_a_silently_degraded_primary():
    """**这是这个功能存在的全部理由**：比例能看出主源在悄悄退化。"""
    reg = _reg(_Src("tencent", boom=True), _Src("sina"))
    for _ in range(3):
        reg.snapshot(["sh600519"])
    reg.snapshot(["sh600519"])
    st = reg.source_stats()
    assert st["fallback_ratio"] > 0.5, st
    assert st["upstream_dead"] is True


def test_stats_never_raise_on_unused_registry():
    reg = _reg(_Src("tencent"), _Src("sina"))
    st = reg.source_stats()
    assert st["primary_hits"] == 0 and st["fallback_ratio"] == 0.0
    assert st["last_fallback"] is None


def test_heartbeat_carries_sources():
    """结构化守卫：jobs 心跳必须把降级统计带出去，否则 API 永远读不到。"""
    import pathlib

    src = pathlib.Path("jobs/main.py").read_text(encoding="utf-8")
    assert 'detail["sources"] = reg.source_stats()' in src


def test_status_exposes_sources():
    import pathlib

    src = pathlib.Path("api/routes.py").read_text(encoding="utf-8")
    assert '"sources": sources' in src, "/api/status 没有暴露降级统计"
