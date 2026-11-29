import { useEffect, useRef, useState } from "react";
import { deleteJson, getJson, postJson, usePoll } from "../lib/api";
import { colorVar } from "../lib/colors";
import { Link } from "../components/Link";
import { ErrorNote, Loading, StaleNote } from "../components/Status";

type Watch = { code: string; added_at: string; note: string | null; pct_threshold: number | null };
type Quote = { code: string; price: number; prev_close: number };

export function Watch() {
  const [bump, setBump] = useState(0);
  const { data, error, state, okSeq } = usePoll<{ rows: Watch[] }>("/api/watch", 3_000, bump);
  const { data: quotes, error: quotesError, stale: quotesStale } =
    usePoll<{ rows: Quote[] }>("/api/quotes", 30_000);
  const [code, setCode] = useState("");
  const [note, setNote] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  // 成功提示几秒后自动消失；**失败提示保留**（2026-11-28）。
  //
  // 原先两种提示都不清：删完一只，那行「已删除 sh600519」会一直挂在那里，
  // 直到下一次操作 —— 读者切回来看不出它是刚才那次的结果还是本次的。
  // 失败则必须留着：它是"刚才那件事没成"的唯一线索，自动消失等于让读者错过。
  useEffect(() => {
    if (!msg || !msg.startsWith("已")) return;
    const t = setTimeout(() => setMsg(null), 5_000);
    return () => clearTimeout(t);
  }, [msg]);

  // 删除成功但服务端重取还没回来/失败时，本地先隐藏该条 ——
  // 否则页面同时显示「已删除」和那一行的删除按钮，自相矛盾。
  //
  // 设计要点（Codex 2026-11-28 连提两轮，前两版都被挑出漏洞）：
  //   1. **只记 code，不缓存行**。缓存 `data` 的行会因为闭包拿到点击时的
  //      旧快照，把等待期间轮询读到的新备注/新条目一起丢掉。
  //   2. **重取成功才清**。`data` 引用变化不足以判断"这是删除后的结果" ——
  //      删除前可能还有一个在途的轮询，它成功也会改 `data`，那时清掉
  //      待确认标记，删除触发的重取又失败，就又回到自相矛盾。
  //      所以把待确认标记绑定到 `bump`：只有 `bump` 变化之后的成功结果才清。
  //   3. 重新加入同一只票时把它移出待确认集合（否则本地永远看不到它）。
  const [pendingDel, setPendingDel] = useState<string[]>([]);
  // 「加入」也要本地合并：写成功但重取失败时，新加入的那条必须能看到
  // （Codex 2026-11-28 P2）。
  const [pendingAdd, setPendingAdd] = useState<Watch[]>([]);
  // 期望的"写操作之后的成功序号"：`okSeq` 达到它才清本地标记。
  //
  // ⚠️ 不能用 `data` 引用变化来判断（这是第二版被挑出的漏洞）：
  // 删除前发出的那个 GET 能在 effect 清理前通过序号检查，它的更新会和
  // 删除操作的更新**在同一批次**被 React 提交 —— data 变了，但它不是
  // 删除后的结果，清掉标记就会把已删除的行重新显示出来。
  //
  // ---- 如实记录一处我没能证明的地方（2026-11-29）----
  // Codex 提过一个更极端的时序："写入前发出的 GET 与 POST 的成功结果在
  // 同一批 React 更新中提交，旧 GET 就能让 okSeq 达到点击时捕获的 +1"。
  // 我尝试把它做成测试，**做不出来**：把判据改回宽松形式（任何成功都清）
  // 之后，测试文件依然全绿 —— 因为 `usePoll` 里的 `my > lastApplied`
  // 会先把这个过期响应丢掉，`okSeq` 根本不变。
  //
  // 也就是说：这里其实是**两层保护**，`usePoll` 的序号判据已经覆盖了
  // 我能构造出的所有场景，`wantOk` 是第二层。它保留的理由不是"证明了必要"，
  // 而是：(a) 语义上明确 —— 清除必须发生在写操作**之后**；
  // (b) 对未来改 `usePoll` 的人是防御，万一哪天有人把序号判据放宽。
  //
  // 不写成"已验证"：没有证据的事不该记成有证据。
  const wantOk = useRef<number | null>(null);
  useEffect(() => {
    if (wantOk.current === null || okSeq < wantOk.current) return;
    wantOk.current = null;
    setPendingDel([]);
    setPendingAdd([]);
  }, [okSeq]);

  const priceOf = (c: string) => (quotes?.rows ?? []).find((q) => q.code === c);

  const add = async () => {
    try {
      // 空备注**不提交**（2026-11-29，P2）：后端 upsert 用
      // `COALESCE(excluded.note, watch_stock.note)` 只能"保留 NULL"，
      // 空字符串会照原样写进去。而输入框初始值是 `""`，于是
      // 「重复加入一只已有备注的票」会把备注清空 —— 用户什么也没输，
      // 却改了一条数据。注意这里不能改成"删掉备注"，那是另一个动作，
      // 需要显式的入口（现在还没有）。
      const trimmed = note.trim();
      await postJson("/api/watch", trimmed ? { code, note: trimmed } : { code });
      // 本地先合并这一行：万一紧接着的重取失败，新加入的也必须看得见
      setPendingDel((xs) => xs.filter((x) => x !== code));
      setPendingAdd((xs) => [...xs.filter((w) => w.code !== code),
        { code, added_at: "", note, pct_threshold: null }]);
      wantOk.current = okSeq + 1;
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
      // 走 `deleteJson` 而不是手写 fetch（2026-11-29）：手写的那份不读后端
      // `detail`，页面上只剩「HTTP 400」，读者看不出是同源校验被拒、
      // 还是这只票有问题。写操作与读操作要用同一套错误处理。
      await deleteJson(`/api/watch/${encodeURIComponent(c)}`);
      setMsg(`已删除 ${c}`);
      setPendingDel((xs) => (xs.includes(c) ? xs : [...xs, c]));
      // 同时从「本地已加入」里移除（Codex 2026-11-28 P2）：
      // 若加入后的重取失败，新股只由 `pendingAdd` 渲染 —— 此时删掉它，
      // `pendingDel` 只过滤服务端快照，那一行和删除按钮会一直留到下次成功刷新，
      // 而界面已经说过「已删除」。
      setPendingAdd((xs) => xs.filter((w) => w.code !== c));
      wantOk.current = okSeq + 1;      // 等删除之后的那次成功
      setBump((n) => n + 1);
    } catch (err) {
      const status = (err as Error & { status?: number }).status;
      if (status === 404) {
        // 目标本来就不在 —— 不是"失败"，也不是"已删除"。
        // 三种结论必须分开说，否则读者不知道要不要再操作一次。
        setMsg(`${c} 不在自选里（可能已被删除）`);
        setPendingDel((xs) => (xs.includes(c) ? xs : [...xs, c]));
        // **也要等这一次成功刷新把标记清掉**（2026-11-29，P2）：
        // 原先只设置 pendingDel 不设 wantOk，于是下一次成功刷新
        // 走到 `useEffect` 时 `wantOk.current` 仍是 null，标记永远留着。
        // 后果：这只票若原本是列表最后一项，`rows` 会一直为空，
        // 「自选列表是空的」那句提示被永久压住 —— 一个已经不存在的
        // 条目在界面上留下一个永久的空洞。
        wantOk.current = okSeq + 1;
        setBump((n) => n + 1);
        return;
      }
      setMsg(`删除 ${c} 失败：${String(err)} —— 它可能还在列表里`);
    }
  };

  const rows = [
    ...(data?.rows ?? []).filter((w) => !pendingDel.includes(w.code)),
    // 本地已确认加入、但服务端还没回显的行（按 code 去重，避免重复 key）
    ...pendingAdd.filter((w) => !(data?.rows ?? []).some((x) => x.code === w.code)),
  ];

  return (
    <section>
      <h2>自选股</h2>
      <div className="statusbar">
        <input placeholder="sh600519" value={code} onChange={(e) => setCode(e.target.value)}
               aria-label="代码" />
        <input placeholder="备注" value={note} onChange={(e) => setNote(e.target.value)}
               aria-label="备注" />
        <button onClick={add} disabled={code.length < 6}>加入</button>
        {/* role=status 让屏幕阅读器播报操作结果，而不是只靠视觉 */}
        {msg && (
          <span className="muted" role="status" aria-live="polite">{msg}</span>
        )}
      </div>

      {state === "loading" && <Loading label="正在拉取自选…" />}
      {state === "error" && error && <ErrorNote error={error} what="自选股" />}
      {/* 行情接口失败原先**完全丢弃**（2026-11-29）：每条自选只显示「—」，
          读者分不清"这只票没有报价"和"行情接口挂了"。
          同页对 /api/watch 的失败是显式提示的，只有这一路静默。 */}
      {!quotes && quotesError && <ErrorNote error={quotesError} what="行情" />}
      {quotesStale && quotesError && <StaleNote error={quotesError} what="行情" />}
      {error && state === "ok" && (
        <p className="muted" role="status">
          列表刷新失败（{error}）—— 上面可能还留着刚删除的条目。
        </p>
      )}
      {/* 空态只能在**成功刷新**、且没有"已删除但尚未被服务端确认"的条目时
          说出口（Codex 2026-11-28 P2）。否则读者会同时看到
          「列表刷新失败」和「还没有自选股」——后者是错的结论。 */}
      {state === "ok" && rows.length === 0 && pendingDel.length === 0 && (
        <p className="muted empty">还没有自选股（上面输入代码加入）</p>
      )}

      <ul className="list">
        {rows.map((w) => {
          const q = priceOf(w.code);
          // 同上：price 缺失/为 0 时不能算 -100%，那是"没有报价"不是"跌停"。
          const chg = q && Number.isFinite(q.price) && q.price !== 0
            && Number.isFinite(q.prev_close) && q.prev_close !== 0
            ? (q.price / q.prev_close - 1) * 100
            : null;
          return (
            <li key={w.code}>
              <Link to={`/stock/${w.code}`}>{w.code}</Link>
              {/* 没有行情时用弱化色：原先 `style={undefined}` 会继承正文的
                  深色，读者分不清"这行是 0%"还是"这行没数据"。 */}
              <span style={chg === null ? { color: "var(--flat)" } : { color: colorVar(chg) }}>
                {chg === null ? "—" : `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`}
              </span>
              <span className="muted">
                {w.note ?? ""} {/* 阈值存的是**比例**（0.10 = 10%），直接印出来会变成「阈值 0.1%」——
    用户以为自己设了 0.1%，实际设的是 10%。 */}
              {w.pct_threshold ? `阈值 ${(w.pct_threshold * 100).toFixed(1)}%` : ""}
              </span>
              <button onClick={() => remove(w.code)} aria-label={`删除 ${w.code}`}>删</button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
