/** 只读 API 的极小封装 + 轮询 hook（行情 30s、池子/自选 3s、状态 10s）。 */
import { useEffect, useState } from "react";

/**
 * 会话失效的全局信号。
 *
 * **原来 401 只是普通错误**：页面照常显示「行情加载失败」，用户看不出
 * 「你需要重新登录」，而每个页面都要各自处理一遍 401 等于没人处理。
 * 这里做成一件事：任何请求收到 401 就点亮一个全局标志，顶部统一提示；
 * 下一次任意请求成功即自动熄灭（会话恢复/重新登录后不用刷新页面）。
 */
type AuthListener = () => void;
let unauthorized = false;
const authListeners = new Set<AuthListener>();

export function isUnauthorized(): boolean {
  return unauthorized;
}

export function subscribeAuth(fn: AuthListener): () => void {
  authListeners.add(fn);
  return () => {
    authListeners.delete(fn);
  };
}

function setUnauthorized(next: boolean): void {
  if (unauthorized === next) return;
  unauthorized = next;
  authListeners.forEach((fn) => fn());
}

function unauthorizedError(path: string, status: number): Error {
  setUnauthorized(true);
  return new Error(`${path} → ${status}（会话已失效，请重新打开登录链接）`);
}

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
  if (resp.status === 401) throw unauthorizedError(path, resp.status);
  if (!resp.ok) throw await httpError(path, resp);
  const data = (await resp.json()) as T;
  setUnauthorized(false);
  return data;
}

export async function postJson<T>(path: string, body: unknown): Promise<T> {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (resp.status === 401) throw unauthorizedError(path, resp.status);
  if (!resp.ok) throw await httpError(path, resp);
  const data = (await resp.json()) as T;
  setUnauthorized(false);
  return data;
}

/**
 * DELETE 的封装。写操作与读操作走同一套错误处理 ——
 * 否则手写的 `fetch` 会把后端 `detail` 丢掉，页面只剩一个 400。
 */
