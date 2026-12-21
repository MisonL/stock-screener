import { usePoll } from "../lib/api";
import { colorVar } from "../lib/colors";
import { Link } from "../components/Link";
import { ErrorNote, Loading, StaleNote } from "../components/Status";

type Signal = { id: number; ts: string; code: string; kind: string; level: string; read_at: string | null };

/** 突破与跌破分两栏（§8.3）：一栏混排时，风险信号会被机会信号淹掉。 */
/**
 * 一列信号。**必须定义在组件外面**（2026-11-28 修）。
 *
 * 原先它定义在 `Signals` 的函数体里：每次渲染都会生成一个**新的组件类型**，
 * React 因此认为整棵子树换人了，把列里的 DOM 全部卸载重建 ——
 * 滚动位置、焦点、动画全部丢失，而且列表越长越明显。
 * 这类"内联组件"在代码里看起来毫无问题，只有渲染行为会暴露它。
 */
/**
 * 信号方向 -> 颜色。**只看数据**，不看它被分到哪一列。
 *
 * `kind` 是后端给的枚举；出现没见过的值时返回中性色 ——
 * 猜一个方向比不显示颜色更糟（读者会据此判断买卖方向）。
 */
function kindColor(kind: string): string {
  if (kind === "breakout") return colorVar(1);
  if (kind === "breakdown") return colorVar(-1);
  return "var(--flat)";
}

function Column({ title, items, loaded }: { title: string; items: Signal[]; loaded: boolean }) {
  return (
    <div className="col" style={{ flex: 1, minWidth: 280 }}>
      <h3>{title}（{items.length}）</h3>
      <ul className="list">
        {items.map((s) => (
          <li key={s.id}>
            <Link to={`/stock/${s.code}`}>{s.code}</Link>
            {/* 颜色跟**数据自己的 kind** 走，不跟列标题（2026-11-28 修）。
                原先写的是 `title === "突破" ? 1 : -1`：万一后端把一条
                breakdown 放进突破列（分类逻辑变了、或接口返回了没见过的
                kind），颜色就是错的 —— 而且错得看不出来，因为整列一个色。
                未知 kind 用中性色，不猜。 */}
            <span style={{ color: kindColor(s.kind) }}>{s.level}</span>
            <span className="muted">
              {typeof s.ts === "string" && s.ts.length >= 19 ? s.ts.slice(11, 19) : "—"}
              {s.read_at ? " · 已读" : ""}
            </span>
          </li>
        ))}
        {/* 加载中不写「无」——那会被读成「今天没有信号」 */}
        {items.length === 0 && loaded && <li className="muted empty">无</li>}
      </ul>
    </div>
  );
}

export function Signals({ market }: { market: string }) {
  const { data, error, state, stale } = usePoll<{ rows: Signal[] }>(
    `/api/signals?market=${market}`, 10_000);
  const rows = data?.rows ?? [];
  const breakout = rows.filter((r) => r.kind === "breakout");
  const breakdown = rows.filter((r) => r.kind === "breakdown");
  // ⚠️ 未知 kind **不许丢**（2026-11-28）：
  // 原先只 filter 上面两种，后端一旦新增一种 kind（或拼错），那条信号就
  // 从页面上**彻底消失** —— 没有报错、没有计数变化，读者只会觉得"今天没这条"。
  // 这与本轮反复出现的"有数据被呈现成没有"是同一个病。
  // 单独一列显示，未知方向用中性色。
  const other = rows.filter((r) => r.kind !== "breakout" && r.kind !== "breakdown");

  return (
    <section>
      <h2>信号</h2>
      {state === "loading" && <Loading label="正在拉取信号…" />}
      {state === "error" && error && <ErrorNote error={error} what="信号" />}
      {stale && error && <StaleNote error={error} what="信号" />}
      <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
        <Column title="突破" items={breakout} loaded={state === "ok"} />
        <Column title="跌破" items={breakdown} loaded={state === "ok"} />
        {other.length > 0 && (
          <Column title="其他类型" items={other} loaded={state === "ok"} />
        )}
      </div>
    </section>
  );
}
