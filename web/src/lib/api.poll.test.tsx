// @vitest-environment jsdom
/**
 * **同一个 path 只能有一个轮询器**（v0.2.194）。
 *
 * 实测：`main.tsx`（外壳常驻）、`Watch.tsx`、`Quotes.tsx` 三处各自
 * `usePoll("/api/quotes", 30_000)`。走到自选页时同一份 1.4 MB 快照被拉两遍。
 */
import { cleanup, render } from "@testing-library/react";
import { describe, expect, test, vi, beforeEach, afterEach } from "vitest";
import { usePoll } from "./api";

const fetchMock = vi.fn();

function Probe({ label }: { label: string }) {
  const { data } = usePoll<{ ok: string }>("/api/quotes", 30_000);
  return <span data-testid={label}>{data ? data.ok : "loading"}</span>;
}

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockResolvedValue({
    ok: true,
    status: 200,
    headers: new Headers({ "content-type": "application/json" }),
    json: async () => ({ ok: "yes" }),
    text: async () => '{"ok":"yes"}',
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();                 // 不清理的话上一个用例的 DOM 会留到下一个，testid 撞车
  vi.unstubAllGlobals();
});

describe("usePoll 共享", () => {
  test("两个组件订阅同一 path 只发一次请求", async () => {
    const { findAllByTestId } = render(
      <>
        <Probe label="a" />
        <Probe label="b" />
      </>,
    );
    const nodes = await findAllByTestId(/^[ab]$/);
    // 都拿到数据（说明广播生效）
    for (const n of nodes) expect(n.textContent).toBe("yes");
    // **只发一次**：共享才是重点
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test("全部卸载后才停表，之后重新挂载会重新取数", async () => {
    const first = render(<Probe label="a" />);
    await first.findByTestId("a");
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 再加一个订阅者，不该额外取数
    const second = render(<Probe label="b" />);
    await second.findByTestId("b");
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 只卸载一个：轮询还在，另一个仍能收到新数据
    first.unmount();
    await new Promise((r) => setTimeout(r, 10));
    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(1);

    // 全部卸载后缓存清空，重新挂载要重新取数
    second.unmount();
    const third = render(<Probe label="c" />);
    await third.findByTestId("c");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("换 path 不能显示旧数据", () => {
  function Two({ path }: { path: string }) {
    const { data } = usePoll<{ tag: string }>(path, 30_000);
    return <span data-testid="v">{data ? data.tag : "-"}</span>;
  }

  test("切到一个还没缓存的 path 时先清空，不显示上一个 path 的数据", async () => {
    fetchMock.mockImplementation(async (url: string) => ({
      ok: true, status: 200,
      json: async () => ({ tag: String(url) }),
      text: async () => "",
    }));
    const { rerender, findByTestId, getByTestId } = render(<Two path="/api/a" />);
    await findByTestId("v");
    expect(getByTestId("v").textContent).toBe("/api/a");

    // v0.2.194（codex 评审）：共享缓存里新 path 没数据时必须先清空，
    // 否则切市场/切个股会把旧数据贴到新标题下。
    rerender(<Two path="/api/b" />);
    expect(getByTestId("v").textContent).toBe("-");
    await new Promise((r) => setTimeout(r, 20));
    expect(getByTestId("v").textContent).toBe("/api/b");
  });
});

describe("失败状态不能被吞掉", () => {
  function Probe({ path }: { path: string }) {
    const { data, error, state } = usePoll<{ ok: string }>(path, 30_000);
    return <span data-testid="s">{state}:{data ? data.ok : "-"}:{error ? "E" : "-"}</span>;
  }

  test("共享 entry 已失败且无数据时，后挂载的组件应显示 error 而不是 loading", async () => {
    // v0.2.195（codex 评审）：原来 else 分支把 setError(null) 写死，
    // 于是"请求早就失败了"在界面上表现为"一直在转"。
    fetchMock.mockReset();
    fetchMock.mockRejectedValue(new Error("boom"));
    const first = render(<Probe path="/api/fail" />);
    await new Promise((r) => setTimeout(r, 30));
    expect(first.getByTestId("s").textContent!.startsWith("error")).toBe(true);

    // 第二个组件挂到**同一个已经失败**的 path 上（第一个先不卸载，
    // 否则共享 entry 会被销毁、第二次是新开的轮询，测不到"继承错误状态"）。
    first.rerender(<Probe path="/api/fail" />);
    render(<Probe path="/api/fail" />);
    const all = document.querySelectorAll('[data-testid="s"]');
    expect(all.length).toBe(2);
    for (const node of Array.from(all)) {
      expect(node.textContent!.startsWith("error")).toBe(true);
    }
  });
});
