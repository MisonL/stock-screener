// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { ErrorBoundary } from "./ErrorBoundary";
import { ErrorNote, Loading, NotFound, emptyHint } from "./Status";

/**
 * 这几个组件是所有页面共用的"状态展示"，之前**一个测试都没有**。
 *
 * 它们的判据很窄但很关键：**该说的必须说，不该说的一个字都不能说**。
 * 比如 `emptyHint` 在"加载中/已失败"时必须返回 null —— 一旦它返回了
 * 空态文案，读者就会把"还没拉到"读成"确实没有"。
 */

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe("emptyHint：不该说空的时候一个字都不说", () => {
  test("loading / error 时必须返回 null", () => {
    expect(emptyHint("loading", "今天还没有池子")).toBeNull();
    expect(emptyHint("error", "今天还没有池子")).toBeNull();
  });

  test("ok 时才返回空态文案", () => {
    const el = emptyHint("ok", "今天还没有池子");
    expect(el).not.toBeNull();
    render(<>{el}</>);
    expect(screen.getByText("今天还没有池子")).toBeTruthy();
  });
});

describe("ErrorNote / Loading", () => {
  test("ErrorNote 把具体接口与错误原文都显示出来", () => {
    render(<ErrorNote error="HTTP 500 boom" what="自选股" />);
    expect(document.body.textContent).toContain("自选股取数失败");
    expect(document.body.textContent).toContain("HTTP 500 boom");
    // role=alert：屏幕阅读器会立刻播报，而不是等用户巡读到
    expect(screen.getByRole("alert")).toBeTruthy();
  });

  test("Loading 是 live region（视障用户不会对着一片空白猜）", () => {
    render(<Loading label="正在拉取…" />);
    const el = screen.getByRole("status");
    expect(el.getAttribute("aria-live")).toBe("polite");
    expect(el.textContent).toContain("正在拉取…");
  });
});

describe("NotFound：把用户输错的路径原样说出来", () => {
  test("显示路径本身（不自动跳回首页，否则读者不知道自己错了）", () => {
    render(<NotFound path="/log" />);
    expect(document.body.textContent).toContain("/log");
    expect(document.body.textContent).toContain("这个页面不存在");
    // 给出正确路径，否则读者只能猜
    expect(document.body.textContent).toContain("/agent-log");
  });
});

describe("ErrorBoundary：只毁这一页，不毁整站", () => {
  test("子组件抛错时显示错误并保留其它内容", () => {
    const Boom = () => { throw new Error("字段对不上"); };
    vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <div>
        <nav>导航还在</nav>
        <ErrorBoundary><Boom /></ErrorBoundary>
      </div>,
    );
    expect(document.body.textContent).toContain("这一页渲染失败了");
    expect(document.body.textContent).toContain("字段对不上");
    // 关键：同层的其它内容没有被卸载
    expect(document.body.textContent).toContain("导航还在");
  });

  test("没有错误时原样渲染子组件", () => {
    render(<ErrorBoundary><p>正常内容</p></ErrorBoundary>);
    expect(screen.getByText("正常内容")).toBeTruthy();
    expect(document.body.textContent).not.toContain("渲染失败");
  });
});
