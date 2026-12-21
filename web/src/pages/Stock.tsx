import { useEffect, useMemo, useState } from "react";
import { getJson, usePoll } from "../lib/api";
import { Loading } from "../components/Status";
import { aggregate, type KBar, type Period } from "../lib/aggregate";
import { changeColor } from "../lib/colors";
import { boxOverlay, posInBox, type PoolRow } from "../lib/boxOverlay";

type Quote = { code: string; price: number; prev_close: number; volume: number; up?: number; down?: number };

/** 每个周期一次拉多少根**日** K：周/月由客户端聚合，多拉一些才够画。 */
const PERIOD_DAYS: Record<Period, number> = { day: 240, week: 480, month: 1700 };

const W = 720;
const H = 340;
const PRICE_H = 250;      // 主图（蜡烛）高度
const VOL_TOP = 268;      // 成交量副图起点
const VOL_H = 60;
const PAD = 40;

/**
 * K 线图：蜡烛（开高低收 + 影线）+ 成交量柱 + 箱体水平线。
 *
 * 几十~上千根 bar 用 SVG 画，不引图表库——体积与离线可用性都更好。
 * 颜色沿用全局红涨绿跌（§8.1），实体按 `close >= open` 上色。
 */
export function KLineChart({ bars, overlays, emptyHint }: {
  bars: KBar[];
  overlays: { value: number; label: string }[];
  /** 还在加载时显示它，而不是直接断言"没有足够的 K 线"。 */
  emptyHint?: string;
}) {
  if (bars.length < 2) return <p className="muted">{emptyHint ?? "没有足够的 K 线"}</p>;

  // **无效的 overlay 必须在算坐标轴之前就滤掉**：
  // `Math.max(..., undefined)` 是 NaN，top/bottom 一起变 NaN，
  // 于是每根蜡烛的 y 都是 NaN —— 图不会崩，但**整张图是空的**，
  // 比崩还难查（没有任何报错）。
  const lines = overlays.filter((o) => Number.isFinite(o.value));
  const top = Math.max(...bars.map((b) => b.high), ...lines.map((o) => o.value));
  const bottom = Math.min(...bars.map((b) => b.low), ...lines.map((o) => o.value));
  const span = top - bottom || 1;
  const step = (W - PAD) / bars.length;
  const bodyW = Math.max(1.5, step * 0.6);
  const x = (i: number) => PAD + step * (i + 0.5);
  const y = (v: number) => ((top - v) / span) * (PRICE_H - 20) + 10;

  const maxVol = Math.max(...bars.map((b) => b.volume || 0), 1);
  const volY = (v: number) => VOL_TOP + VOL_H - ((v || 0) / maxVol) * VOL_H;

  return (
    <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label="K 线">
      {/* 第二道防护：`overlays` 是调用方传进来的，取不到有限数值就整条跳过。
          以前这里直接 `o.value.toFixed(2)`，一个 undefined 就把整页画崩了。 */}
      {lines.map((o) => (
        <g key={o.label}>
          <line x1={PAD} x2={W} y1={y(o.value)} y2={y(o.value)} stroke="var(--line-strong)" strokeDasharray="4 4" />
          <text x={W - 60} y={y(o.value) - 4} fontSize="11" fill="var(--ink-2)">{o.label} {o.value.toFixed(2)}</text>
        </g>
      ))}

      {bars.map((b, i) => {
        const color = `var(${changeColor(b.close >= b.open ? 1 : -1)})`;
        const bodyTop = Math.min(y(b.open), y(b.close));
        return (
          <g key={b.date} data-candle={b.date}>
            {/* 影线：最高 → 最低 */}
            <line x1={x(i)} x2={x(i)} y1={y(b.high)} y2={y(b.low)} stroke={color} strokeWidth="1" />
            {/* 实体：开 → 收 */}
            <rect x={x(i) - bodyW / 2} y={bodyTop} width={bodyW}
                  height={Math.max(1, Math.abs(y(b.open) - y(b.close)))} fill={color} />
          </g>
        );
      })}

      {/* 成交量副图：柱高按全区间最大量归一 */}
      {bars.map((b, i) => (
        <rect key={`v${b.date}`} data-volume={b.date} x={x(i) - bodyW / 2}
              y={volY(b.volume)} width={bodyW} height={VOL_TOP + VOL_H - volY(b.volume)}
              fill={`var(${changeColor(b.close >= b.open ? 1 : -1)})`} opacity="0.6" />
      ))}
      <line x1={PAD} x2={W} y1={VOL_TOP + VOL_H} y2={VOL_TOP + VOL_H} stroke="var(--line)" />
    </svg>
  );
}

