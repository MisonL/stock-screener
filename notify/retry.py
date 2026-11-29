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


def retry_failed(conn, ntfy, cfg, clock, *, secret=None, window_h: int = DEFAULT_WINDOW_H,
                 max_retries: int = DEFAULT_MAX_RETRIES, limit: int = DEFAULT_LIMIT) -> dict:
    """补发 `push_log` 里最近 `window_h` 小时内的 `failed` 告警。

    返回 `{"tried": n, "recovered": k, "still_failed": m}`，便于日志与测试断言。
    """
    kinds = tuple(_ALERT_TITLE)
    if not kinds:
        return {"tried": 0, "recovered": 0, "still_failed": 0}

    from datetime import timedelta

    cutoff = (clock.now() - timedelta(hours=window_h)).isoformat()
    marks = ",".join("?" for _ in kinds)
    rows = conn.execute(
        f"SELECT id, kind, level, body, retries FROM push_log"
        f" WHERE status = 'failed' AND kind IN ({marks})"
        f" AND ts >= ?"
        f" AND body IS NOT NULL AND body != ''"
        f"  AND retries < ? ORDER BY id LIMIT ?",
        (*kinds, cutoff, max_retries, limit)).fetchall()

    tried = recovered = 0
    for pid, kind, level, body, retries in rows:
        tried += 1
        msg = render_alert(kind, body, cfg, level=level or "P2", secret=secret)
        try:
            ntfy_id = ntfy.publish(msg)
        except Exception as exc:                       # noqa: BLE001 —— 单条失败不影响其余
            with conn:
                conn.execute("UPDATE push_log SET retries = retries + 1, error = ? WHERE id = ?",
                             (f"retry:{type(exc).__name__}: {exc}"[:300], pid))
            continue
        with conn:
            conn.execute(
                "UPDATE push_log SET status = 'accepted', ntfy_id = ?, error = NULL,"
                " retries = retries + 1 WHERE id = ?", (ntfy_id, pid))
        recovered += 1

    if tried:
        log.info("告警补发：试了 %d 条，成功 %d 条", tried, recovered)
    return {"tried": tried, "recovered": recovered, "still_failed": tried - recovered}
