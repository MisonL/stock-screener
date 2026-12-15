# 数据源与合规

本文回答三个问题：数据从哪来、上游变了或封了怎么办、能不能拿它对外提供数据服务。
所有断言都指向代码位置，便于核对。

## 一、用了哪些接口

| 用途 | 主源（腾讯） | 备源（新浪） |
| --- | --- | --- |
| 日线 | `proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get` | `quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData` |
| 实时快照 | `qt.gtimg.cn/q=` | `hq.sinajs.cn/list=`（必须带 `Referer: https://finance.sina.com.cn`，否则 403） |
| 全市场股票列表 | —（新浪独有，`fetch_universe`） | `vip.stock.finance.sina.com.cn/.../Market_Center.getHQNodeData` |
| 行业/概念板块 | —（新浪独有） | `newSinaHy.php` / `newFLJK.php?param=class` |

代码在 `core/datasource/{tencent,sina}.py`，URL 常量都在文件头部。

**westock MCP 是可选增强，不是行情主链路**：它提供自选股、除权除息、停牌日历、
板块历史，需要**你自己的微信扫码登录态**（`mcp/westock.py`）。没配就少这四样，
其余功能不受影响——README 的「数据源」一节列了具体的降级表现。

## 二、限速与记账

- **只有 `jobs` / `backfill` / `verify_adj` 三个进程的 HTTP 客户端碰上游**
  （`jobs/main.py`、`jobs/backfill.py`、`jobs/verify_adj.py` 里构造 `Http(...)`）。
  api 与 agent 只读快照和库，不直接请求行情。
- 每个源家族一个串行限速器，间隔 **0.3 秒**（`core/http.py::RateLimiter`）；
  同家族请求排队，不并发。
- 每次请求写一行 `upstream_calls`（`core/http.py` 的 `on_request` 记账），
  由 `jobs/cleanup.py` **只保留近 2 小时**——它是「当前用量」的仪表，不是历史账本。
- 降级趋势由 `/api/status` 暴露：`primary_hits` / `fallback_hits` /
  `fallback_ratio` / `last_fallback`（`core/datasource/registry.py::source_stats`）。

## 三、上游变了/封了怎么办

**降级链**：腾讯主源 → 新浪备源，判定与冷却都在 `core/datasource/registry.py`：

- 失败判据：抛异常、响应超过 3 秒（`SLOW_S`）、或**要了代码却一行都没有**
  （`_degenerate`）。第三条是必须的——上游被 WAF 拦时常常回 200 + 空结构，
  只看状态码会以为一切正常，而空结果会覆盖掉上一份好快照。
- 连续 3 次失败（`FAIL_THRESHOLD`）→ 主源冷却 5 分钟（`COOLDOWN_S`）。
- **备源成功不清零主源失败计数**：计数统计的是「主源还能不能用」，备源兜住不等于恢复。
- 两个源都失败 → `UpstreamError` → `jobs` 侧告警（连续失败发 P0）。
- 演练开关：`SS_FORCE_FALLBACK=sina`（或 `1`）强制走备源，用来验证降级链本身。

**封禁标记**：`core/http.py` 里 `UpstreamBlocked`（403/501 或 WAF 拦截页）、
`ForbiddenHost`（禁用清单：例如 `web.ifzq.gtimg.cn` 这个域名历史上被证实会封）。

**已知封禁史**（写在这里，省得以后重复踩）：

- 东方财富接口在早期版本里被封死，已完全移除，不再尝试。
- 腾讯有 **IP 级** WAF：多进程/多实例并发拉行情会触发，表现为 403 或返回空。
  所以「一个部署只跑一份 `jobs`」是硬约束，不是性能建议。

## 四、换一个源

`core/datasource/base.py::Source` 这个 Protocol 只声明两个方法，但**实际耦合比它多**：

| 方法 | 谁在用 |
| --- | --- |
| `fetch_kline_daily(code, count, end)` | `backfill`、`eod`、`get_kline` 工具 |
| `fetch_snapshot(codes)` | `jobs/snapshot.py` 的 3 秒快照轮询 |
| `fetch_universe()` | `jobs/backfill.py`（全市场代码+名字） |
| `fetch_sector_snapshot()` | `jobs/snapshot.py`（板块快照） |
| `fetch_sector_members()` | `jobs/main.py`（板块成员） |

后三个只有 `SinaSource` 实现，且调用点直接写了 `SinaSource` / `reg.sina`
（`jobs/snapshot.py`、`jobs/main.py`、`jobs/backfill.py`、`core/datasource/registry.py`
的降级链里也有 `hasattr(fallback, "fetch_universe")`）。所以换源不是"实现两个方法"：

1. 新建 `core/datasource/<name>.py`，至少实现前两个；要在没有新浪的情况下跑通
   全市场回填/板块功能，还得实现后三个。
2. **单位必须换算成「股」**：`Bar.volume` / `Quote.volume` 的语义是股，腾讯原始
   字段是手（×100），新浪是股。换算由数据源自己承担，调用方不关心这次是谁回的。
3. 解析纪律：用 `num()` / `field()` 那样的容错读法，上游缺列时给 `None`，
   **不要在解析里抛 `KeyError`**——缺字段是常态，不是异常。
4. 改这几处绑定：`jobs/main.py` 的 `SourceRegistry(TencentSource(http), SinaSource(http))`、
   `jobs/backfill.py` 的 `SinaSource(http).fetch_universe()`、`jobs/snapshot.py` 的
   `reg.sina.fetch_sector_snapshot()`、`jobs/main.py` 的 `reg.sina.fetch_sector_members`。
   板块接口目前只有新浪实现，换掉新浪就要同时改这四处。
5. 给它自己的 `RateLimiter` 家族，并在 `jobs/main.py` / `jobs/backfill.py` 的
   `Http({...})` 里注册。
6. 在 README「数据源」与本文表格里补一行，`CHANGELOG.md` 记一条。

## 五、合规边界

- 这些都是**非官方接口**，没有授权，随时可能变更、限速或封禁。使用前请自行判断
  当地法律与你与上游之间的服务条款，风险自担。
- 项目**不提供数据分发能力**：没有对外行情 API、没有转售/再分发路径，
  推送只发给部署者自己。
- **不要多实例并发抓取同一个上游**：IP 级 WAF 会让所有实例一起被封。
- 不要把本项目当成采集框架去抓别的站点：`core/http.py` 的禁用清单与限速是给
  这三个已知行情源设计的。
- westock 相关脚本使用**你本人的**登录态，只代表你个人账号。不要做账号池、
  多账号轮换、批量注册，也不要拿它对外提供数据服务。

## 六、故障时先看哪里

| 现象 | 先看 |
| --- | --- |
| 快照一直是空的、界面不更新 | `/api/status` 的 `upstream_dead`；`upstream_calls` 最近 2 小时有没有记录 |
| 精度变差、数字对不上 | `/api/status` 的 `fallback_ratio`——很可能悄悄换了备源 |
| 一直 403/501 | `UpstreamBlocked`：换出口 IP 或等冷却，别加并发 |
| 降级链本身要验证 | `SS_FORCE_FALLBACK=sina` 起一次，看是否能正常跑完一轮 |