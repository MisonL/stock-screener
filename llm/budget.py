"""双池日预算（§7.5.1）。

**两个池各算各的**：对话把额度烧爆不该让盯盘闭嘴——那是两件优先级完全不同的事。

口径钉死：
- `day` 是**自然日**（`YYYYMMDD`），不是交易日：周末/节假日对话同样花当天的钱。
- 字段名必须是 SDK 的 `prompt_tokens` / `completion_tokens`；写成 `total_tokens`
  会让日预算恒 0、永远不触发。
"""
from __future__ import annotations

import time

#: 记账故障标志置位期间，每隔这么久放行一次"真扣一次"的探测。
#: 太短会在锁竞争时反复撞 busy_timeout（5 秒），太长会让自愈延迟。
#: 字符 → token 的换算系数（**实测校准，不是拍的**）。
#:
#: 生产 `token_audit` 的 247 条真实 `prompt_tokens` 反推：token/字符
#: 中位 **0.383**、P90 0.475、P99 0.511、最大 **0.530**。
#:
#: 旧实现（v0.2.102 及之前）到处写死 `chars * 1.2`——"中文 1 字 ≈ 1 token
#: 再留 20%"。但那 3.1 倍的高估让 11-20 的 5.5M 额度在 13:27 就用完了
#: （真实只花了 1.87M）。原因：上下文大半是 JSON（工具 schema、工具返回），
#: JSON 标点 tokenize 极省，实测 ~0.43 token/字符。
#:
#: 取 **0.85**（v0.2.189）：原值 0.7 是 2026-11 早期用 247 条样本标定的
#: （当时 P90 0.475、最大 0.530）。到 12-01，生产自己的告警连续报了
#: `budget_under_reserved`：最近 50 次调用真实用量已达预扣的 **86%**（阈值 85%），
#: 当日实测真实/预扣 = **96.1%**——安全余量只剩 4%，而设计意图是留 32%。
#:
#: 原因是上下文构成变了：工具返回的 JSON 占比上升，token 密度比早期高。
#: 按当日反推 `real/chars ≈ 0.673`，取 0.85 可把余量恢复到约 26%。
#:
#: **必须偏高**：低估会让真实花费突破额度上限，而 `deduct()` 没有退款路径。
#:
#: **放在 `llm/budget.py`**是因为 agent 池和 chat 池都要用。以前两处各写一份
#: `1.2`，改一处就会漂——第六轮评审正是靠"chat 池比值偏低"发现探针被稀释的。
CHARS_TO_TOKENS = 0.85

WRITE_FAILED_PROBE_S = 30.0

from core.clock import SystemClock as _SystemClock


