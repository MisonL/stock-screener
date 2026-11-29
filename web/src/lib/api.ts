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

export function usePoll<T>(
  path: string,
  intervalMs: number,
): { data: T | null; error: string | null; state: PollState } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  useEffect(() => {
    // **每次 effect 用一个自己的序号**：原来共用 `alive` 这一格 ref，
    // cleanup 置 false 后新 effect 立刻又置回 true，于是上一个 path 的在途请求
    // 回来时 `alive.current === true` 被照收——切市场（或切个股代码）时，
    // 旧市场的行会被贴到新市场的标签下，最长持续到下一个轮询周期。
    const seq = ++seqRef.current;
    const fresh = () => seq === seqRef.current;
    setData(null);                 // 换 path 就该先清空，别让旧数据冒充新数据
    setError(null);
    const tick = async () => {
      try {
        const next = await getJson<T>(path);
        if (fresh()) {
          setData(next);
          setError(null);
        }
      } catch (err) {
        if (fresh()) setError(String(err));
      }
    };
    void tick();
    const timer = setInterval(tick, intervalMs);
    return () => {
      clearInterval(timer);
    };
  }, [path, intervalMs]);

  // 已有一份数据后又失败：仍算 `ok`（旧数据继续显示），error 另行提示，
  // 不让一次抖动把整页内容擦成空白。
  const state: PollState = data !== null ? "ok" : error !== null ? "error" : "loading";
  return { data, error, state };
}
