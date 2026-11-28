import { useEffect, useRef, useState } from "react";
import { getJson, postJson, usePoll } from "../lib/api";
import { colorVar } from "../lib/colors";
import { Link } from "../components/Link";
import { ErrorNote, Loading } from "../components/Status";

type Watch = { code: string; added_at: string; note: string | null; pct_threshold: number | null };
type Quote = { code: string; price: number; prev_close: number };

export function Watch() {
  const [bump, setBump] = useState(0);
  const { data, error, state } = usePoll<{ rows: Watch[] }>("/api/watch", 3_000, bump);
  // 删除成功后先用**本地覆盖层**隐藏该条，不等服务端重取。
  //
  // 为什么需要它：「删除已成功、但紧接着的重取失败」时，usePoll 会保留
  // 旧列表，页面同时显示「已删除」和那一行的删除按钮 —— 自相矛盾。
  //
  // 为什么是"覆盖层"而不是"永久过滤"（Codex 2026-11-28 P2）：
  // 一个永不过期的本地删除标记会变成谎 —— 别的标签页把同一只票加回来，
  // 本页永远看不到它。所以只要**服务端给了新结果**（`data` 引用变化），
  // 就丢弃覆盖层、以服务端为准。
  // 也不能用"state === ok 就清"：删除刚发生、重取还没回来时 state 仍是
  // 旧的 ok，会在新结果到达前就把标记清掉（实测过，等于没修）。
  const [localRows, setLocalRows] = useState<Watch[] | null>(null);
  const prevData = useRef<unknown>(data);
  useEffect(() => {
    if (data !== prevData.current) {
      prevData.current = data;
      setLocalRows(null);      // 服务端有新结果了，覆盖层退场
    }
  }, [data]);
  const { data: quotes } = usePoll<{ rows: Quote[] }>("/api/quotes", 30_000);
  const [code, setCode] = useState("");
  const [note, setNote] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  const priceOf = (c: string) => (quotes?.rows ?? []).find((q) => q.code === c);

  const add = async () => {
    try {
      await postJson("/api/watch", { code, note });
      setLocalRows((cur) => (cur ? [...cur, { code, added_at: "", note, pct_threshold: null }] : cur));
      setCode(""); setNote(""); setMsg("已加入");
      setBump((n) => n + 1);
    } catch (err) {
      setMsg(`失败：${String(err)}`);          // 同源校验失败会走到这里（400）
    }
  };

  // 删除必须**先确认成功再报成功**（2026-11-28 修）。
  //
  // 原先三行做错了三件事：
  //   ① `await fetch(...)` 不查 `r.ok` —— 服务端 500 也照报「已删除」；
  //   ② 没有 catch —— 网络断开直接抛未处理异常，按钮像点了没反应；
  //   ③ 不刷新列表 —— 删除成功但界面上那一条还在，直到 3 秒后轮询。
  // ①②合起来就是「失败呈现成成功」，是本轮修复的主线里最危险的一种：
  // 读者以为自选股删掉了，下次打开还在，而当时界面明确说过"已删除"。
  //
  // 列表靠 `usePoll` 每 3s 轮询刷新，所以③靠 `bump` 立刻重取一次，
  // 不必等下一个周期（否则「已删除」和列表不一致会持续 3 秒）。
  const remove = async (c: string) => {
    try {
      const r = await fetch(`/api/watch/${encodeURIComponent(c)}`, { method: "DELETE" });
      if (!r.ok) {
        setMsg(`删除 ${c} 失败（HTTP ${r.status}）—— 它可能还在列表里`);
        return;
      }
      setMsg(`已删除 ${c}`);
      setLocalRows((cur) => (cur ?? data?.rows ?? []).filter((w) => w.code !== c));
      setBump((n) => n + 1);
    } catch (err) {
      setMsg(`删除 ${c} 失败：${String(err)} —— 它可能还在列表里`);
    }
  };

  const rows = localRows ?? (data?.rows ?? []);

  return (
    <section>
      <h2>自选股</h2>
      <div className="statusbar">
        <input placeholder="sh600519" value={code} onChange={(e) => setCode(e.target.value)}
               aria-label="代码" />
        <input placeholder="备注" value={note} onChange={(e) => setNote(e.target.value)}
               aria-label="备注" />
        <button onClick={add} disabled={code.length < 6}>加入</button>
        {msg && <span className="muted">{msg}</span>}
      </div>

      {state === "loading" && <Loading label="正在拉取自选…" />}
      {state === "error" && error && <ErrorNote error={error} what="自选股" />}
      {error && state === "ok" && (
        <p className="muted" role="status">
          列表刷新失败（{error}）—— 上面可能还留着刚删除的条目。
        </p>
      )}
      {/* 空态只能在**成功刷新**、且没有"已删除但尚未被服务端确认"的条目时
          说出口（Codex 2026-11-28 P2）。否则读者会同时看到
          「列表刷新失败」和「还没有自选股」——后者是错的结论。 */}
      {state === "ok" && rows.length === 0 && localRows === null && (
        <p className="muted empty">还没有自选股（上面输入代码加入）</p>
      )}

      <ul className="list">
        {rows.map((w) => {
          const q = priceOf(w.code);
          const chg = q && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null;
          return (
            <li key={w.code}>
              <Link to={`/stock/${w.code}`}>{w.code}</Link>
              <span style={chg === null ? undefined : { color: colorVar(chg) }}>
                {chg === null ? "—" : `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`}
              </span>
              <span className="muted">
                {w.note ?? ""} {w.pct_threshold ? `阈值 ${w.pct_threshold}%` : ""}
              </span>
              <button onClick={() => remove(w.code)} aria-label={`删除 ${w.code}`}>删</button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
