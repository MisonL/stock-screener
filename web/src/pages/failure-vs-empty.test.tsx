// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { Stock } from "./Stock";
import { AgentLog } from "./AgentLog";
import { Sector } from "./Sector";
import { Watch } from "./Watch";
import { Pool } from "./Pool";
import { Home } from "./Home";
import { Quotes } from "./Quotes";
import { Settings } from "./Settings";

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
    vi.spyOn(globalThis, "fetch").mockImplementation(async (_input, init) => {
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

  test("慢响应不许把已应用的更新盖回去（用未删除条目的备注判定）", async () => {
    // ⚠️ 判据必须落在**未删除**的条目上（Codex 2026-11-28 P3）：
    // 只断言"已删的那只不可见"是没有判别力的 —— 本地 `removed` 标记会把它
    // 从**任何**响应里滤掉，哪怕 `alive` 检查被整个删掉也照样通过。
    // 所以让第三只票 sz000002 的备注在新旧响应里不同，断言迟到响应到达后
    // 显示的仍是**新**备注。
    const slow = deferred();
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") {
        return new Response("{}", { status: 200 });
      }
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        const row = (note: string) =>
          ({ code: "sz000002", added_at: "x", note, pct_threshold: null });
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows: [row("旧备注")] }),
            { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (watchN === 2) return slow.p;     // 这次故意压着不回（内容=旧备注）
        return new Response(JSON.stringify({ rows: [row("新备注")] }),
          { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });

    // 用 fake timers 推进两轮轮询：第 2 次压着不回，第 3 次立刻回新备注。
    // （不能靠"删除"去触发 —— 删除后本地覆盖层会把那一行隐藏，
    //   正好把这个用例要观察的对象藏起来了。）
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<Watch />);
      expect(await screen.findByText("旧备注")).toBeTruthy();

      await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });  // 第 2 次（慢）
      await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });  // 第 3 次（快）
      await waitFor(() => expect(watchN).toBeGreaterThanOrEqual(3));
      expect(await screen.findByText("新备注")).toBeTruthy();

      // 让**过期**的第 2 次响应回来（内容还是"旧备注"）
      await act(async () => {
        slow.resolve(new Response(JSON.stringify({ rows: [
          { code: "sz000002", added_at: "x", note: "旧备注", pct_threshold: null },
        ] }), { status: 200, headers: { "Content-Type": "application/json" } }));
      });

      // 过期响应不许把界面盖回旧内容
      await waitFor(() => {
        expect(document.body.textContent).not.toContain("旧备注");
      });
    } finally {
      vi.useRealTimers();
    }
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

  test("接口比轮询间隔还慢时，数据仍能显示（不许永久停在加载中）", async () => {
    // 这是 Codex 2026-11-28 P1 抓到的**我引入的回归**：
    // 第一版判据是 `my === seq`（是不是最新发出的那次），接口一旦比轮询
    // 间隔慢（3.2s > 3s），每次响应到达前 `seq` 都已递增 ——
    // 于是**所有成功和失败的结果全被丢弃**，页面永远停在「加载中」。
    // 把一个偶发问题改成了必然的挂死，比原 bug 更糟。
    let n = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (!String(input).startsWith("/api/watch")) {
        return new Response(JSON.stringify({ rows: [] }), { status: 200 });
      }
      n += 1;
      await new Promise((r) => setTimeout(r, 3_200));      // 比 3000ms 间隔慢
      return new Response(JSON.stringify({ rows: [
        { code: "sh600519", added_at: "x", note: `第${n}次`, pct_threshold: null },
      ] }), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<Watch />);
      await act(async () => { await vi.advanceTimersByTimeAsync(12_000); });
      // 慢归慢，必须**有结果落地**
      await waitFor(() => expect(screen.queryByText("sh600519")).toBeTruthy());
      expect(document.body.textContent).not.toContain("正在拉取自选");
    } finally {
      vi.useRealTimers();
    }
  });

  test("删除后服务端重取成功：覆盖层退场，别处加回来的能重新显示", async () => {
    // 覆盖层若永不过期，就成了一条永久的谎 —— 另一个标签页把同一只票
    // 加回来，本页永远看不到（Codex 2026-11-28 P2）。
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") return new Response("{}", { status: 200 });
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        // 第 1 次：有票；删除后重取（第 2 次起）：**服务端仍有这只票**
        // （模拟删除实际没生效 / 另一标签页刚加回来）
        return new Response(JSON.stringify({ rows: [
          { code: "sh600519", added_at: "x", note: null, pct_threshold: null },
        ] }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    render(<Watch />);
    fireEvent.click(await screen.findByLabelText("删除 sh600519"));
    // 删除后本地先隐藏
    await waitFor(() => expect(screen.queryByLabelText("删除 sh600519")).toBeNull());
    // 服务端重取成功、列表里仍有它 -> 覆盖层退场，必须重新显示
    // （否则读者以为删了，实际服务端还在，而界面再也不提示）
    await waitFor(() => expect(screen.queryByLabelText("删除 sh600519")).toBeTruthy());
    expect(watchN).toBeGreaterThanOrEqual(2);
  });

  test("删除后重新加入同一只票：列表里只有一行（不许产生重复行）", async () => {
    // 覆盖层若"追加一行"，重新加入会和 data 里那条撞成重复的 React key，
    // 而且后续成功刷新只返回一条时，旧备注行还残留在界面上
    // （Codex 2026-11-28 P2）。
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") return new Response("{}", { status: 200 });
      if (init?.method === "POST") return new Response("{}", { status: 200 });
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows: [
            { code: "sh600519", added_at: "x", note: "原备注", pct_threshold: null },
          ] }), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        return new Response("boom", { status: 500 });    // 重取一直失败
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    render(<Watch />);
    fireEvent.click(await screen.findByLabelText("删除 sh600519"));
    await waitFor(() => expect(screen.queryByLabelText("删除 sh600519")).toBeNull());

    // 重新加入（服务端 POST 成功，但重取仍失败）
    fireEvent.change(screen.getByLabelText("代码"), { target: { value: "sh600519" } });
    fireEvent.click(screen.getByText("加入"));
    await waitFor(() => expect(document.body.textContent).toContain("已加入"));

    // 重新加入后待确认标记要解除 —— 但列表里该 code 只许出现一次
    // 必须**恰好一条**：0 条说明待确认标记没解除（读者重新加入后看不到它），
    // 2 条说明覆盖层追加了重复行。两个方向都要挡。
    await waitFor(() => {
      expect(screen.queryAllByText("sh600519").length).toBe(1);
    });
  });

  test("删除前在途的轮询成功，不许清掉待确认删除标记", async () => {
    // 场景来源：Codex 2026-11-28 指出"删除前发出的 GET 可以在 effect 清理前
    // 通过序号检查，它的更新会和删除操作的更新在同一批次提交 —— 此时 data
    // 变了，但它不是删除后的结果"。生产判据已改成"成功序号(okSeq)达到写
    // 操作之后"，不再依赖 data 引用变化。
    //
    // ⚠️ 诚实记录：**本用例没能通过注入验证**。把判据改回宽松形式
    // （wantOk=0，即"任何成功都清"）后，本文件仍然全绿 —— 因为下面的 mock
    // 时序里，那个过期响应会被 `usePoll` 的序号判据（my > lastApplied）
    // 丢弃，okSeq 根本不变，effect 不重跑。要真正复现 Codex 描述的
    // "同一批次提交"，需要更底层的调度控制，当前 jsdom + mock 做不到。
    // 所以这条**验证的是端到端行为**（删除后那一行保持隐藏），
    // 不能当作"okSeq 判据被证明有效"的证据。
    let watchN = 0;
    let releaseSlow!: (r: Response) => void;
    const slow = new Promise<Response>((res) => { releaseSlow = res; });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") return new Response("{}", { status: 200 });
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        const rows = [{ code: "sh600519", added_at: "x", note: null, pct_threshold: null }];
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows }),
            { status: 200, headers: { "Content-Type": "application/json" } });
        }
        if (watchN === 2) return slow;                 // 删除前发出、删除后才回
        return new Response("boom", { status: 500 });   // 删除触发的重取失败
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<Watch />);
      expect(await screen.findByLabelText("删除 sh600519")).toBeTruthy();

      // 让第 2 次轮询发出（压着不回）
      await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });
      expect(watchN).toBeGreaterThanOrEqual(2);

      // 删除：触发第 3 次（失败），并记下"期望的成功序号"
      fireEvent.click(screen.getByLabelText("删除 sh600519"));
      await waitFor(() => expect(watchN).toBeGreaterThanOrEqual(3));

      // 让**删除前**那个响应回来，且与删除的更新尽量同批提交
      await act(async () => {
        releaseSlow(new Response(JSON.stringify({
          rows: [{ code: "sh600519", added_at: "x", note: null, pct_threshold: null }],
        }), { status: 200, headers: { "Content-Type": "application/json" } }));
      });

      // 它晚于删除发生、但不是"删除后的成功"，标记不许被清
      await waitFor(() => expect(screen.queryByLabelText("删除 sh600519")).toBeNull());
    } finally {
      vi.useRealTimers();
    }
  });

  test("连续删两只：每次删除都要立刻发一次 GET（不许合并成一次）", async () => {
    // 这个用例是 Codex 指出的：上一版只删一只，于是把
    // `setBump(n => n + 1)` 改成 `setBump(1)` 也能过 —— 第二次删除
    // 就不会立刻重取了。
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "DELETE") return new Response("{}", { status: 200 });
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        // 服务端始终返回两只（模拟删除没生效，让第二次删除有对象可点）
        return new Response(JSON.stringify({ rows: [
          { code: "sh600519", added_at: "x", note: null, pct_threshold: null },
          { code: "sz000001", added_at: "x", note: null, pct_threshold: null },
        ] }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<Watch />);
      expect(await screen.findByLabelText("删除 sh600519")).toBeTruthy();
      expect(watchN).toBe(1);

      fireEvent.click(screen.getByLabelText("删除 sh600519"));
      await waitFor(() => expect(watchN).toBeGreaterThanOrEqual(2));

      // 第二次删除前**不再推进 3 秒计时器**，全靠 bump 触发
      fireEvent.click(await screen.findByLabelText("删除 sz000001"));
      await waitFor(() => expect(watchN).toBeGreaterThanOrEqual(3));
    } finally {
      vi.useRealTimers();
    }
  });


  test("加入成功后重取失败：新行仍然可见（本地合并）", async () => {
    // 写成功 -> bump -> 重取失败 -> data 还是旧快照（不含新行）。
    // 若"加入"只解除删除标记而不本地合并，读者会看到「已加入」提示，
    // 但列表里根本没有那一行（Codex 2026-11-28 P2）。
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      if (init?.method === "POST") return new Response("{}", { status: 200 });
      if (String(input).startsWith("/api/watch")) {
        watchN += 1;
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows: [] }),
            { status: 200, headers: { "Content-Type": "application/json" } });
        }
        return new Response("boom", { status: 500 });
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    render(<Watch />);
    fireEvent.change(await screen.findByLabelText("代码"), { target: { value: "sh600519" } });
    fireEvent.change(screen.getByLabelText("备注"), { target: { value: "新加的" } });
    fireEvent.click(screen.getByText("加入"));
    await waitFor(() => expect(document.body.textContent).toContain("已加入"));
    // 重取失败，但本地合并的那一行必须在
    await waitFor(() => expect(screen.queryAllByText("sh600519").length).toBe(1));
    expect(document.body.textContent).toContain("新加的");
  });

  test("加入后重取失败的新股，删除后也必须立刻消失", async () => {
    // `pendingAdd` 渲染的行不受 `pendingDel` 约束（后者只过滤服务端快照），
    // 所以删除它时如果不同步清 pendingAdd，界面说了「已删除」但那一行
    // 和删除按钮会一直留到下一次成功刷新（Codex 2026-11-28 P2）。
    let watchN = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "POST" || init?.method === "DELETE") {
        return new Response("{}", { status: 200 });
      }
      if (path.startsWith("/api/watch")) {
        watchN += 1;
        if (watchN === 1) {
          return new Response(JSON.stringify({ rows: [] }),
            { status: 200, headers: { "Content-Type": "application/json" } });
        }
        return new Response("boom", { status: 500 });   // 之后一直失败
      }
      return new Response(JSON.stringify({ rows: [] }), { status: 200 });
    });
    render(<Watch />);
    fireEvent.change(await screen.findByLabelText("代码"), { target: { value: "sh600519" } });
    fireEvent.click(screen.getByText("加入"));
    // 本地合并出来的那一行
    const delBtn = await screen.findByLabelText("删除 sh600519");
    fireEvent.click(delBtn);
    // 删除成功后它必须立刻消失
    // 只断言**列表项**消失：页面上「已删除 sh600519」这句提示本身
    // 就包含该代码，拿整页 textContent 断言会误伤提示文案。
    await waitFor(() => expect(screen.queryByLabelText("删除 sh600519")).toBeNull());
    expect(screen.queryAllByText("sh600519").length).toBe(0);
  });

  test("/api/status 失败时，事件/信号数显示「—」而不是 0", async () => {
    // `status?.counts.event_log ?? 0` 在接口挂掉时显示「事件 0」——
    // 把"没取到"说成了"今天没有"。0 是一个**具体结论**，必须有数据支撑。
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.startsWith("/api/status")) return new Response("boom", { status: 500 });
      return new Response(JSON.stringify({ rows: [], as_of: null, trade_date: null }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Home market="cn_main" />);
    await waitFor(() => {
      expect(document.body.textContent).toContain("事件 —");
      expect(document.body.textContent).toContain("信号 —");
    });
    // 关键：不许出现「事件 0」
    expect(document.body.textContent).not.toContain("事件 0");
  });

  test("/api/settings 失败时给出失败提示，不是永远「加载中…」", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
      new Response("boom", { status: 500 }));
    render(<Settings />);
    await waitFor(() => {
      expect(document.body.textContent).toMatch(/设置取数失败|取数失败/);
    });
    expect(document.body.textContent).not.toContain("正在读取设置");
  });

  test("个股报价取不到时显示「—」，不许显示 (0.00%)", async () => {
    // `quote?.price?.toFixed(2)` + `chg` 兜底成 0 -> 标题显示「(0.00%)」，
    // 一个**具体的错数字**：读者会以为这票今天平盘。
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.startsWith("/api/quote/")) return new Response("boom", { status: 500 });
      return new Response(JSON.stringify({ rows: [], bars: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Stock code="sh600519" market="cn_sh" />);
    await waitFor(() => expect(document.body.textContent).toContain("sh600519"));
    expect(document.body.textContent).not.toContain("0.00%");
    expect(document.body.textContent).not.toContain("NaN");
  });

  test("个股有价格但没有昨收：显示 (—)，不许显示 (0.00%)", async () => {
    // 与上一条**不同的缺失形态**：quote 有 `price` 但缺 `prev_close`。
    // 这时走的是"价格显示、涨跌幅未知"的分支 —— 单独注入验证过：
    // 只测 `quote === null` 那条，把涨跌幅兜底成 0 也不会红。
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      if (path.startsWith("/api/quote/")) {
        return new Response(JSON.stringify({ code: "sh600519", price: 10.5 }),
          { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ rows: [], bars: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Stock code="sh600519" market="cn_sh" />);
    await waitFor(() => expect(document.body.textContent).toContain("10.50"));
    expect(document.body.textContent).toContain("(—)");
    expect(document.body.textContent).not.toContain("0.00%");
  });
});

describe("行情页：没有报价不许印成 -100% / NaN%", () => {
  // 2026-11-29 审查发现：`q.prev_close ? (q.price/q.prev_close-1)*100 : null`
  // 只判了分母。price 为 null -> 0/prev-1 = -100%；price 键缺失 -> NaN%；
  // price 为 0 -> -100%。三种都印成一个具体数字并按"跌"着绿，
  // 而同一行的价格列显示"—"，自相矛盾。
  //
  // `/api/quotes` 的行是逐字段透传，这些组合确实会返回。

  const QROW = [
    { code: "sh600519", name: "贵州茅台", price: 10, prev_close: 10 },
    { code: "sz000001", name: "平安银行", price: null, prev_close: 10 },
    { code: "sh600000", name: "浦发银行", price: 0, prev_close: 10 },
    { code: "sh601318", name: "中国平安", prev_close: 10 },      // 完全无 price
    { code: "sh600036", name: "招商银行", price: 10, prev_close: null },
  ];

  function mockByPath(map: Record<string, unknown>) {
    return vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input).split("?")[0];
      const body = map[path];
      if (body === undefined) return new Response("{}", { status: 200,
        headers: { "Content-Type": "application/json" } });
      return new Response(JSON.stringify(body), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
  }

  test("price 缺失 / 为 0 时涨跌幅显示 —，不是 -100% 或 NaN%", async () => {
    mockByPath({ "/api/quotes": { as_of: "t", rows: QROW } });
    render(<Quotes />);
    await waitFor(() => expect(document.body.textContent).toContain("sh600519"));
    const txt = document.body.textContent ?? "";
    expect(txt).not.toContain("-100.00%");
    expect(txt).not.toContain("NaN");
    expect(txt).not.toContain("Infinity");
    // 正常行仍然要算出来（别把好的也一起关掉）
    expect(txt).toContain("+0.00%");
  });

  test("自选股同样不许把缺报价印成 -100%", async () => {
    mockByPath({
      "/api/watch": { rows: [{ code: "sh600519", note: null,
                               pct_threshold: null, added_at: "" }] },
      "/api/quotes": { as_of: "t", rows: [{ code: "sh600519", name: "x",
                                            price: null, prev_close: 10 }] },
    });
    render(<Watch />);
    await waitFor(() => expect(document.body.textContent).toContain("sh600519"));
    const txt = document.body.textContent ?? "";
    expect(txt).not.toContain("-100.00%");
    expect(txt).not.toContain("NaN%");
  });
});

describe("首页状态栏：还没取到 ≠ 没有心跳", () => {
  // 2026-11-29 审查发现：`StaleBadge` 把 `staleS === null` 一律判成故障，
  // 于是首屏 `/api/status` 还在路上时先闪一条红色「jobs 无心跳」——
  // 那是一个具体结论，而事实只是"没返回"。`/api/status` 持续 500 时
  // 更糟：页面一直这么写，读者会把接口故障误读成 jobs 进程挂了。

  test("请求还没回来时只说「—」，不说「无心跳」", () => {
    // fetch 永不 resolve
    vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
    render(<Home market="cn_main" />);
    const txt = document.body.textContent ?? "";
    expect(txt).not.toContain("无心跳");
    expect(txt).toContain("jobs —");
  });

  test("后端明确说没有心跳时才说「无心跳」", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input).split("?")[0];
      const body = path === "/api/status"
        ? { services: { jobs: { stale_s: null } }, counts: {}, in_session: false,
            notify_ok: true, maintenance: false }
        : { rows: [], summary: {} };
      return new Response(JSON.stringify(body), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
    render(<Home market="cn_main" />);
    await waitFor(() => expect(document.body.textContent).toContain("jobs 无心跳"));
  });

  test("/api/status 失败时不能说成「jobs 无心跳」", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input).split("?")[0];
      if (path === "/api/status") return new Response("boom", { status: 500 });
      return new Response(JSON.stringify({ rows: [], summary: {} }), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
    render(<Home market="cn_main" />);
    await waitFor(() => expect(document.body.textContent).toContain("状态取数失败"));
    expect(document.body.textContent).not.toContain("jobs 无心跳");
  });
});

