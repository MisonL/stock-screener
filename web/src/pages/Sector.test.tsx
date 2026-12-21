// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { Sector } from "./Sector";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const stub = (body: unknown) =>
  vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
    new Response(JSON.stringify(body), { status: 200,
      headers: { "Content-Type": "application/json" } }));

describe("板块页对缺字段要稳", () => {
  test("chg 整个键不存在时不许崩（实机白屏的原始触发点）", async () => {
    // 实机：接口给的是 `pct`，组件读 `chg` → undefined → toFixed 抛错。
    // 这里**不套 ErrorBoundary**，直接渲染组件，确认它自己就不崩。
    stub({ rows: [{ code: "BK0475", name: "银行", pct: 1.23 }] });
    expect(() => render(<Sector />)).not.toThrow();
    expect(await screen.findByText("银行")).toBeTruthy();
  });

  test("chg 为 null / NaN / 字符串时都显示「—」，不显示 0.00%", async () => {
    stub({ rows: [
      { code: "A", name: "甲", chg: null },
      { code: "B", name: "乙", chg: NaN },
      { code: "C", name: "丙", chg: "1.2" },
    ] });
    render(<Sector />);
    expect(await screen.findByText("甲")).toBeTruthy();
    const dashes = screen.getAllByText("—");
    expect(dashes.length).toBeGreaterThanOrEqual(3);
    expect(document.body.textContent).not.toContain("0.00%");
  });

  test("正常的 chg 照常显示带符号百分比", async () => {
    stub({ rows: [{ code: "A", name: "甲", chg: 1.234, members: 12 }] });
    render(<Sector />);
    expect(await screen.findByText("+1.23%")).toBeTruthy();
    expect(screen.getByText("12 只")).toBeTruthy();
  });
});

test("没有成分股名单的板块不可点（避免点开一片空白）", async () => {
  // v0.2.194：172 个概念板块有成员**数**但没有名单，点开是永远空白的面板，
  // 用户会以为"数据丢了"。
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (String(url).includes("/api/sector")) {
      return {
        ok: true, status: 200,
        json: async () => ({ as_of: "2026-12-01T10:00:00+08:00", rows: [
          { code: "gn_x", name: "概念有名单", chg: 1.0, members: 10, has_members: true },
          { code: "gn_y", name: "概念无名单", chg: 2.0, members: 97, has_members: false },
        ] }),
        text: async () => "",
      } as unknown as Response;
    }
    return { ok: true, status: 200, json: async () => ({ rows: [] }), text: async () => "" } as unknown as Response;
  }));
  render(<Sector />);
  const no = await screen.findByText("概念无名单");
  const li = no.closest("li")!;
  expect(li.className).not.toContain("clickable");
  const yes = await screen.findByText("概念有名单");
  expect(yes.closest("li")!.className).toContain("clickable");
});
