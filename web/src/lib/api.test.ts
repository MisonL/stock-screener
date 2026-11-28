// @vitest-environment jsdom
import { describe, expect, test, vi, afterEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { usePoll } from "./api";

/**
 * `usePoll` 的直接测试（2026-11-28 补）。
 *
 * 这个 hook 是全部页面的取数入口，本轮在它上面改了三版
 * （共享 ref -> 局部 alive -> 请求序号），但**一直没有它的直接测试** ——
 * 全靠各页面间接覆盖，于是每次都只能靠 Codex 在别的用例里发现回归。
 *
 * 这里把它的契约直接锁住：
 *   1. 慢于轮询间隔时，结果**必须**落地（我曾在版本二把它改成永远不落地）
 *   2. 乱序响应只认**比已应用的更新**的那一次
 *   3. path 变化清状态；reloadKey 变化**不清**（否则列表闪空白）
 *   4. 已有数据后失败仍算 ok（不擦内容），error 另行提示
 */

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200, headers: { "Content-Type": "application/json" },
  });

describe("usePoll 核心契约", () => {
  test("正常情况：拿到数据后 state 变 ok", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => json({ n: 1 }));
    const { result } = renderHook(() => usePoll<{ n: number }>("/x", 60_000));
    await waitFor(() => expect(result.current.state).toBe("ok"));
    expect(result.current.data).toEqual({ n: 1 });
    expect(result.current.error).toBeNull();
  });

  test("接口比轮询间隔还慢时，结果仍然落地（不许永久停加载中）", async () => {
    // 版本二用 `my === seq` 判定，接口一慢于间隔就**丢弃所有结果**。
    let n = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      n += 1;
      await new Promise((r) => setTimeout(r, 60));   // 比 40ms 间隔慢
      return json({ n });
    });
    const { result } = renderHook(() => usePoll<{ n: number }>("/slow", 40));
    await waitFor(() => expect(result.current.state).toBe("ok"), { timeout: 3000 });
    expect(result.current.data?.n).toBeGreaterThanOrEqual(1);
  });

  test("乱序响应：后发出的先回，先发出的（更旧）不许覆盖", async () => {
    // 第 1 次故意比第 2 次慢：t=0 发出(80ms)、t=40 发出(10ms) ->
    // t=50 第 2 次带着 "new" 落地，t=80 第 1 次带着 "old" 才到。
    let call = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      call += 1;
      const my = call;
      await new Promise((r) => setTimeout(r, my === 1 ? 80 : 10));
      return json({ v: my === 1 ? "old" : "new" });
    });
    const { result } = renderHook(() => usePoll<{ v: string }>("/race", 40));
    await waitFor(() => expect(result.current.data?.v).toBe("new"), { timeout: 3000 });
    // 再等一会儿，让那条更旧的响应到达；它不许把 "new" 盖成 "old"
    await act(async () => { await new Promise((r) => setTimeout(r, 120)); });
    expect(result.current.data?.v).toBe("new");
  });

  test("path 变化会清状态（换了一份数据源）", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) =>
      json({ path: String(input) }));
    const { result, rerender } = renderHook(
      ({ p }: { p: string }) => usePoll<{ path: string }>(p, 60_000), { initialProps: { p: "/a" } });
    await waitFor(() => expect(result.current.data?.path).toBe("/a"));
    rerender({ p: "/b" });
    // 新请求回来前不应继续显示 /a 的内容
    await waitFor(() => expect(result.current.data?.path).toBe("/b"));
  });

  test("reloadKey 变化**不清**已有数据（否则写操作后列表会闪一下空白）", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => json({ rows: [1, 2] }));
    const { result, rerender } = renderHook(
      ({ k }: { k: number }) => usePoll<{ rows: number[] }>("/same", 60_000, k),
      { initialProps: { k: 0 } });
    await waitFor(() => expect(result.current.data?.rows.length).toBe(2));
    rerender({ k: 1 });
    // 立刻断言：不能出现 data 变 null 的中间态
    expect(result.current.data?.rows.length).toBe(2);
  });

  test("已有数据后失败：仍算 ok，旧内容保留，error 另行给出", async () => {
    let n = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      n += 1;
      if (n === 1) return json({ rows: [7] });
      return new Response("boom", { status: 500 });
    });
    const { result } = renderHook(() => usePoll<{ rows: number[] }>("/f", 40));
    await waitFor(() => expect(result.current.state).toBe("ok"));
    await waitFor(() => expect(result.current.error).not.toBeNull(), { timeout: 3000 });
    // 不擦内容
    expect(result.current.data?.rows).toEqual([7]);
    expect(result.current.state).toBe("ok");
  });

  test("切 path 后，旧 path 的迟到响应不许落地（effect 存活标记）", async () => {
    // 这条打的是 effect 局部的 `alive`：path 从 /a 切到 /b 时，旧 effect
    // 的 cleanup 会把它置 false，于是 /a 的迟到响应被丢弃。
    // 若去掉 `alive = false`，/a 会在 /b 已经显示之后把内容盖回去
    // （读者看到 URL 是 /b、内容是 /a）。
    let call = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      call += 1;
      const my = call;
      const path = String(input);
      await new Promise((r) => setTimeout(r, path === "/a" ? 90 : 5));
      return json({ path: path + "#" + my });
    });
    const { result, rerender } = renderHook(
      ({ p }: { p: string }) => usePoll<{ path: string }>(p, 60_000), { initialProps: { p: "/a" } });
    rerender({ p: "/b" });                      // 立刻切走，/a 还在路上
    await waitFor(() => expect(result.current.data?.path?.startsWith("/b")).toBe(true), { timeout: 3000 });
    // 等 /a 那条迟到响应到达
    await act(async () => { await new Promise((r) => setTimeout(r, 150)); });
    expect(result.current.data?.path?.startsWith("/b")).toBe(true);
  });
});
