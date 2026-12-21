"""**送不出去的通知要补发**（v0.2.174）。

生产实测：`push_log` 里 28 条 `status='failed'` 的通知**永远不会被重试**。
其中 17 条是 `disk_p1`/`disk_p2`（磁盘涨到 85% 那两天），6 条是
`push_channel_down`——也就是说：**最需要送达的那批告警，恰好一条都没到手机上**。

两种"没发出去"必须分开对待：

- `suppressed`：日上限/去抖**主动压制**，重发就是刷屏 → **本模块不碰**；
- `failed`：ntfy 瞬时故障（5xx、连接断、超时）→ 消息还在，应该补发。

补发**不重跑 LLM**：正文就存在 `push_log.body` 里，按 `kind` 从
`templates._ALERT_TITLE` 还原标题即可。所以它比"让事件重跑一个回合"便宜得多，
也不会动到 push → loop → journal 那条链路。
"""

from __future__ import annotations

import logging

from notify.templates import _ALERT_TITLE, render_alert

log = logging.getLogger("retry")

DEFAULT_WINDOW_H = 24       # 只补最近一天：更早的通知已经没有时效价值
DEFAULT_MAX_RETRIES = 3     # 封顶，避免对一条永远发不出去的消息死磕
DEFAULT_LIMIT = 20          # 单轮最多补几条，别把 ntfy 打成连发


class _null_lock:
    """占位上下文：调用方没传写锁时（单测/脚本）退化成不加锁。"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def retry_failed(conn, ntfy, cfg, clock, *, secret=None, window_h: int = DEFAULT_WINDOW_H,
                 max_retries: int = DEFAULT_MAX_RETRIES, limit: int = DEFAULT_LIMIT,
                 write_lock=None) -> dict:
    """补发 `push_log` 里最近 `window_h` 小时内的 `failed` 告警。

    返回 `{"tried": n, "recovered": k, "still_failed": m}`，便于日志与测试断言。
    """
    kinds = tuple(_ALERT_TITLE)
    if not kinds:
        return {"tried": 0, "recovered": 0, "still_failed": 0, "abandoned": 0}
    # 演练闸：`SS_DRILL=1` 时**任何外发都只记日志**。dispatcher / agent.push 都接了，
    # 补发这条新出口原本漏了——演练库里的 failed 行会被真的发到手机上。
    from notify.drill import drill_skip

    if drill_skip("retry"):
        return {"tried": 0, "recovered": 0, "still_failed": 0, "abandoned": 0}

    from datetime import timedelta

    cutoff = (clock.now() - timedelta(hours=window_h)).isoformat()
    marks = ",".join("?" for _ in kinds)
    rows = conn.execute(
        f"SELECT id, kind, level, body, retries FROM push_log p"
        f" WHERE status = 'failed' AND kind IN ({marks})"
        f" AND ts >= ? AND retries < ?"
        # **同一 kind 后来已经成功送达过，就不要补了**：磁盘巡检每 10 分钟一轮，
        # ntfy 抖 40 分钟就是 4 条 failed；恢复那一分钟里补发会连着弹 2~3 条
        # 一模一样的告警。补发的意义是"别丢"，不是"补课补全套"。
        f" AND NOT EXISTS (SELECT 1 FROM push_log p2 WHERE p2.kind = p.kind"
        f"   AND p2.status = 'accepted' AND p2.ts > p.ts)"
        # **`push_channel_down` 落库时 body 是 NULL**（dispatcher 与 agent/push 两条
        # 路径都只写了 error），只按 body 过滤会让白名单里这个 kind 永远选不中——
        # 名义上覆盖了、实际一条补不到。
        f" AND ((body IS NOT NULL AND body != '') OR kind = 'push_channel_down')"
        f" ORDER BY id LIMIT ?",
        (*kinds, cutoff, max_retries, limit)).fetchall()

    # **发布在锁外、写库在锁内**：`ntfy.publish` 是网络调用（可能几秒），
    # 而 `write_lock` 是 jobs 里 tick/快照共用的那把锁——持锁发通知会把整条链路
    # 卡住（backup_job 的注释里记过同样的教训）。这里先收结果，最后一次性回写。
    tried = recovered = 0
    pending_writes: list[tuple] = []
    for pid, kind, level, body, retries in rows:
        tried += 1
        # **`render_alert` 不在 try 里，level 非法会把整批炸掉**：`_ALERT_PRIORITY`
        # 只有 P0/P1/P2 三个键，遇到 `P3`/空/脏值直接 KeyError，而这个异常会
        # 冒出 `retry_failed`、被调度器兜住 → 整批（包括本来能补发的）全不发。
        # 单条脏数据不该拖垮一批。
        safe_level = level if level in ("P0", "P1", "P2") else "P2"
        if not body:
            body = "推送通道此前连续失败，这段时间的通知可能没有送达（本条为恢复后的补发）"
        try:
            msg = render_alert(kind, body, cfg, level=safe_level, secret=secret)
            ntfy_id = ntfy.publish(msg)
        except Exception as exc:                       # noqa: BLE001 —— 单条失败不影响其余
            pending_writes.append(("fail", pid, f"retry:{type(exc).__name__}: {exc}"[:300]))
            continue
        pending_writes.append(("ok", pid, ntfy_id))
        recovered += 1

    # 写库阶段：**共享连接上的写必须串行**，否则会把别的线程的半条事务提前提交
    # （`core/db.py` 与 `jobs/snapshot.py` 都把这条写成了硬性约束）。
    lock = write_lock if write_lock is not None else _null_lock()
    with lock, conn:
        for state, pid, payload in pending_writes:
            if state == "ok":
                conn.execute(
                    "UPDATE push_log SET status = 'accepted', ntfy_id = ?, error = NULL,"
                    " retries = retries + 1 WHERE id = ?", (payload, pid))
            else:
                conn.execute("UPDATE push_log SET retries = retries + 1, error = ? WHERE id = ?",
                             (payload, pid))

    # **到顶放弃必须留痕**：一条 P0 赶上长时间断网，3 次之后会从候选里悄悄消失——
    # 日志只有 INFO、没有告警、没有计数，事后完全看不出"有条 P0 我们放弃了"。
    abandoned = conn.execute(
        "SELECT count(*) FROM push_log WHERE status = 'failed' AND retries >= ?",
        (max_retries,)).fetchone()[0]
    if tried and recovered < tried:
        log.warning("告警补发：试了 %d 条，只成功 %d 条", tried, recovered)
    if abandoned:
        log.warning("告警补发：已有 %d 条到顶放弃（retries>=%d）", abandoned, max_retries)
    return {"tried": tried, "recovered": recovered, "still_failed": tried - recovered,
            "abandoned": int(abandoned or 0)}
