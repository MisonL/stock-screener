-- `sector_member(code)` 索引（v0.2.234）。
--
-- 主键是 `(sector, code)`，按 code 反查「这只票属于哪个板块」只能全表扫。
-- 行业投影（`jobs/eod.py::sync_stock_industry`）与断链判据
-- （`industry_projection_gap`）都要对每只票按 code 反查：
-- 生产实测 5583 只票 × 10,463 行成分股 ≈ 5800 万次行访问，一次查询 683ms。
-- 08:50 的成分股刷新是在写锁里跑这个的，秒级占用会把每秒的 tick 和
-- 30 秒的心跳堵住——心跳被跳过超过阈值就会被 watchdog 判死。
CREATE INDEX IF NOT EXISTS idx_sector_member_code ON sector_member(code);
