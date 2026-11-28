// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { Stock } from "./Stock";
import { AgentLog } from "./AgentLog";
import { Sector } from "./Sector";
import { Watch } from "./Watch";
import { Pool } from "./Pool";

/**
 * 「没取到」不许呈现成「没有」。
 *
 * 这是本仓库（前端）反复出现的同一类缺陷，2026-11-28 一次性收口：
 *
 *   · K 线接口挂了  → 页面说「没有足够的 K 线」（像是这票没数据）
 *   · 成分股挂了    → 页面说「这个板块没有成分股数据」
 *   · 推送日志挂了  → 页面永远显示「加载中…」（永远不结束）
 *   · 删除请求 500  → 页面说「已删除」（**失败呈现成成功**，最危险）
 *   · 箱体接口挂了  → 只是静默不显示，读者无从判断
 *
 * 判据统一：**失败态必须有自己的文案，且与空态的文案不同**。
 * 只断言"没崩"是不够的 —— 上面每一条都是不崩但**说了错的话**。
 */

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** 让某个 API 返回 HTTP 500，其余返回给定的最小成功响应。 */
function failOn(badPrefix: string, okBody: unknown = { rows: [], bars: [], as_of: null }) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const path = String(input);
    if (path.startsWith(badPrefix)) {
      return new Response("boom", { status: 500 });
    }
    return new Response(JSON.stringify(okBody), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
  });
}

describe("K 线：失败不许说成「数据不足」", () => {
  test("/api/kline 500 时明确说加载失败，不说「没有足够的 K 线」", async () => {
    failOn("/api/kline", { rows: [], bars: [] });
    render(<Stock code="sh600519" market="cn_sh" />);
    expect(await screen.findByText(/K 线加载失败/)).toBeTruthy();
    // 关键：此时**不许**出现空态那句 —— 它会让人以为这票本来就没数据
    expect(document.body.textContent).not.toContain("没有足够的 K 线");
    // 且要说清"这不代表没数据"
    expect(document.body.textContent).toContain("不代表这只票没有数据");
  });

  test("接口成功但没有 bar 时，仍然说「没有足够的 K 线」", async () => {
    // 反向用例：别把空态一起改掉（改了就读者永远看不到"没数据"这个事实）
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) =>
      new Response(JSON.stringify(String(input).startsWith("/api/kline")
        ? { bars: [] } : { rows: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } }));
    render(<Stock code="sh600519" market="cn_sh" />);
    expect(await screen.findByText("没有足够的 K 线")).toBeTruthy();
    expect(document.body.textContent).not.toContain("K 线加载失败");
  });
});

