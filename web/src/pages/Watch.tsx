import { useState } from "react";
import { getJson, postJson, usePoll } from "../lib/api";
import { colorVar } from "../lib/colors";
import { Link } from "../components/Link";
import { ErrorNote, Loading } from "../components/Status";

type Watch = { code: string; added_at: string; note: string | null; pct_threshold: number | null };
type Quote = { code: string; price: number; prev_close: number };

export function Watch() {
  const [bump, setBump] = useState(0);
  const { data, error, state } = usePoll<{ rows: Watch[] }>("/api/watch", 3_000, bump);
  // 已确认删除的代码：本地先隐藏，不等服务端重取（Codex 2026-11-28 P3）。
  // 否则「删除已成功、但紧接着的重取失败」时，usePoll 会保留旧列表，
  // 页面同时显示「已删除」和那一行的删除按钮 —— 自相矛盾。
  // 重新加入同一只票时从集合里移除。
  const [removed, setRemoved] = useState<string[]>([]);
  const { data: quotes } = usePoll<{ rows: Quote[] }>("/api/quotes", 30_000);
  const [code, setCode] = useState("");
  const [note, setNote] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  const priceOf = (c: string) => (quotes?.rows ?? []).find((q) => q.code === c);

  const add = async () => {
    try {
      await postJson("/api/watch", { code, note });
      setRemoved((xs) => xs.filter((x) => x !== code));   // 重新加入 -> 解除本地隐藏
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
      setRemoved((xs) => (xs.includes(c) ? xs : [...xs, c]));
      setBump((n) => n + 1);
    } catch (err) {
      setMsg(`删除 ${c} 失败：${String(err)} —— 它可能还在列表里`);
    }
  };

  const rows = (data?.rows ?? []).filter((w) => !removed.includes(w.code));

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
      {state === "ok" && rows.length === 0 && (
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
