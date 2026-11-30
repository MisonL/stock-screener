-- 高频轮询表的索引（2026-11-30）。
--
-- 四个端点都在按日期过滤，而这几张表原来**只有 ts 或 event_id 上的索引**，
-- 于是每次查询都是全表扫描：
--
--   /api/status   -> event_log / signals / push_log 各一次 count(*)
--   /api/signals  -> signals WHERE trade_date = ?
--   /api/agent-log-> agent_turn WHERE substr(ts,1,10) = ?
--
-- 而 /api/status 每 10 秒被首页拉一次、/api/signals 每 15 秒一次。
-- 表还在增长：event_log 保留 30 天、signals **没有任何清理链**、
-- agent_turn 空转日单日上万行。
CREATE INDEX IF NOT EXISTS idx_event_trade_date ON event_log(trade_date);
CREATE INDEX IF NOT EXISTS idx_signals_trade_date ON signals(trade_date);
CREATE INDEX IF NOT EXISTS idx_push_trade_date ON push_log(trade_date);
