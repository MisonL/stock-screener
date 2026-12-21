// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { Signals } from "./Signals";

/**
 * 信号颜色必须跟**数据的 kind** 走，不是跟列标题（2026-11-28）。
 *
 * 起因：`Column` 里写的是 `colorVar(title === "突破" ? 1 : -1)`。若后端
 * 把一条 breakdown 混进突破列（分类逻辑变更、或接口返回了没见过的 kind），
 * 整列一个颜色 —— 读者据此判断方向，而颜色是错的。
 */

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const stub = (body: unknown) =>
  vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
    new Response(JSON.stringify(body), { status: 200,
      headers: { "Content-Type": "application/json" } }));

/**
 * 取 level 那一段的**内联 style 值**。
 *
 * 不能用 `getComputedStyle`：jsdom 不加载 style.css，CSS 变量解析不出来，
 * 一律返回 `rgb(0, 0, 0)`（实测）。React 把 `colorVar()` 的字符串原样写进
 * `style.color`，断言它就够了 —— 它正好是"用了哪个令牌"这个判据本身。
 */
function levelColorOf(code: string): string {
  const li = screen.getAllByText(code)[0].closest("li");
  const spans = li ? [...li.querySelectorAll("span")] : [];
  const level = spans.find((sp) => !sp.querySelector("a") && sp.textContent?.startsWith("L"));
  return level ? (level as HTMLElement).style.color : "";
}

describe("信号颜色跟 kind 不跟列标题", () => {
  test("突破信号显示红（涨）", async () => {
    stub({ rows: [{ id: 1, ts: "2026-11-28 10:00:00", code: "sh600519",
                    kind: "breakout", level: "L3", read_at: null }] });
    render(<Signals market="cn_main" />);
    await screen.findByText("sh600519");
    expect(levelColorOf("sh600519")).toBe("var(--up)");
  });

  test("跌破信号显示绿（跌）", async () => {
    stub({ rows: [{ id: 2, ts: "2026-11-28 10:00:00", code: "sz000001",
                    kind: "breakdown", level: "L2", read_at: null }] });
    render(<Signals market="cn_main" />);
    await screen.findByText("sz000001");
    expect(levelColorOf("sz000001")).toBe("var(--down)");
  });

  test("未知 kind 显示中性色，不猜方向", async () => {
    // 这条**特意**让它出现在突破列（kind=weird 但分到了 breakout 栏）——
    // 模拟"列标题与数据不一致"的情况。
    stub({ rows: [{ id: 3, ts: "2026-11-28 10:00:00", code: "sh601318",
                    kind: "weird", level: "L1", read_at: null }] });
    render(<Signals market="cn_main" />);
    await screen.findByText("sh601318");
    // 既不是红也不是绿
    expect(levelColorOf("sh601318")).toBe("var(--flat)");
  });
});
