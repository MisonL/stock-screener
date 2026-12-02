/**
 * 把观察池的箱体画到 K 线上。
 *
 * **必须用 `box_high_raw / box_low_raw`**：详情页默认 `adjust=raw`（§7.5.2），
 * 复权价与 raw 价差着几倍因子，用 adj 画出来的箱体会浮在图表外。
 */
export type PoolRow = {
  trade_date: number;
  market: string;
  code: string;
  rank: number;
  score: number;
  factors: Record<string, number>;
  box_days: number;
  box_high_adj: number;
  box_low_adj: number;
  box_high_raw: number;
  box_low_raw: number;
  close_raw: number;
  box_vol_mean: number;
  pos_in_box: number;
  a_group_discounted?: number | boolean;
  b4_degenerate?: number | boolean;
};

export type KBar = { date: number; open: number; high: number; low: number; close: number; volume: number };
export type Overlay = { kind: "hline"; value: number; label: string };

/** 两条都要是有限数字才画：半条箱体线会让人以为另一半在图外。 */
function _finite(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

/** `adjust` 与 `/api/kline` 的模式必须一致：raw 图配 raw 箱体，adj 图配 adj 箱体。 */
export type AdjustMode = "raw" | "adj";

export function boxOverlay(
  pool: PoolRow,
  bars: KBar[],
  adjust: AdjustMode = "raw",
): Overlay[] {
  if (!pool || bars.length === 0) return [];
  void bars;
  // **缺字段就什么都不画**，绝不能把 `undefined` 放进 Overlay。
  //
  // 2026-11-27 实机复现：`/api/pool` 的行一旦没有 `box_high_raw`（旧数据、
  // 迁移中途、某列 NULL 都可能），这里返回 `{value: undefined}`，
  // 下游 `KLineChart` 的 `o.value.toFixed(2)` 直接抛异常 →
  // **整个个股页面白屏**。不是少画一条线，是整页没了。
  // 画图函数的输入是外部数据，必须假定字段可能缺。
  // **模式必须与 K 线一致**（v0.2.194）：原来不论看 raw 还是前复权都画 raw 箱体，
  // 切到前复权时两条线与图差 6%~19%（实测偏差取决于除权幅度）。
  // 缺 adj 数据时**退回 raw 而不是不画**：画一条略偏的线，
  // 好过让用户以为"这只票没有箱体"。但只在 raw 缺失时才什么都不画。
  const hi = adjust === "adj" && _finite(pool.box_high_adj) ? pool.box_high_adj : pool.box_high_raw;
  const lo = adjust === "adj" && _finite(pool.box_low_adj) ? pool.box_low_adj : pool.box_low_raw;
  if (!_finite(hi) || !_finite(lo)) return [];
  return [
    { kind: "hline", value: hi, label: "箱顶" },
    { kind: "hline", value: lo, label: "箱底" },
  ];
}

/** 现价在箱体里的位置（0 = 箱底，1 = 箱顶）；箱体退化时返回 null。 */
export function posInBox(pool: Pick<PoolRow, "box_high_raw" | "box_low_raw">, price: number): number | null {
  const span = pool.box_high_raw - pool.box_low_raw;
  if (!(span > 0)) return null;
  return (price - pool.box_low_raw) / span;
}