describe("自选：重复加入不该改动既有数据，404 不该留永久空洞", () => {
  // 2026-11-29 审查（codex）发现两条：
  // ① 后端 upsert 的 COALESCE 只保留 NULL，而前端总把 note="" 提交上去
  //    —— 重复加入一只已有备注的票会把备注清空。用户什么也没输。
  // ② 删除返回 404 的分支设置了 pendingDel 却没设 wantOk，于是标记
  //    永不清除；这只票若是最后一项，空列表提示会被永久压住。

  test("备注为空时不提交 note 字段", async () => {
    const calls: Array<{ url: string; body: unknown }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input).split("?")[0];
      if (init?.method === "POST") {
        calls.push({ url, body: JSON.parse(String(init.body)) });
      }
      const body = url === "/api/watch" ? { rows: [] } : { as_of: null, rows: [] };
      return new Response(JSON.stringify(body), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
    render(<Watch />);
    await waitFor(() => expect(document.body.textContent).toContain("加入"));
    fireEvent.change(screen.getByLabelText("代码"), { target: { value: "sh600519" } });
    fireEvent.click(screen.getByText("加入"));
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    expect(calls[0].body).toEqual({ code: "sh600519" });
    expect("note" in (calls[0].body as object)).toBe(false);
  });

  test("删除返回 404 后，下一次成功刷新能把该条从列表里清掉", async () => {
    let deleted = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input).split("?")[0];
      if (init?.method === "DELETE") {
        deleted = true;
        return new Response(JSON.stringify({ detail: "不在自选里" }),
          { status: 404, headers: { "Content-Type": "application/json" } });
      }
      // 删完之后服务端列表就空了
      const body = url === "/api/watch"
        ? { rows: deleted ? [] : [{ code: "sh600519", note: null,
                                   pct_threshold: null, added_at: "" }] }
        : { as_of: null, rows: [] };
      return new Response(JSON.stringify(body), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
    render(<Watch />);
    await waitFor(() => expect(document.body.textContent).toContain("sh600519"));
    fireEvent.click(screen.getByLabelText("删除 sh600519"));
    await waitFor(() => expect(document.body.textContent).toContain("不在自选里"));
    // 标记必须被清掉 —— 否则「还没有自选」这句提示永远出不来。
    // 判据用空态文案而不是"全文不含代码"：提示条里本来就有
    // 「sh600519 不在自选里」，那是该说的话。
    await waitFor(() => expect(document.body.textContent).toContain("还没有自选股"));
  });
});