export function Stock({ code, market }: { code: string; market: string }) {
  const { data: quote } = usePoll<Quote>(`/api/quote/${code}`, 3_000);
  const [period, setPeriod] = useState<Period>("day");
  const [adjust, setAdjust] = useState<"raw" | "adj">("raw");
  const [daily, setDaily] = useState<KBar[]>([]);
  const [pool, setPool] = useState<PoolRow | null>(null);
  // 「取数失败」与「本来就没有」必须分开（2026-11-28 修）。
  //
  // 原先两条 `.catch(() => setDaily([]))` 把失败**无条件吞成空数组**，
  // 于是 K 线接口挂了，页面显示的是「没有足够的 K 线」——读者会以为
  // 这只票上市时间短、或者数据源本来就没有，而事实是请求失败了。
  // 与主系统那批缺陷同因：**「没取到」被呈现成「没有」**。
  // 空态可以让读者得出「这票没数据」的结论，失败态不会。
  const [klineErr, setKlineErr] = useState<string | null>(null);
  const [poolErr, setPoolErr] = useState<string | null>(null);
  // 重试计数：作为 effect 依赖，点一次就重新取一次。
  // 不能用「切周期」来触发——那是靠副作用重取，读者看到周期变了会困惑。
  const [reload, setReload] = useState(0);
  // 请求**还在路上**时既不是"成功但没数据"、也不是"失败"（2026-11-28 修）。
  // 原先只有一个 error 状态：点「重试」会先清掉 error，而 `daily` 还是失败时
  // 留下的空数组 —— 于是**请求还没回来**，页面就先显示「没有足够的 K 线」。
  const [klinePhase, setKlinePhase] = useState<"loading" | "ok" | "error">("loading");

  // **请求要能被取消**：切周期（日→周）时旧的慢响应晚回来，会把周线覆盖成日线，
  // 而图表按 `period=week` 聚合日线 → 蜡烛数量、箱体位置全错，且没有任何报错。
  // 同时失败必须留痕：`setDaily([])` 会让页面显示"没有足够的 K 线"（像是没数据）。
  useEffect(() => {
    let gone = false;   // 切票/切周期时丢掉上一只票的迟到响应
    setKlineErr(null);
    setKlinePhase("loading");
    getJson<{ bars: KBar[] }>(`/api/kline/${code}?days=${PERIOD_DAYS[period]}&adjust=${adjust}`)
      .then((r) => {
        if (gone) return;
        setDaily(r.bars ?? []);
        setKlinePhase("ok");
      })
      .catch((e) => {
        if (gone) return;
        setDaily([]);
        setKlineErr(e instanceof Error ? e.message : String(e));
        setKlinePhase("error");
      });
    setPoolErr(null);
    getJson<{ rows: PoolRow[] }>("/api/pool").then((r) => {
      if (!gone) setPool(r.rows.find((x) => x.code === code) ?? null);
    }).catch((e) => {
      if (gone) return;
      setPool(null);
      setPoolErr(e instanceof Error ? e.message : String(e));
    });
    return () => { gone = true; };
  }, [code, period, adjust, reload]);

  // 周/月是真聚合（ISO 周、自然月），不是「把天数改小」——同一份日线派生三个周期
  const bars = useMemo(() => aggregate(daily, period), [daily, period]);

  // ⚠️ 报价取不到时**不能**让 chg 落到 0（2026-11-28）：
  // 原先 `: 0` 会导致标题显示「sh600519  (0.00%)」—— 一个**具体的错数字**。
  // 「没有数据」和「今天没涨没跌」是完全不同的两件事，而 0.00% 比空白更糟：
  // 读者会据此认为这票平盘。用 null 表示"没有"，由渲染层画「—」。
  // `price !== 0` 也要判（2026-11-29）：price=0 时 (0/prev-1)*100 = -100%，
  // 标题会印成「0.00 (-100.00%)」—— 一个具体的错数字，还按"跌"上色。
  // 而完全相同的那条 /api/quote 行在 Quotes 页显示「—」，两页给出互斥结论。
  const priceOk = Number.isFinite(quote?.price) && quote!.price !== 0;
  // 涨跌停价：`> 0` 才是真价格。`-1` 是上游的"不知道"，0 是缺失。
  const priceOf = (v: number | null | undefined) =>
    typeof v === "number" && Number.isFinite(v) && v > 0 ? v : null;
  const chg = priceOk && Number.isFinite(quote?.prev_close) && quote!.prev_close !== 0
    ? ((quote!.price / quote!.prev_close) - 1) * 100
    : null;
  const isCn = market.startsWith("cn_");

  return (
    <section>
      <h2>
        {code}{" "}
        <span style={chg === null ? { color: "var(--flat)" } : { color: `var(${changeColor(chg)})` }}>
          {!priceOk ? "—"
            : `${quote!.price.toFixed(2)} (${chg === null ? "—" : `${chg.toFixed(2)}%`})`}
        </span>
      </h2>

      <div className="statusbar">
        {(["day", "week", "month"] as Period[]).map((p) => (
          <button key={p} onClick={() => setPeriod(p)} className={period === p ? "active" : ""}>
            {p === "day" ? "日" : p === "week" ? "周" : "月"}
          </button>
        ))}
        <button onClick={() => setAdjust(adjust === "raw" ? "adj" : "raw")}>
          {adjust === "raw" ? "不复权" : "前复权"}
        </button>
      </div>

      {/* 失败态优先于空态：接口挂了却说「没有足够的 K 线」是误导 */}
      {klinePhase === "error" ? (
        <p className="bad" role="alert">
          K 线加载失败（{klineErr}）—— 这不代表这只票没有数据。
          <button onClick={() => setReload((n) => n + 1)}>重试</button>
        </p>
      ) : klinePhase === "loading" ? (
        <Loading label="正在拉 K 线…" />
      ) : (
        <KLineChart bars={bars} overlays={pool ? boxOverlay(pool, bars, adjust) : []} />
      )}

      {poolErr && (
        <p className="muted">箱体信息读取失败（{poolErr}）—— 不代表这只票不在池子里。</p>
      )}

      {pool && (
        <p className="muted">
          箱体 {pool.box_days} 日 ｜ 位置{" "}
          {/* 箱体位置用 `?? 0` 兜底是**危险**的：0% 表示"正处在箱体最低点"，
              是一个完全合法的结论。取不到时必须显示「—」，
              否则读者会以为这票已经跌到箱体下沿。 */}
          {(() => {
            const pos = posInBox(pool, quote?.price ?? pool.close_raw);
            return pos === null || !Number.isFinite(pos) ? "—" : `${(pos * 100).toFixed(0)}%`;
          })()}
          {/* 折半标记在 pool.factors 里，不是顶层字段——读顶层永远是 undefined，
              角标永远不显示（API 返回 factors 已是对象，见 /api/pool） */}
          　{(pool.factors?.a_group_discounted ?? false) ? "A 组已折半" : ""}
        </p>
      )}

      {/* 港美股不显示涨跌停价：那边没有这个概念，显示出来只是错误信息。

          **`-1` 是腾讯的"不知道"哨兵，不是价格**（2026-11-30）。
          判据原先只有 `up != null`，于是北交所/退市整理股（后端自己的
          `limit_unknown` 判据就是 `limit_up <= 0`）会在标题下印出
          「涨停 -1.00 ｜ 跌停 -1.00」—— 一个具体到分的价格，而且是负的。
          两个都要判：只判 up 时，down 缺失会渲染出「跌停 」这种半截句子。 */}
      {isCn && priceOf(quote?.up) != null && priceOf(quote?.down) != null && (
        <p>涨停 {priceOf(quote?.up)!.toFixed(2)} ｜ 跌停 {priceOf(quote?.down)!.toFixed(2)}</p>
      )}
    </section>
  );
}
