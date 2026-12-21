import { Fragment, useState } from "react";
import { usePoll } from "../lib/api";
import { Link } from "../components/Link";
import { ErrorNote, Loading, StaleNote } from "../components/Status";

type Row = {
  code: string; rank: number; score: number; box_days: number; close: number;
  box_high: number; box_low: number; pos_in_box: number; factors: string | Record<string, number>;
};

export function Pool({ market }: { market: string }) {
  const { data, error, state, stale } = usePoll<{ trade_date: number | null; rows: Row[] }>(
    `/api/pool?market=${market}`, 3_000);
  const [open, setOpen] = useState<string | null>(null);

  // `JSON.parse` 必须守卫：`factors` 是磁盘来的字符串，手工改坏/半截写入
  // 都会抛。而它在**渲染期**被调用，一抛就整页变成错误边界兜的"渲染失败"
  // （2026-11-28 修）。解析不出来时当作"没有因子信息"，不是让页面崩。
  // 返回 `null` 表示**数据坏了**，与"确实没有因子信息"（`{}`）区分开：
  // 都显示成空对象的话，读者无法判断"这票就是没有因子"还是"读不出来"。
  const factorsOf = (raw: Row["factors"]): Record<string, number> | null => {
    // ⚠️ 后端用 `null` 表示"读不出来"（api/routes.py 在 JSON 解析失败时
    // 返回 null），用**键缺失**表示"这条记录没有因子"。两者不能都当空对象
    // （Codex 2026-11-28 P2，已用真实 API 响应复现）。
    if (raw === undefined) return {};     // 没有这个字段 = 没有因子信息
    if (raw === null) return null;        // 明确传了 null = 数据损坏
    if (typeof raw !== "string") return raw;
    try {
      const v = JSON.parse(raw || "{}");
      return v && typeof v === "object" ? (v as Record<string, number>) : null;
    } catch {
      return null;
    }
  };

  const rows = data?.rows ?? [];

  return (
    <section>
      <h2>观察池 {data?.trade_date ?? ""}</h2>

      {state === "loading" && <Loading label="正在拉取观察池…" />}
      {state === "error" && error && <ErrorNote error={error} what="观察池" />}
      {stale && error && <StaleNote error={error} what="观察池" />}
      {/* 「今天没有」是结论，只能在一份**成功拿到**的数据上说得出口 */}
      {state === "ok" && rows.length === 0 && (
        <p className="muted empty">今天还没有池子（选股任务可能还没跑）</p>
      )}

      {rows.length > 0 && (
        <table>
          <thead>
            <tr><th>#</th><th>代码</th><th>总分</th><th>箱体</th><th>位置</th></tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const f = factorsOf(r.factors);
              // f === null 表示**因子数据坏了**（不是"没有因子"）
              const discounted = Boolean(f?.a_group_discounted);
              return (
                <Fragment key={r.code}>
                  {/* **必须键盘可达**（2026-11-29）：可展开行原先只有
                      onClick —— 不用鼠标的人（键盘、读屏、触摸辅助）
                      完全打不开因子明细，而这正是"为什么这只票排第一"的
                      唯一入口。`aria-expanded` 让读屏能听出展开状态。 */}
                  <tr onClick={() => setOpen(open === r.code ? null : r.code)}
                      onKeyDown={(e) => {
                        if (e.key !== "Enter" && e.key !== " ") return;
                        e.preventDefault();          // 空格否则会滚页
                        setOpen(open === r.code ? null : r.code);
                      }}
                      tabIndex={0}
                      role="button"
                      aria-expanded={open === r.code}
                      aria-label={`${r.code} 因子明细`}
                      className={`clickable${discounted ? " discounted" : ""}`}
                      title={discounted ? "A 组已折半" : "点击查看因子明细"}>
                    <td>{r.rank}</td>
                    <td><Link to={`/stock/${r.code}`}>{r.code}</Link></td>
                    <td>{r.score?.toFixed(1)}</td>
                    <td>{r.box_days} 日</td>
                    {/* pos_in_box 可能是 null / 整个键缺失 —— `x * 100` 得
                        NaN，`.toFixed(0)` 得到字符串 "NaN"，读者会看到
                        「NaN%」。这类字段必须用 Number.isFinite 判：
                        `x === null` 挡不住 undefined 和 NaN（与 Sector.tsx
                        白屏那次同一条教训）。 */}
                    <td>
                      {Number.isFinite(r.pos_in_box)
                        ? `${((r.pos_in_box as number) * 100).toFixed(0)}%`
                        : "—"}
                    </td>
                  </tr>
                  {open === r.code && (
                    <tr>
                      <td colSpan={5}>
                        {f === null ? (
                          <p className="bad" role="alert">
                            因子明细读取失败（数据损坏）—— 不代表这只票没有因子。
                          </p>
                        ) : (
                          <pre>{JSON.stringify(f, null, 2)}</pre>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}