describe("成分股：失败不许说成「没有成分股」", () => {
  test("members 500 时明确说读取失败", async () => {
    failOn("/api/sector/BK0475/members", { rows: [] });
    // 板块列表本身要成功，否则点不到
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.startsWith("/api/sector/BK0475/members")) {
        return new Response("boom", { status: 500 });
      }
      return new Response(JSON.stringify({ rows: [{ code: "BK0475", name: "银行", chg: 1.2, members: 3 }] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Sector />);
    fireEvent.click(await screen.findByText("银行"));
    expect(await screen.findByText(/成分股读取失败/)).toBeTruthy();
    expect(document.body.textContent).not.toContain("这个板块没有成分股数据");
  });
});

describe("推送日志：失败不许一直显示「加载中…」", () => {
  test("/api/push-log 500 时给出失败文案", async () => {
    failOn("/api/push-log", { rows: [], counts: {} });
    render(<AgentLog />);
    await waitFor(() => {
      const t = document.body.textContent ?? "";
      expect(t).toContain("推送记录读取失败");
    });
  });
});

describe("自选股：删除失败不许报「已删除」", () => {
  test("DELETE 返回 500 时明确说失败", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") {
        return new Response("boom", { status: 500 });
      }
      return new Response(JSON.stringify({ rows: [{ code: "sh600519", added_at: "x", note: null, pct_threshold: null }] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Watch />);
    const btn = await screen.findByLabelText("删除 sh600519");
    fireEvent.click(btn);
    expect(await screen.findByText(/删除 sh600519 失败/)).toBeTruthy();
    // 关键：不许出现「已删除」
    expect(document.body.textContent).not.toContain("已删除");
    // 且要提醒它可能还在
    expect(document.body.textContent).toContain("可能还在列表里");
  });

  test("DELETE 成功时报「已删除」并立即重取列表", async () => {
    let watchCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") {
        return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (path.startsWith("/api/watch")) {
        watchCalls += 1;
        return new Response(JSON.stringify({ rows: [{ code: "sh600519", added_at: "x", note: null, pct_threshold: null }] }),
          { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Watch />);
    fireEvent.click(await screen.findByLabelText("删除 sh600519"));
    expect(await screen.findByText(/已删除 sh600519/)).toBeTruthy();
    // 删除成功后必须**立刻**重取（否则列表与文案要错开一整个轮询周期）
    await waitFor(() => expect(watchCalls).toBeGreaterThanOrEqual(2));
  });
});

describe("池子：坏数据不许崩，也不许显示 NaN", () => {
  test("factors 是非法 JSON 时照常渲染（不触发错误边界）", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
      new Response(JSON.stringify({
        trade_date: 20261127,
        rows: [{ code: "sh600519", score: 1, box_days: 20, pos_in_box: 0.5, factors: "{坏的" }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    expect(() => render(<Pool market="cn_sh" />)).not.toThrow();
    expect(await screen.findByText("sh600519")).toBeTruthy();
  });

  test("pos_in_box 缺失时显示「—」，不显示 NaN%", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
      new Response(JSON.stringify({
        trade_date: 20261127,
        rows: [{ code: "sh600519", score: 1, box_days: 20, factors: {} }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    render(<Pool market="cn_sh" />);
    expect(await screen.findByText("sh600519")).toBeTruthy();
    expect(document.body.textContent).not.toContain("NaN");
  });
});

/**
 * 第二组（Codex 2026-11-28 第二轮）：**旧响应不许盖掉新状态**。
 *
 * 上面那批修的是"失败说成空"，这一批修的是"迟到的旧响应把新结果冲掉" ——
 * 同一类错误的另一种形态：读者看到的不是"最近的真相"，而是一个已经
 * 过期、却又看起来很合理的结果。
 */
describe("迟到的旧响应不许覆盖新状态", () => {
  /** 可控延时的 fetch：按 path 命中规则返回，且能控制何时 resolve。 */
  function deferred() {
    let resolve!: (r: Response) => void;
    const p = new Promise<Response>((res) => { resolve = res; });
    return { p, resolve };
  }

  test("连删两只自选股：第一次刷新的旧列表不许把已删的写回去", async () => {
    // 第二次刷新先回（只有空列表），第一次刷新后回（还带着刚删掉的那只）。
    const slow = deferred();
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") {
        return new Response("{}", { status: 200 });
      }
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows: [
            { code: "sh600519", added_at: "x", note: null, pct_threshold: null },
            { code: "sz000001", added_at: "x", note: null, pct_threshold: null },
          ] }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (watchN === 2) return slow.p;     // 这次故意压着不回
        return new Response(JSON.stringify({ rows: [] }),
          { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });

    render(<Watch />);
    expect(await screen.findByText("sh600519")).toBeTruthy();

    // 删第一只 -> 触发第 2 次读取（压着不回）
    fireEvent.click(screen.getByLabelText("删除 sh600519"));
    await waitFor(() => expect(watchN).toBeGreaterThanOrEqual(2));

    // 删第二只 -> 触发第 3 次读取（立刻回空列表）
    fireEvent.click(screen.getByLabelText("删除 sz000001"));
    await waitFor(() => expect(watchN).toBeGreaterThanOrEqual(3));

    // 现在让**过期**的第 2 次响应回来（列表里还有两只）
    await act(async () => {
      slow.resolve(new Response(JSON.stringify({ rows: [
        { code: "sh600519", added_at: "x", note: null, pct_threshold: null },
        { code: "sz000001", added_at: "x", note: null, pct_threshold: null },
      ] }), { status: 200, headers: { "Content-Type": "application/json" } }));
    });

    // 过期响应不许复活已删掉的票
    await waitFor(() => {
      expect(document.body.textContent).not.toContain("sh600519");
    });
  });

  test("切板块后，上一个板块的慢响应不许覆盖当前板块", async () => {
    const slowA = deferred();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.startsWith("/api/sector/A/members")) return slowA.p;
      if (path.startsWith("/api/sector/B/members")) {
        return new Response(JSON.stringify({ rows: [{ code: "sz000002", name: "B成分" }] }),
          { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [
        { code: "A", name: "板块A", chg: 1, members: 1 },
        { code: "B", name: "板块B", chg: 2, members: 1 },
      ] }), { status: 200, headers: { "Content-Type": "application/json" } });
    });

    render(<Sector />);
    fireEvent.click(await screen.findByText("板块A"));
    fireEvent.click(await screen.findByText("板块B"));
    expect(await screen.findByText(/B成分/)).toBeTruthy();

    // A 的慢响应此时才回来（还带着 A 的成员）——不许盖掉 B
    await act(async () => {
      slowA.resolve(new Response(JSON.stringify({ rows: [{ code: "sh600000", name: "A成分" }] }),
        { status: 200, headers: { "Content-Type": "application/json" } }));
    });
    expect(document.body.textContent).toContain("B成分");
    expect(document.body.textContent).not.toContain("A成分");
  });

  test("K 线重试期间显示加载中，不误报「没有足够的 K 线」", async () => {
    let klineN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.startsWith("/api/kline")) {
        klineN += 1;
        if (klineN === 1) return new Response("boom", { status: 500 });
        return new Promise<Response>(() => {});   // 重试永远不回
      }
      return new Response(JSON.stringify({ rows: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });

    render(<Stock code="sh600519" market="cn_sh" />);
    expect(await screen.findByText(/K 线加载失败/)).toBeTruthy();
    fireEvent.click(screen.getByText("重试"));
    expect(await screen.findByText("正在拉 K 线…")).toBeTruthy();
    expect(document.body.textContent).not.toContain("没有足够的 K 线");
  });

  test("因子数据损坏时，展开明细明确说读取失败", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
      new Response(JSON.stringify({
        trade_date: 20261127,
        rows: [{ code: "sh600519", score: 1, box_days: 20, pos_in_box: 0.5, factors: "{坏的" }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    render(<Pool market="cn_sh" />);
    fireEvent.click(await screen.findByText("sh600519"));
    expect(await screen.findByText(/因子明细读取失败/)).toBeTruthy();
  });

  test("推送读取失败时保留上次汇总，并标明来历（用 fake timers 推进一轮轮询）", async () => {
    let n = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).startsWith("/api/push-log")) {
        n += 1;
        if (n === 1) {
          return new Response(JSON.stringify({ rows: [], counts: { accepted: 3, suppressed: 2, failed: 1 } }),
            { status: 200, headers: { "Content-Type": "application/json" } });
        }
        return new Response("boom", { status: 500 });
      }
      return new Response(JSON.stringify({ rows: [], counts: {} }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    // 轮询间隔 30s，真实等不起 —— 用 fake timers 推进一轮。
    // `shouldAdvanceTime: true` 让 waitFor 自己的定时器也能走。
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<AgentLog />);
      // 首次成功：看得到汇总
      await waitFor(() => expect(screen.queryByText("已送达 3")).toBeTruthy());
      // 推进一轮轮询 -> 第二次 fetch 返回 500
      await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
      // 失败提示出现了
      await waitFor(() =>
        expect(document.body.textContent).toContain("推送记录读取失败"));
      // 但上次的汇总**不许跟着消失**，并要标明来历
      expect(document.body.textContent).toContain("已送达 3");
      expect(document.body.textContent).toContain("被抑制 2");
      expect(document.body.textContent).toContain("以下汇总来自上次成功读取");
    } finally {
      vi.useRealTimers();
    }
  });
});

/**
 * 第三组（Codex 2026-11-28 第三轮）：更细的"旧结果盖新结果"。
 */
describe("请求乱序与形状异常", () => {
  test("同一 effect 内慢响应晚到，不许把新结果盖回去", async () => {
    // 轮询 3s 一次；让某一次特别慢，断言它晚到的结果被丢弃。
    let n = 0;
    const slow = (() => {
      let resolve!: (r: Response) => void;
      const p = new Promise<Response>((res) => { resolve = res; });
      return { p, resolve };
    })();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (!String(input).startsWith("/api/watch")) {
        return new Response(JSON.stringify({ rows: [] }), { status: 200 });
      }
      n += 1;
      if (n === 2) return slow.p;                        // 第 2 次压着不回
      const rows = n >= 3 ? [] : [{ code: "sh600519", added_at: "x", note: null, pct_threshold: null }];
      return new Response(JSON.stringify({ rows }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<Watch />);
      await waitFor(() => expect(screen.queryByText("sh600519")).toBeTruthy());
      await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });  // 发出第 2 次（慢）
      await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });  // 发出第 3 次（快，空）
      await waitFor(() => expect(screen.queryByText("sh600519")).toBeNull());
      // 让第 2 次的**过期**响应回来（还带着那只票）
      await act(async () => {
        slow.resolve(new Response(JSON.stringify({ rows: [
          { code: "sh600519", added_at: "x", note: null, pct_threshold: null },
        ] }), { status: 200, headers: { "Content-Type": "application/json" } }));
      });
      expect(screen.queryByText("sh600519")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  test("factors 为 null（后端表示损坏）时，展开明细说读取失败", async () => {
    // 这是**真实 API 响应形态**：api/routes.py 在 JSON 解析失败时返回 null。
    vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
      new Response(JSON.stringify({
        trade_date: 20261127,
        rows: [{ code: "sh600519", score: 1, box_days: 20, pos_in_box: 0.5, factors: null }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    render(<Pool market="cn_sh" />);
    fireEvent.click(await screen.findByText("sh600519"));
    expect(await screen.findByText(/因子明细读取失败/)).toBeTruthy();
  });

  test("factors 键缺失（确实没有因子）时，显示合法空明细而不是失败", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
      new Response(JSON.stringify({
        trade_date: 20261127,
        rows: [{ code: "sh600519", score: 1, box_days: 20, pos_in_box: 0.5 }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    render(<Pool market="cn_sh" />);
    fireEvent.click(await screen.findByText("sh600519"));
    expect(document.body.textContent).not.toContain("因子明细读取失败");
  });

  test("成分股 rows 不是数组时，走读取失败分支而不是「没有成分股」", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.includes("/members")) {
        return new Response(JSON.stringify({ rows: null }),
          { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [{ code: "BK0475", name: "银行", chg: 1, members: 3 }] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Sector />);
    fireEvent.click(await screen.findByText("银行"));
    expect(await screen.findByText(/成分股读取失败/)).toBeTruthy();
    expect(document.body.textContent).not.toContain("这个板块没有成分股数据");
  });

  test("删除成功后重取失败：本地立刻隐藏该条，并提示刷新失败", async () => {
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") return new Response("{}", { status: 200 });
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows: [
            { code: "sh600519", added_at: "x", note: null, pct_threshold: null },
          ] }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        return new Response("boom", { status: 500 });   // 重取失败
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    render(<Watch />);
    fireEvent.click(await screen.findByLabelText("删除 sh600519"));
    expect(await screen.findByText(/已删除 sh600519/)).toBeTruthy();
    // 重取失败 -> 旧列表还在，但已确认删除的那条必须本地隐藏，不许再出现
    await waitFor(() => expect(screen.queryByLabelText("删除 sh600519")).toBeNull());
    await waitFor(() =>
      expect(document.body.textContent).toContain("列表刷新失败"));
  });
});