export async function deleteJson<T>(path: string): Promise<T> {
  const resp = await fetch(path, { method: "DELETE", headers: { Accept: "application/json" } });
  if (resp.status === 401) throw unauthorizedError(path, resp.status);
  if (!resp.ok) throw await httpError(path, resp);
  const data = (await resp.json()) as T;
  setUnauthorized(false);
  return data;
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

/**
 * **同一个 path 只跑一个轮询器**（v0.2.194）。
 *
 * 实测：`main.tsx`（外壳，常驻）、`Watch.tsx`、`Quotes.tsx` 三处各自
 * `usePoll("/api/quotes", 30_000)`。走到自选页或行情页时，同一份 1.4 MB 的
 * 快照会被**同时拉两遍**——每 30 秒多 1.4 MB 流量，还要多一次服务端 JSON
 * 序列化。三个组件拿到的本来就是同一份数据，没有理由各拉各的。
 *
 * 共享后：第一个订阅者负责取数并广播，最后一个退订时停表。
 * **按 `path + intervalMs` 做键**，不同间隔的需求不会被强行统一成同一个节奏。
 */
type _Subscriber<T> = {
  setData: (v: T | null) => void;
  setError: (v: string | null) => void;
  bump: () => void;
};

type _SharedPoll<T> = {
  timer: ReturnType<typeof setInterval> | null;
  subscribers: Set<_Subscriber<T>>;
  data: T | null;
  error: string | null;
  tick: () => Promise<void>;
  lastReload: number | undefined;
  /** 已发出的第几次取数（每次 tick 先 +1）。 */
  seq: number;
  /** 已落地的最新序号；比它旧的响应一律丢弃。 */
  lastApplied: number;
};

const _sharedPolls = new Map<string, _SharedPoll<unknown>>();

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
  // 成功次数。调用方靠它判断"某次成功是不是**我这次写操作之后**才发生的"。
  //
  // 为什么不能靠 `data` 引用变化：删除前发出的那个 GET 可以在清理前通过
  // 序号检查，它的状态更新会**和删除操作的更新在同一批次**里被 React 提交
  // ——此时 `data` 变了，但它并不是删除后的结果。实测（Codex 2026-11-28）：
  // 同一批次释放两个响应时，页面会把已删除的那一行重新显示出来。
  const [okSeq, setOkSeq] = useState(0);

  useEffect(() => {
    const key = `${path}@${intervalMs}`;
    let shared = _sharedPolls.get(key) as _SharedPoll<T> | undefined;
    if (!shared) {
      shared = {
        timer: null,
        subscribers: new Set(),
        data: null,
        error: null,
        lastReload: reloadKey,
        seq: 0,
        lastApplied: 0,
        tick: async () => {},
      };
      const entry: _SharedPoll<T> = shared;
      _sharedPolls.set(key, entry as _SharedPoll<unknown>);

      const broadcast = (d: T | null, e: string | null) => {
        entry.data = d;
        entry.error = e;
        entry.subscribers.forEach((s) => {
          s.setData(d);
          s.setError(e);
          if (e === null) s.bump();
        });
      };
      entry.tick = async () => {
        const my = ++entry.seq;
        try {
          const d = await getJson<T>(path);
          // 迟到的旧响应：更新的结果已经落地，不能拿旧快照盖回去
          // （2026-11-29，PR #6 的 failure-vs-empty 用例）。
          if (my <= entry.lastApplied) return;
          entry.lastApplied = my;
          broadcast(d, null);
        } catch (err) {
          if (my <= entry.lastApplied) return;
          entry.lastApplied = my;
          // 只更新 error，**保留上次的数据**：一次抖动不该把整页擦成空白。
          entry.error = String(err);
          entry.subscribers.forEach((s) => s.setError(entry.error));
        }
      };
      void entry.tick();
      entry.timer = setInterval(() => void entry.tick(), intervalMs);
    }

    const sub: _Subscriber<T> = {
      setData,
      setError,
      bump: () => setOkSeq((n) => n + 1),
    };
    shared.subscribers.add(sub);
    // **无条件同步共享 state**（v0.2.195，codex 评审指出）：
    // · 共享里已有数据 → 立刻显示，不必等下一个 tick；
    // · 共享里还没数据（换 path 了）→ `setData(null)` 清掉上一个 path 的旧数据。
    //   不清的话，切市场/切个股时旧市场的行会被贴到新标题下。
    // · **error 也要照抄**：原来 `else` 分支把 `setError(null)` 写死，于是
    //   "共享 entry 已经失败、但还没有数据"时，新挂载的组件显示的是 `loading`
    //   而不是 `error`——用户看到"一直在转"，而真相是请求早就失败了。
    setData(shared.data);
    setError(shared.error);

    return () => {
      const entry = _sharedPolls.get(key) as _SharedPoll<T> | undefined;
      if (!entry) return;
      entry.subscribers.delete(sub);
      if (entry.subscribers.size === 0) {
        // **最后一个退订才停表**：否则切页面时会把还在用的那个组件的轮询也停掉。
        if (entry.timer !== null) clearInterval(entry.timer);
        _sharedPolls.delete(key);
      }
    };
  }, [path, intervalMs]);

  // **reloadKey 变了立刻重取**（2026-11-28）：写操作成功后不必等下一轮。
  //
  // 必须是**单独的 effect**：放进上面那个会让它在 reloadKey 变化时重跑，
  // 最后一个订阅者退订 → 共享 entry 被删、`data` 清空 → 列表闪一下空白
  // （api.test「reloadKey 变化不清已有数据」；生产表现是删除后整页变
  // 「取数失败」，因为新 entry 的首次请求失败时没有旧数据兜底）。
  useEffect(() => {
    if (reloadKey === undefined) return;
    const shared = _sharedPolls.get(`${path}@${intervalMs}`) as _SharedPoll<T> | undefined;
    if (!shared || shared.lastReload === reloadKey) return;
    shared.lastReload = reloadKey;
    void shared.tick();
  }, [path, intervalMs, reloadKey]);

  // 已有一份数据后又失败：仍算 `ok`（旧数据继续显示），不让一次抖动把
  // 整页内容擦成空白。
  //
  // **但"不算错误状态"不等于"不该说"**（2026-11-29）。`stale` 就是这件事的
  // 专用信号：有数据、且最近一次刷新失败了。页面用它显示一条"显示的是旧数据"
  // 的提示，而不是把整页擦成错误页。
  const state: PollState = data !== null ? "ok" : error !== null ? "error" : "loading";
  const stale = data !== null && error !== null;
  return { data, error, state, stale, okSeq };
}
