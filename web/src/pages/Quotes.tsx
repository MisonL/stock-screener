import { useState } from "react";
import { colorVar } from "../lib/colors";
import { usePoll } from "../lib/api";
import { Link } from "../components/Link";
import { ErrorNote, Loading, StaleNote } from "../components/Status";

type Quote = { code: string; name?: string; price: number; prev_close: number; volume: number };

/** 一次最多渲染多少行。
 *
 * 全市场 5500+ 只，**整张表塞进 DOM 每 30 秒重渲染一次**：手机上滚动卡、
 * 首屏要等全部节点建完。这里硬性封顶，并给一个筛选框——要看具体某只票，
 * 输代码/名称比在 5000 行里滚到底快得多。
 */
const MAX_ROWS = 200;

export function Quotes() {
  // 行情列表 30 秒轮询（全市场快照本来就 30 秒一刷）
  const { data, error, state, stale } = usePoll<{ as_of: string | null; rows: Quote[] }>(
    "/api/quotes", 30_000);
  const all = data?.rows ?? [];
  const [query, setQuery] = useState("");

  const keyword = query.trim().toLowerCase();
  const matched = keyword
    ? all.filter(
        (q) =>
          q.code.toLowerCase().includes(keyword) ||
          (q.name ?? "").toLowerCase().includes(keyword),
      )
    : all;
  const rows = matched.slice(0, MAX_ROWS);

  return (
    <section>
      <h2>
        行情{" "}
        {data?.as_of && <small className="muted">{data.as_of}</small>}
      </h2>

      {state === "loading" && <Loading label="正在拉取行情…" />}
      {state === "error" && error && <ErrorNote error={error} what="行情" />}
      {stale && error && <StaleNote error={error} what="行情" />}

      {/* **空态判 `all`，不是过滤后的 `rows`**：输入一个不存在的关键字时，
          原来会同时显示"共 2 只，显示 0 只"和"快照还没到"——把"筛不到"
          说成"数据源没数据"，正是这次改动想消灭的"没取到 ≠ 没有"。 */}
      {state === "ok" && all.length === 0 && (
        <p className="muted empty">快照还没到（数据源本轮可能没返回）</p>
      )}
      {state === "ok" && all.length > 0 && matched.length === 0 && (
        <p className="muted empty">没有匹配的代码或名称</p>
      )}

      {all.length > 0 && (
        <p>
          <input
            type="search"
            placeholder="输入代码或名称筛选"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="筛选行情"
          />{" "}
          <small className="muted">
            共 {all.length} 只，显示 {rows.length} 只
            {matched.length > MAX_ROWS ? `（前 ${MAX_ROWS} 条，请输入关键字缩小范围）` : ""}
          </small>
        </p>
      )}

      {rows.length > 0 && (
        <table>
          <thead>
            <tr><th>代码</th><th>名称</th><th>现价</th><th>涨跌</th></tr>
          </thead>
          <tbody>
            {rows.map((q) => {
              // **两侧都要判**（2026-11-29）：原先只判 `prev_close`，
              // 于是 price 为 null -> 0/prev-1 = **-100%**、price 键缺失 ->
              // **NaN%**、price 为 0（停牌/无效报价）-> -100%。三者在界面上
              // 都是一个具体的数字并按"跌"着绿，而同一行的价格列显示"—"，
              // 自相矛盾。同仓 Stock.tsx 早就用 `Number.isFinite` 双侧判过 ——
              // `/api/quotes` 的行是逐字段透传，这种组合确实会返回。
              const priceOk = Number.isFinite(q.price) && q.price !== 0;
              const chg = priceOk && Number.isFinite(q.prev_close) && q.prev_close !== 0
                ? (q.price / q.prev_close - 1) * 100
                : null;
              const color = chg === null ? undefined : { color: colorVar(chg) };
              return (
                <tr key={q.code}>
                  <td><Link to={`/stock/${q.code}`}>{q.code}</Link></td>
                  <td>{q.name ?? ""}</td>
                  {/* **与涨跌幅列同一判据**（2026-11-29）：原先这里用
                      `typeof q.price === "number"`，而 0 是 number ——
                      price=0 时同一行印出「0.00」和「—」两个相反结论：
                      价格列说这只票现价 0 元，紧邻的涨跌列说"无数据"。
                      而后端 `num()` 把上游的 "0.000" 解析成 0.0 而不是 None
                      （`notify/dispatcher.py` 也是用 `if not price` 当没报价），
                      所以 0 的含义是"没有有效报价"不是"跌到 0 元"。 */}
                  <td style={color}>{priceOk ? q.price.toFixed(2) : "—"}</td>
                  <td style={color}>{chg === null ? "—" : `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}
