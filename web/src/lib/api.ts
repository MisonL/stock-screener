/** 只读 API 的极小封装 + 轮询 hook（行情 30s、池子/自选 3s、状态 10s）。 */
import { useEffect, useRef, useState } from "react";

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

export async function getJson<T>(path: string): Promise<T> {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  if (resp.status === 401) {
    setUnauthorized(true);
    throw new Error(`${path} → 401（会话已失效，请重新打开登录链接）`);
  }
  if (!resp.ok) throw new Error(`${path} → ${resp.status}`);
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
  if (resp.status === 401) {
    setUnauthorized(true);
    throw new Error(`${path} → 401（会话已失效，请重新打开登录链接）`);
  }
  if (!resp.ok) throw new Error(`${path} → ${resp.status}`);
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
 * 快照会被**同时拉两遍**——每 30 秒多 1.4 MB 流量，还要多一次服务端 JSON 序列化。
 * 三个组件拿到的本来就是同一份数据，没有理由各拉各的。
 *
 * 共享后：第一个订阅者负责取数并广播，最后一个退订时停表。
 * **按 `path + intervalMs` 做键**，不同间隔的需求不会被强行统一成同一个节奏。
 */
type _Subscriber<T> = {
  setData: (v: T | null) => void;
  setError: (v: string | null) => void;
};

type _SharedPoll<T> = {
  timer: ReturnType<typeof setInterval> | null;
  subscribers: Set<_Subscriber<T>>;
  data: T | null;
  error: string | null;
};

const _sharedPolls = new Map<string, _SharedPoll<unknown>>();

export function usePoll<T>(
  path: string,
  intervalMs: number,
): { data: T | null; error: string | null; state: PollState } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const key = `${path}@${intervalMs}`;
    let shared = _sharedPolls.get(key) as _SharedPoll<T> | undefined;
    if (!shared) {
      shared = { timer: null, subscribers: new Set(), data: null, error: null };
      const entry: _SharedPoll<T> = shared;
      _sharedPolls.set(key, entry as _SharedPoll<unknown>);

      const broadcast = (d: T | null, e: string | null) => {
        entry.data = d;
        entry.error = e;
        entry.subscribers.forEach((s) => { s.setData(d); s.setError(e); });
      };
      const tick = async () => {
        try {
          broadcast(await getJson<T>(path), null);
        } catch (err) {
          // 只更新 error，**保留上次的数据**：一次抖动不该把整页擦成空白。
          entry.error = String(err);
          entry.subscribers.forEach((s) => s.setError(entry.error));
        }
      };
      void tick();
      entry.timer = setInterval(tick, intervalMs);
    }

    const sub: _Subscriber<T> = { setData, setError };
    shared.subscribers.add(sub);
    // **无条件同步共享 state**（v0.2.195，codex 评审指出）：
    // · 共享里已有数据 → 立刻显示，不必等下一个 tick；
    // · 共享里还没数据（换 path 了）→ `setData(null)` 清掉上一个 path 的旧数据。
    //   不清的话，切市场/切个股时旧市场的行会被贴到新标题下。
    // · **error 也要照抄**：原来 `else` 分支把 `setError(null)` 写死，于是
    //   "共享 entry 已经失败、但还没有数据"时，新挂载的组件显示的是 `loading`
    //   而不是 `error`——用户看到"一直在转"，而真相是请求早就失败了。
    //   这正是本仓库反复修的"没取到 ≠ 没有"的同一类问题。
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

  // 已有一份数据后又失败：仍算 `ok`（旧数据继续显示），error 另行提示，
  // 不让一次抖动把整页内容擦成空白。
  const state: PollState = data !== null ? "ok" : error !== null ? "error" : "loading";
  return { data, error, state };
}