describe("已有数据后的刷新失败必须说出来（不能只显示旧数据）", () => {
  // 2026-11-29 审查发现：`usePoll` 在 data 非 null 时把 state 恒定为 `ok`，
  // 而所有页面都写 `state === "error" && <ErrorNote/>` —— 于是**首次成功
  // 之后，任何刷新失败都彻底静默**：表格显示着几十分钟前的行情，
  // 没有任何标记，读者以为还在更新。
  //
  // 对盯盘工具来说，「旧数据没有任何提示」比「报错」危险得多。

  test("行情页：首次成功、之后失败 -> 显示刷新失败提示，行还在", async () => {
    let n = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      n += 1;
      if (n === 1) {
        return new Response(JSON.stringify({
          as_of: "t", rows: [{ code: "sh600519", name: "贵州茅台", price: 10, prev_close: 10 }],
        }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response("boom", { status: 500 });
    });
    vi.useFakeTimers();
    try {
      render(<Quotes />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(document.body.textContent).toContain("sh600519");
      // 推过一轮 30s 轮询，这次会 500
      await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
      const txt = document.body.textContent ?? "";
      expect(txt).toContain("刷新失败");
      expect(txt).toContain("sh600519");     // 旧数据还在，没被擦掉
    } finally {
      vi.useRealTimers();
    }
  });

  test("自选页：行情接口挂掉要提示，不能只剩一列破折号", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input).split("?")[0];
      if (path === "/api/quotes") return new Response("boom", { status: 500 });
      return new Response(JSON.stringify({
        rows: [{ code: "sh600519", note: null, pct_threshold: null, added_at: "" }],
      }), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<Watch />);
    await waitFor(() => expect(document.body.textContent).toContain("sh600519"));
    expect(document.body.textContent).toContain("行情");
  });
});

