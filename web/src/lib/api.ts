/** 只读 API 的极小封装 + 轮询 hook（行情 30s、池子/自选 3s、状态 10s）。 */
import { useEffect, useRef, useState } from "react";

/**
 * 非 2xx 时把**后端给的 `detail` 带上**（2026-11-29）。
 *
 * 原先只抛 `"${path} → ${status}"`，于是同源校验失败时页面显示
 * `失败：Error: /api/watch → 400` —— 用户看不出是自己配的域名不对，
 * 还是代码坏了，还是网络问题。后端明明写了 `detail: "同源校验失败"`，
 * 却在最后一跳被丢掉。
 *
 * `detail` 可能不是字符串（FastAPI 校验错误是数组），解析失败就退回状态码。
 * 不把整个 body 塞进去：错误提示要一眼能读，不是日志。
 */
async function httpError(path: string, resp: Response): Promise<Error> {
  let detail = "";
  try {
    const body = (await resp.clone().json()) as { detail?: unknown };
    if (typeof body?.detail === "string") detail = body.detail;
  } catch {
    // 不是 JSON（网关错误页、空 body）：保持 detail 为空
  }
  const err = new Error(
    detail ? `${path} → ${resp.status}：${detail}` : `${path} → ${resp.status}`,
  ) as Error & { status?: number };
  // 挂上状态码：调用方需要区分"目标不存在"(404) 与"真的失败"(5xx)，
  // 靠解析消息字符串太脆。
  err.status = resp.status;
  return err;
}

export async function getJson<T>(path: string): Promise<T> {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  if (!resp.ok) throw await httpError(path, resp);
  return (await resp.json()) as T;
}

export async function postJson<T>(path: string, body: unknown): Promise<T> {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw await httpError(path, resp);
  return (await resp.json()) as T;
}

/**
 * DELETE 的封装。写操作与读操作走同一套错误处理 ——
 * 否则手写的 `fetch` 会把后端 `detail` 丢掉，页面只剩一个 400。
 */
export async function deleteJson<T>(path: string): Promise<T> {
  const resp = await fetch(path, { method: "DELETE", headers: { Accept: "application/json" } });
  if (!resp.ok) throw await httpError(path, resp);
  return (await resp.json()) as T;
}

/**
 * 取数处于哪一步。
 *
 * **`loading` 和「确实没有数据」必须分开**：以前两者都表现为 `data === null`
 * + 空数组，于是首屏还没拉到东西时，页面照常渲染空态，写出「今天还没有池子」
 * ——用户看到的就是「系统说今天没选股」，而真相只是请求还在路上。
 * 这类「没取到 ≠ 没有」的错报比报错更糟：它不响，也没人去查。
 */
export type PollState = "loading" | "ok" | "error";