class Budget:
    def __init__(self, conn, pool: str, limits, clock=None):
        if pool not in ("agent", "chat"):
            raise ValueError(f"未知的预算池 {pool!r}")
        try:
            self.limit_in, self.limit_out = int(limits[0]), int(limits[1])
        except (IndexError, TypeError) as exc:
            raise ValueError(f"预算上限必须是 (输入, 输出) 两维，收到 {limits!r}") from exc
        # **0 = 该维度不限**（v0.2.256，2026-12-19 运维决定不限制日预算）：
        # 与 `llm.timeouts.agent_call_s: 0` = 不设超时同一惯例。负数是配错，
        # 直接报错——错了要响，不能默默当成"不限"。
        if self.limit_in < 0 or self.limit_out < 0:
            raise ValueError(f"预算上限不能为负（0 表示不限），收到 {limits!r}")
        self.conn = conn
        self.pool = pool
        # **必须按上海时区的自然日**：容器 TZ=UTC 时 `datetime.now()` 会在北京时间
        # 00:00–08:00 把用量记到前一天，额度要到早上 8 点才重置
        self.clock = clock if clock is not None else _SystemClock()

    # ---- 不限（上限配 0） ------------------------------------------------

    @property
    def unlimited_in(self) -> bool:
        return self.limit_in <= 0

    @property
    def unlimited_out(self) -> bool:
        return self.limit_out <= 0

    @property
    def unlimited(self) -> bool:
        """两维都不限。**上限不限，账照记**：`deduct()` 照常扣、`audit()` 照常写。"""
        return self.unlimited_in and self.unlimited_out

    # ---- 读 --------------------------------------------------------------

    @property
    def day(self) -> int:
        return int(self.clock.now().strftime("%Y%m%d"))

    def _row(self):
        return self.conn.execute(
            "SELECT tokens_in, tokens_out FROM llm_budget WHERE day = ? AND pool = ?",
            (self.day, self.pool)).fetchone()

    def _used(self) -> tuple[int, int]:
        row = self._row()
        return (row[0], row[1]) if row else (0, 0)

    def remaining(self) -> tuple[float, float]:
        """剩余额度。**不限的维度返回 `inf`**（上限配 0，v0.2.256）——
        调用方（`agent/main.py::_budget_exhausted_now`）的 `< MIN_TURN` 比较
        对 inf 恒为 False，不用再记一个"是不是不限"的分支。"""
        used_in, used_out = self._used()
        rem_in = float("inf") if self.unlimited_in else max(0, self.limit_in - used_in)
        rem_out = float("inf") if self.unlimited_out else max(0, self.limit_out - used_out)
        return rem_in, rem_out

    def allow(self, est_in: int, est_out: int) -> bool:
        """按**未截零**的原始总量判断：已经超限时 `remaining` 是 0，
        用剩余量比较会让 `allow(0, 1)` 在超限后依然为真、额度形同虚设。"""
        used_in, used_out = self._used()
        ok_in = self.unlimited_in or used_in + est_in <= self.limit_in
        ok_out = self.unlimited_out or used_out + est_out <= self.limit_out
        return ok_in and ok_out

    # ---- 保守扣减（硬上限的唯一落点）-------------------------------------

    def deduct(self, est_in: int, est_out: int) -> bool:
        """**不可退还地**扣掉一次网络请求的保守额度，够了返回 True。

        这就是硬上限的全部实现：每个 attempt 发出前扣「输入估算 + max_tokens」，
        之后**没有任何退款路径**。预算表因此是「已扣保守值」，永远不会少记。

        为什么不要「预留 + 对账」：那套机制要求调用方在结束时把估计换成实际，
        于是产生了三类无法补干净的漏洞（第九轮实测）——部分 attempt 未知与已知
        相抵、在途取消按零 usage 退款、跨池共享故障标记被无关成功清除。
        保守扣减把「花超」的可能性从机制上排除，代价是提前耗尽额度。

        记账故障在这里 fail-closed，且**按池隔离**：agent 写失败不该锁死 chat。
        """
        est_in = max(0, int(est_in or 0))
        est_out = max(0, int(est_out or 0))
        # **故障标志不能"一置永置"**（v0.2.93 修的 S-a）。
        #
        # 原来的写法是 `if self._write_failed(): return False` —— 直接短路。
        # 而自动清除挂在 `_try_deduct()` 里，于是**生产路径永远执行不到清除**：
        # 一次 SQLite 写锁抖动置上标志，之后每次 `deduct()` 都在 syscall 前返回
        # False，标志再也无人清除。`job_state` 的键里没有日期，所以这不是
        # "当天失效"，是**永久**失效——只能手工 DELETE，而 `preflight.py`
        # 又会因这个键拦住下一次部署。
        #
        # 现在改成**定期放行探测**：连续失败时仍 fail-closed（不让调用方
        # 一次次去撞锁），但每隔 PROBE 秒真试一次，写恢复正常就自愈。
        if self._write_failed() and not self._probe_allowed():
            return False
        try:
            return self._try_deduct(est_in, est_out)
        except Exception:                                  # noqa: BLE001
            # **SQLite 写锁/写失败必须 fail-closed**：让 `OperationalError` 抛出去，
            # 调用方会把它当成 "LLM 调用异常"，于是一次**根本没发出去**的请求
            # 被记成一整轮（F-34 的「一轮收场」口径被污染），而且下次唤醒照样重试。
            # 返回 False 才是「预算不可用」的正确语义。
            #
            # **同时留下按池标志**：`_write_failed()` 的读方（`agent/loop.py` 的
            # 推送前检查、`agent/main.py` 的心跳 detail、preflight）都要能看到
            # 「这个池的记账坏了」。没有写入方时这些检查是死代码。
            self._mark_write_failed()
            return False

    def _probe_allowed(self) -> bool:
        """故障标志在置位期间，是否到了可以再试一次的时刻。

        **必须定期真试**：`_try_deduct()` 成功时会清标志，若这里永远返回 False，
        清除路径就成了死代码（这正是 v0.2.91 犯的错）。
        """
        now = time.monotonic()
        last = getattr(self, "_last_probe_at", None)
        if last is not None and now - last < WRITE_FAILED_PROBE_S:
            return False
        self._last_probe_at = now
        return True

    def probe_recovery(self) -> bool:
        """**记账标志置位期间，由外部定期探一次**（v0.2.167）。

        为什么需要它：清除标志挂在 `_try_deduct()` 成功扣减上，而
        `agent/main.py::_once()` 一旦读到 `budget_exhausted=True` 就**整轮跳过**
        ——poll / 心跳 / 闹钟 / 开盘全不跑，于是 `deduct()` 永远不会被调用，
        探测也就永远到不了。一次写锁抖动（push 的 `BEGIN IMMEDIATE` 撞上 EOD
        长事务）就能让 agent 停到有人手工 `DELETE` 那个键为止，
        而 watchdog 的 `agent_stalled` / `llm_down` 也会因同一标志静音。

        这里用**一次零额度写入**探活：写进去了就说明记账恢复，顺手清标志。
        返回是否已恢复；`_probe_allowed()` 负责限频，不会变成撞锁风暴。
        """
        if not self._write_failed():
            return True
        if not self._probe_allowed():
            return False
        try:
            with self.conn:
                cur = self.conn.execute(
                    "UPDATE llm_budget SET tokens_in = tokens_in + 0, tokens_out = tokens_out + 0"
                    " WHERE day = ? AND pool = ?", (self.day, self.pool))
                if not cur.rowcount:
                    # 当天行还没建（首启/跨日）：建一行同样算"写得进去"
                    self.conn.execute(
                        "INSERT OR IGNORE INTO llm_budget(day, pool, tokens_in, tokens_out)"
                        " VALUES (?,?,0,0)", (self.day, self.pool))
                self.conn.execute("DELETE FROM job_state WHERE name = ?",
                                  (f"budget.write_failed:{self.pool}",))
            return True
        except Exception:                                  # noqa: BLE001 —— 探活失败就是还没恢复
            import logging
            logging.getLogger("budget").warning(
                "预算记账探活失败（池 %s），继续 fail-closed", self.pool)
            return False

    def _mark_write_failed(self) -> None:
        """置本池故障标志。**写不进去也不能抛**：调用方已经在失败路径上。"""
        import logging

        # **置位同时记下探测起点**：否则"刚失败"和"很久没试过"无法区分，
        # 下一次 `deduct()` 会立刻放行探测，等于没有 fail-closed。
        self._last_probe_at = time.monotonic()
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT OR REPLACE INTO job_state(name, value) VALUES (?, '1')",
                    (f"budget.write_failed:{self.pool}",))
        except Exception:                                  # noqa: BLE001
            logging.getLogger("budget").warning(
                "预算写失败标志也无法写入（池 %s）", self.pool, exc_info=True)

    def _try_deduct(self, est_in: int, est_out: int) -> bool:
        # 条件按维度拼：**不限的维度没有上限条件**（上限配 0，v0.2.256），
        # 但仍照常累加——账要记，只是不拦。
        where = "day = ? AND pool = ?"
        params: list = [est_in, est_out, self.day, self.pool]
        if not self.unlimited_in:
            where += " AND tokens_in + ? <= ?"
            params += [est_in, self.limit_in]
        if not self.unlimited_out:
            where += " AND tokens_out + ? <= ?"
            params += [est_out, self.limit_out]
        with self.conn:
            cur = self.conn.execute(
                "UPDATE llm_budget SET tokens_in = tokens_in + ?, tokens_out = tokens_out + ?"
                f" WHERE {where}", params)
            if cur.rowcount:
                # **成功扣减就清掉故障标志**（v0.2.90 修的 M5）。
                # 原来 `clear_write_failed()` 在生产里**零调用者**：一次写锁抖动置上
                # `budget.write_failed:agent` 之后，`agent/main.py` 会把它读成
                # `budget_exhausted=True`，于是当天剩下的时间**所有闹钟都被跳过**
                # （回访一条都不跑），而且 watchdog 的两条规则还会因同一标志静音。
                # 一个能自己恢复的瞬时故障不该有"永久"的效果。
                # 这里是最自然的清除点：扣减成功就证明记账恢复正常了。
                try:
                    self.conn.execute("DELETE FROM job_state WHERE name = ?",
                                      (f"budget.write_failed:{self.pool}",))
                except Exception:                          # noqa: BLE001
                    pass                                   # 清不掉不影响扣减结果
                return True
            if self._row() is not None:
                return False
            self.conn.execute(
                "INSERT OR IGNORE INTO llm_budget(day, pool, tokens_in, tokens_out)"
                " VALUES (?,?,0,0)", (self.day, self.pool))
        return self.deduct(est_in, est_out)

    def audit(self, usage, *, unknown: bool = False, est_in: int = 0,
              est_out: int = 0, attempt_seq: int = 1) -> None:
        """把**真实用量**写进审计表（`token_audit`），不动预算表。

        预算表记的是保守已扣值，二者不相等是设计而不是缺陷；差异只能在审计里
        看（`estimated=1` 表示 SDK 没给 usage，那一行没有真实值）。
        """
        real_in = real_out = None
        is_unknown = bool(unknown) or usage is None
        if not is_unknown:
            real_in = int(getattr(usage, "prompt_tokens", 0) or 0)
            real_out = int(getattr(usage, "completion_tokens", 0) or 0)
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO token_audit(ts, pool, real_in, real_out, estimated,"
                    " reserve_in, reserve_out, attempt_seq) VALUES (?,?,?,?,?,?,?,?)",
                    (self.clock.now().isoformat(), self.pool, real_in, real_out,
                     1 if is_unknown else 0, int(est_in or 0), int(est_out or 0),
                     int(attempt_seq or 1)))
        except Exception:                                  # noqa: BLE001
            # 审计写失败不影响预算安全（额度已经扣了），但必须留痕
            import logging

            logging.getLogger("budget").warning("token_audit 写入失败", exc_info=True)

    def _write_failed(self) -> bool:
        """本池上一次记账是否失败（**按池隔离**）。"""
        try:
            row = self.conn.execute(
                "SELECT value FROM job_state WHERE name = ?",
                (f"budget.write_failed:{self.pool}",)).fetchone()
        except Exception:                                  # noqa: BLE001
            return True                                    # 读不到就 fail-closed
        return bool(row and row[0])

    def clear_write_failed(self) -> None:
        """确认本池记账恢复正常后清除故障标志。"""
        with self.conn:
            self.conn.execute("DELETE FROM job_state WHERE name = ?",
                              (f"budget.write_failed:{self.pool}",))

    def charge(self, usage, *, est_in: int = 0, est_out: int = 0) -> None:
        """兼容入口：等价于「先按估计扣减，再审计真实用量」。

        新代码请直接用 `deduct()`（发请求前）+ `audit()`（收到结果后）。
        """
        self.deduct(est_in, est_out)
        self.audit(usage, unknown=usage is None, est_in=est_in, est_out=est_out)