describe("可展开的行必须键盘可达", () => {
  // 2026-11-29：Pool 的因子明细行和 Sector 的板块行原先只有 onClick。
  // 不用鼠标的人（键盘、读屏、触摸辅助）完全打不开 ——
  // 而那是"为什么这只票排第一"/"这个板块有哪些成分股"的唯一入口。

  test("Pool：行有 tabIndex 与 aria-expanded，回车能展开", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input).split("?")[0];
      const body = path === "/api/pool"
        ? { trade_date: 20261030, rows: [{ trade_date: 20261030, market: "cn_main",
            code: "sh600519", rank: 1, score: 90, box_days: 30, box_high_raw: 11,
            box_low_raw: 10, close_raw: 10.5, box_vol_mean: 1, pos_in_box: 0.5,
            factors: { total: 90 } }] }
        : { rows: [], as_of: null };
      return new Response(JSON.stringify(body), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
    render(<Pool market="cn_main" />);
    await waitFor(() => expect(document.body.textContent).toContain("sh600519"));
    const row = screen.getAllByRole("button").find((el) => el.getAttribute("aria-label")?.includes("因子明细"));
    expect(row, "找不到可展开的行（没有 role=button）").toBeTruthy();
    expect(row!.getAttribute("tabindex")).toBe("0");
    expect(row!.getAttribute("aria-expanded")).toBe("false");
    fireEvent.keyDown(row!, { key: "Enter" });
    await waitFor(() => expect(row!.getAttribute("aria-expanded")).toBe("true"));
  });
});