export function usePoll<T>(
  path: string,
  intervalMs: number,
  // 可选「立刻重取」信号：调用方写操作成功后 +1，就能马上拿到新数据，
  // 不必等下一次轮询（否则「已删除」与列表要错开一整个轮询周期）。
  // 用可选参数而非新 hook，现有调用点一字不改。
  reloadKey?: number,
): {
  data: T | null;
  error: string | null;
  state: PollState;
  /** 有数据、但最近一次刷新失败 —— 页面该提示"显示的是旧数据"。 */
  stale: boolean;
  okSeq: number;
} {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const prevPath = useRef(path);
  const firstRun = useRef(true);
  // 成功次数。调用方靠它判断"某次成功是不是**我这次写操作之后**才发生的"。
  //
  // 为什么不能靠 `data` 引用变化：删除前发出的那个 GET 可以在 effect 清理前
  // 通过序号检查，它的状态更新会**和删除操作的更新在同一批次**里被 React
  // 提交 —— 此时 `data` 变了，但它并不是删除后的结果。
  // 实测（Codex 2026-11-28）：同一批次释放两个响应时，页面会把已删除的
  // 那一行重新显示出来。
  const [okSeq, setOkSeq] = useState(0);

  useEffect(() => {
    // 每次 effect 一份**局部**存活标记，不能用共享的 ref（2026-11-28 修）。
    //
    // 原先是一个 `useRef(true)`：cleanup 时置 false，新 effect 又置回 true。
    // 于是「旧请求还没回来、新一轮已经开始」时，旧响应看到的是 `true`，
    // **照样覆盖新数据**。实测形态：连删两只自选股，第一次刷新比第二次慢，
    // 旧列表回来把刚删掉的那只又写回去，界面明确说过「已删除」却没删掉。
    // 同一个 bug 也会让切日期的 AgentLog 显示上一天的错误。
    let alive = true;
    // **只有 path 变了才清状态** —— 那是"换了一份数据源"（切板块、切日期），
    // 不清的话新请求还没回来时，页面显示的是上一个资源的内容或错误。
    //
    // `reloadKey` 变（写操作后同源重取）**绝不清**：那会让列表在删除后
    // 闪一下空白，读者刚点完「删除」，列表整片消失再出现，比不刷新更糟。
    // 保留旧数据、由新响应覆盖，是这里的正确语义
    // （与下面 `state` 的"已有数据后又失败仍算 ok"同一考虑）。
    if (!firstRun.current && prevPath.current !== path) {
      setData(null);
      setError(null);
    }
    prevPath.current = path;
    firstRun.current = false;
    // 每次请求一个序号，**只让最新那次的结果落地**（Codex 2026-11-28 P2）。
    // `alive` 只解决"effect 已卸载"，解决不了"同一 effect 内响应乱序"：
    // 轮询每 3s 发一次，若某次特别慢，它的响应会晚于下一次到达，
    // 于是界面先显示新数据、再被旧数据盖回去 —— 看起来像"数据自己变回去了"。
    // 实测形态：删除后立即重取拿到空列表但耗时超过 3s，期间用户重新加入
    // 该股，下一轮显示出来，迟到的空列表又把它藏掉。
    // ⚠️ 判据是"**比已应用的更新**"，不是"是不是最新发出的那一次"。
    // 用后者会有一条致命路径（Codex 2026-11-28 P1，我第一版就是这么写的）：
    // 当接口耗时**长于轮询间隔**（比如 3.2s > 3s）时，每次响应到达前
    // 新一轮都已经递增了 `seq` —— 于是 `my === seq` 永远为假，
    // **成功和失败的结果全被丢弃**，页面永远停在「加载中」。
    // 这是把一个偶发问题改成了一个必然的挂死。
    let seq = 0;
    let lastApplied = 0;
    const tick = async () => {
      const my = ++seq;
      try {
        const next = await getJson<T>(path);
        if (alive && my > lastApplied) {
          lastApplied = my;
          setData(next);
          setError(null);
          setOkSeq((n) => n + 1);
        }
      } catch (err) {
        if (alive && my > lastApplied) {
          lastApplied = my;
          setError(String(err));
        }
      }
    };
    void tick();
    const timer = setInterval(tick, intervalMs);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [path, intervalMs, reloadKey]);

  // 已有一份数据后又失败：仍算 `ok`（旧数据继续显示），不让一次抖动把
  // 整页内容擦成空白。
  //
  // **但"不算错误状态"不等于"不该说"**（2026-11-29）。原先只返回
  // `state`，页面一律写 `state === "error" && <ErrorNote/>` —— 于是
  // **一旦首次成功，之后所有刷新失败都彻底静默**：表格显示着几十分钟前
  // 的行情，没有任何标记，读者以为还在更新。
  //
  // `stale` 就是这件事的专用信号：有数据、且最近一次刷新失败了。
  // 页面用它显示一条"显示的是旧数据"的提示，而不是把整页擦成错误页。
  const state: PollState = data !== null ? "ok" : error !== null ? "error" : "loading";
  const stale = data !== null && error !== null;
  return { data, error, state, stale, okSeq };
}
