"""多源降级链：腾讯失败 → 新浪，连续失败 5 分钟内不再打主源。

**降级不改变单位语义**：两个源出来的 `Bar.volume` / `Quote.volume` 都已经是「股」，
换算由数据源自己承担（腾讯 ×100、新浪原样）。调用方不需要知道这次是谁回的。

`force_fallback` 为 `None` 时读环境变量 `SS_FORCE_FALLBACK`（`sina` / `1`）——
Task 29 的降级演练靠它，不实现读取方就等于演练静默通过。
"""
from __future__ import annotations

import os
import time
from typing import Callable

from core.http import ForbiddenHost, UpstreamBlocked, UpstreamError, UpstreamTimeout

FAIL_THRESHOLD = 3
COOLDOWN_S = 300
# 响应超过这个秒数也计一次失败（§6.3 的单只 K 线实测 ~96ms，3 秒已是不正常）
SLOW_S = 3.0

_FORCE_VALUES = {"sina", "1", "true", "yes"}


class HealthTracker:
    """连续失败计数 + 冷却期。"""

    def __init__(self, fail_threshold: int = FAIL_THRESHOLD, cooldown_s: float = COOLDOWN_S,
                 mono: Callable[[], float] = time.monotonic):
        self.fail_threshold = fail_threshold
        self.cooldown_s = cooldown_s
        self._mono = mono
        self._failures = 0
        self._down_until: float | None = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.fail_threshold:
            self._down_until = self._mono() + self.cooldown_s

    def record_success(self) -> None:
        self._failures = 0
        self._down_until = None

    def available(self) -> bool:
        return self._down_until is None or self._mono() >= self._down_until