describe("日志页：回合被截断必须说出来", () => {
  // 2026-11-30：后端有 500 条上限（空转日单日可达 17998 回合），
  // 但上一轮我只加了 `turns_truncated` 的类型声明、忘了渲染 ——
  // 于是同一屏出现「汇总说两万多个回合、列表只有 500 条」而没有任何说明，
  // 读者会把最近 500 条当成当天全部。

  test("turns_truncated=true 时显示截断说明", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/api/push-log")) {
        return new Response(JSON.stringify({ rows: [] }), { status: 200,
          headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({
        summary: { date: 20261030, events: 21460, signals: 0, turns: 21460,
                   silent: 21460, spoke: 0, errors: 0, timeouts: 0, budget_exhausted: false },
        turns: [{ ts: "2026-10-30T09:30:00+08:00", wake_kind: "heartbeat",
                  decision: "silent", why: "", level: null, tool_calls: [],
                  rounds: 1, push_seq: null, schedule_next: null,
                  context_digest: null, context_chars: null, context_truncated: false }],
        turns_truncated: true,
      }), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    render(<AgentLog />);
    await waitFor(() => expect(document.body.textContent).toContain("09:30"));
    expect(document.body.textContent).toContain("只显示最近");
  });
});

describe("涨跌停价的 -1 哨兵", () => {
  // 2026-11-30：北交所/退市整理股上，腾讯对涨跌停价返回 -1 表示"不知道"
  // （后端自己的 limit_unknown 判据就是 limit_up <= 0）。而页面原先只判
  // `up != null`，于是在标题下印出「涨停 -1.00 ｜ 跌停 -1.00」——
  // 一个具体到分的价格，而且是负的。

  const stub = (quote: Record<string, unknown>) => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      const body = url.startsWith("/api/kline/") ? { bars: [] }
        : url.startsWith("/api/pool") ? { trade_date: 20261030, rows: [] }
        : { code: "sh600519", price: 10, prev_close: 9.5, ...quote };
      return new Response(JSON.stringify(body), { status: 200,
        headers: { "Content-Type": "application/json" } });
    });
  };

  test("up/down 都是 -1 时不印涨跌停", async () => {
    stub({ code: "sh600519", market: "cn_main", price: 10, up: -1, down: -1 });
    render(<Stock code="sh600519" market="cn_main" />);
    await waitFor(() => expect(document.body.textContent).toContain("10.00"));
    expect(document.body.textContent).not.toContain("-1.00");
    expect(document.body.textContent).not.toContain("涨停");
  });

  test("只有 up 没有 down 时也不印半截句子", async () => {
    stub({ code: "sh600519", market: "cn_main", price: 10, up: 11, down: null });
    render(<Stock code="sh600519" market="cn_main" />);
    await waitFor(() => expect(document.body.textContent).toContain("10.00"));
    expect(document.body.textContent).not.toContain("跌停");
  });

  test("两个都是真价格时正常印", async () => {
    stub({ code: "sh600519", market: "cn_main", price: 10, up: 11, down: 9 });
    render(<Stock code="sh600519" market="cn_main" />);
    await waitFor(() => expect(document.body.textContent).toContain("涨停"));
    expect(document.body.textContent).toContain("11.00");
    expect(document.body.textContent).toContain("9.00");
  });
});
