import { useRef, useState } from "react";
import { colorVar } from "../lib/colors";
import { usePoll, getJson } from "../lib/api";
import { Link } from "../components/Link";
import { ErrorNote, Loading, StaleNote } from "../components/Status";

type SectorRow = {
  code: string;
  name: string;
  chg: number | null;
  members: number | null;
  /** 有没有成分股**名单**（`members` 只是数量）。false 时不该让用户点进去看空白。 */
  has_members?: boolean;
};
type Member = { code: string; name: string | null };

export function Sector() {
  const { data, error, state, stale } = usePoll<{ rows: SectorRow[] }>("/api/sector", 15_000);   // D23
  const [picked, setPicked] = useState<string | null>(null);
  const [members, setMembers] = useState<Member[]>([]);
  const [memberLoading, setMemberLoading] = useState(false);
  // 成分股拉取失败必须与"这个板块本来就没有成分股"分开（2026-11-28 修）。
  // 原先是 try/finally —— 只有 finally 没有 catch，异常向上抛成未处理的
  // Promise rejection，而 `members` 仍是空数组，界面于是显示
  // 「这个板块没有成分股数据」。**请求失败了，页面却告诉读者"本来就没有"**。
  const [memberErr, setMemberErr] = useState<string | null>(null);
  // 请求序号：只让**最后一次**点击的结果落地（2026-11-28 修）。
  // 否则点开板块 A 后立刻切到 B，A 的慢响应回来会把 B 的成员列表/错误
  // 覆盖掉 —— 读者看到的是"B 读失败了"，而 B 其实早就成功。
  const reqId = useRef(0);

  const open = async (code: string) => {
    // 再点一次收起：展开后没法关掉是很烦的一件事
    if (picked === code) {
      setPicked(null);
      return;
    }
    setPicked(code);
    setMembers([]);
    setMemberErr(null);
    setMemberLoading(true);
    const my = ++reqId.current;
    try {
      const body = await getJson<{ rows: Member[] }>(`/api/sector/${code}/members`);
      if (my !== reqId.current) return;      // 已经切到别的板块了
      // HTTP 200 但 `rows` 缺失/为 null 时，**不许**当成"这个板块没有成分股"
      // （Codex 2026-11-28 P3）：后端在"查询成功但确实为空"时明确返回
      // `rows: []`。形状不对属于格式异常，要走读取失败分支。
      if (!Array.isArray(body?.rows)) {
        throw new Error("成分股响应格式异常（rows 不是数组）");
      }
      setMembers(body.rows);
    } catch (e) {
      if (my !== reqId.current) return;
      setMemberErr(e instanceof Error ? e.message : String(e));
    } finally {
      if (my === reqId.current) setMemberLoading(false);
    }
  };

  const rows = data?.rows ?? [];

  return (
    <section>
      <h2>板块</h2>

      {state === "loading" && <Loading label="正在拉取板块…" />}
      {state === "error" && error && <ErrorNote error={error} what="板块" />}
      {stale && error && <StaleNote error={error} what="板块" />}
      {state === "ok" && rows.length === 0 && <p className="muted empty">今天还没有板块数据</p>}

      <ul className="list">
        {rows.map((s) => {
          // **只能用 `Number.isFinite` 判"有没有数值"**。
          // 接口里的字段可能是 `null`、可能整个键都不存在（`undefined`）、
          // 也可能是 NaN——`x === null` 挡不住后两种，`x.toFixed()` 照样抛。
          // 2026-11-27 实测：`/api/sector` 返回的是 `pct` 而不是 `chg`，
          // 于是这里 `undefined.toFixed(2)` 抛错 → React 卸载整棵树 →
          // **点"板块"整个应用白屏**（不是这一页空，是整站没了）。
          const chg = Number.isFinite(s.chg) ? (s.chg as number) : null;
          return (
            <li key={s.code}
                // **没有名单的板块不可点**（v0.2.194）：172 个概念板块有成员**数**
                // 但没有名单，点开是一个永远空白的面板——用户会以为"数据丢了"。
                onClick={s.has_members === false ? undefined : () => open(s.code)}
                // 键盘可达（2026-11-29）：原先只有 onClick，不用鼠标的人
                // 打不开成分股 —— 而那是这个页面唯一的内容。
                onKeyDown={(e) => {
                  if (s.has_members === false) return;
                  if (e.key !== "Enter" && e.key !== " ") return;
                  e.preventDefault();            // 空格否则会滚页
                  open(s.code);
                }}
                tabIndex={s.has_members === false ? undefined : 0}
                role="button"
                aria-pressed={picked === s.code}
                className={s.has_members === false
                  ? (picked === s.code ? "selected" : "")
                  : `clickable${picked === s.code ? " selected" : ""}`}
                title={s.has_members === false ? "这个板块暂无成分股名单" : "点击查看成分股"}>
              <span>{s.name}</span>
              <span style={chg === null ? undefined : { color: colorVar(chg) }}>
                {chg === null ? "—" : `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`}
              </span>
              {/* 成员数取不到时显示「—」，不显示「0 只」：
                  「0 只」是一个具体结论（这个板块没有成分股），而缺字段
                  只说明接口没给。与同文件里 chg 用 Number.isFinite 同一条判据。 */}
              <span className="muted">
                {Number.isFinite(s.members) ? `${s.members} 只` : "—"}
              </span>
            </li>
          );
        })}
      </ul>

      {picked && (
        <>
          <h3>成分股</h3>
          {memberLoading && <Loading label="正在拉成分股…" />}
          {!memberLoading && memberErr && (
            <p className="bad" role="alert">
              成分股读取失败（{memberErr}）—— 这不代表这个板块没有成分股。
            </p>
          )}
          {!memberLoading && !memberErr && members.length === 0 && (
            <p className="muted empty">这个板块没有成分股数据</p>
          )}
          <ul className="list">
            {members.map((m) => (
              <li key={m.code}>
                <Link to={`/stock/${m.code}`}>{m.code} {m.name}</Link>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