class SourceRegistry:
    """主源 / 备源的统一入口。返回值第二个元素是**实际使用的源名**。

    **降级必须可观测**（v0.2.188）。这个 docstring 原来写着"（写 `fetch_log`）"，
    但 `fetch_log` 里根本没有 source 列——那句承诺从未兑现。

    为什么这条重要：降级链最典型的失效形态是**接口一直 200、但源悄悄换了**，
    精度随之下降却没有任何信号（别的项目实测：金额 `2077842937.27` 退到
    `2077840000`）。只看状态码永远发现不了。

    现在把每次降级计数（`fallback_hits` / `primary_hits`），由
    `/api/status` 暴露。判断依据是"这一刻用的谁"，但**趋势**才说明问题：
    主源一天退 3 次再恢复，快照缓存里只看得到最后一帧。
    """

    def __init__(
        self,
        primary,
        fallback,
        health: HealthTracker | None = None,
        mono: Callable[[], float] | None = None,
        force_fallback: bool | None = None,
    ):
        self.primary = primary
        self.fallback = fallback
        self._mono = _as_mono(mono)
        # 不能写成默认参数：可变默认值会让同进程里所有 registry 共享同一份失败状态
        self.health = health if health is not None else HealthTracker(mono=self._mono)
        if force_fallback is None:
            force_fallback = os.environ.get("SS_FORCE_FALLBACK", "").strip().lower() in _FORCE_VALUES
        self.force_fallback = bool(force_fallback)
        # Task 12 的 refresh_sector_members 需要 SinaSource 实例，registry 必须暴露它
        self.sina = fallback if hasattr(fallback, "fetch_universe") else None
        # 降级计数（进程内累计，跨部署重置）。用来回答"主源到底退了多少次"。
        self.primary_hits = 0
        self.fallback_hits = 0
        # 最近一次降级的时刻与原因，排查时直接看，不用翻日志
        self.last_fallback: dict | None = None

    def kline_daily(self, code: str, count: int = 1700, scope: str = "backfill"):
        return self._call("fetch_kline_daily", code, count=count, scope=scope)

    def snapshot(self, codes: list[str], scope: str = "pool"):
        # **scope 必须透传**：数据源内部默认是 "pool"，不传的话 eod/members 的请求
        # 会被记到 pool 上（或被记账白名单跳过），账面永远看不出 eod 花了几次请求
        return self._call("fetch_snapshot", codes, scope=scope)

    @staticmethod
    def _degenerate(method: str, args: tuple, result) -> bool:
        """这次调用是不是「问了要东西、却什么都没拿到」。"""
        if method != "fetch_snapshot" or not args:
            return False
        codes = args[0]
        try:
            asked = len(codes or ())
        except TypeError:
            return False
        return asked > 0 and not result

    def _call(self, method: str, *args, **kwargs):
        if not self.force_fallback and self.health.available():
            started = self._mono()
            try:
                result = getattr(self.primary, method)(*args, **kwargs)
            except (UpstreamError, UpstreamBlocked, UpstreamTimeout, ForbiddenHost) as exc:
                self.health.record_failure()
                self._note_fallback(method, f"{type(exc).__name__}: {exc}"[:120])
            else:
                # **"200 但一行都没解析出来"不能算成功**（v0.2.166，审查发现）：
                # 上游被限频/WAF 拦、或正文整体变形时常常回 200 + 无效内容，
                # 数据源内部返回 `{}`。原来这里无条件 `record_success()`，
                # 把连续失败计数清零 → `upstream_dead` 永远不触发，面板只是变空。
                # 只在**要了代码却一行都没有**时判失败：请求本身为空（无标的）不算。
                degenerate = self._degenerate(method, args, result)
                if self._mono() - started <= SLOW_S and not degenerate:
                    self.health.record_success()
                    self.primary_hits += 1
                    return result, _name_of(self.primary)
                # 慢响应/空结果落到备源：记下"为什么退"
                self._note_fallback(method, "慢响应" if self._mono() - started > SLOW_S else "空结果")
                self.health.record_failure()      # 慢响应或空结果同样算一次失败

        # **备源同样要判"200 但一行都没有"**（v0.2.177，审查发现）：v0.2.166 只修了
        # 主源那一支，备源这里直接 return，于是上游整体被拦时——主源退化 → 落到
        # 备源 → 备源也回 `{}` → 调用方看到"成功、0 行"，`snapshot._write_cache`
        # 用空 rows 覆盖掉上一份好快照，`upstream_dead` 永不触发（watchdog 的
        # `loop_last_tick_at` 还照常推进）。判法必须和主源一致，否则两个分支行为不同。
        result = getattr(self.fallback, method)(*args, **kwargs)
        if self._degenerate(method, args, result):
            self.health.record_failure()
            raise UpstreamError(f"备源 {_name_of(self.fallback)} 也要了代码却一行没有: {method}")
        # **备源成功不能把主源的失败计数清零**：计数统计的是"主源还能不能用"，
        # 备源兜住了不等于主源恢复了。原来这里调 `record_success()`，等于
        # 只要备源一直正常、主源就永远显示"可用"——`upstream_dead` 永不触发。
        self.fallback_hits += 1
        return result, _name_of(self.fallback)

    def _note_fallback(self, method: str, reason: str) -> None:
        """记下这次降级（内存里，不写库）。

        **不写库是有意的**：`_call` 在限速器的临界路径上，每次快照都多一次
        INSERT 会把 3 秒的池轮询拖慢，而且这些计数本来就是"进程视角的近期趋势"。
        要持久化的话交给 `upstream_calls`（那里已有每次请求的记账）。
        """
        self.last_fallback = {"method": method, "reason": reason,
                              "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    def source_stats(self) -> dict:
        """降级统计，供 `/api/status` 暴露（`primary` 可用率一眼可见）。"""
        total = self.primary_hits + self.fallback_hits
        return {
            "primary": _name_of(self.primary),
            "fallback": _name_of(self.fallback),
            "primary_hits": self.primary_hits,
            "fallback_hits": self.fallback_hits,
            "fallback_ratio": (self.fallback_hits / total) if total else 0.0,
            "last_fallback": self.last_fallback,
            "upstream_dead": not self.health.available(),
        }


def _as_mono(mono) -> Callable[[], float]:
    """接受可调用对象或带 `.now()` 的时钟实例（`FakeMono`）。"""
    if mono is None:
        return time.monotonic
    if callable(mono):
        return mono
    return mono.now


def _name_of(source) -> str:
    return getattr(source, "name", type(source).__name__.lower())
