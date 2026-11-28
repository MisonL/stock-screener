// @vitest-environment jsdom
import { describe, expect, test, afterEach } from "vitest";
import { currentRoute, routes } from "../routes";

/**
 * 未知路径不许被归一化成首页。
 *
 * 起因（2026-11-28）：在真实浏览器里逐页审时发现，访问 `/log`（正确路径
 * 是 `/agent-log`）会**静默渲染首页** —— 导航、行情、池子 Top 10 全在，
 * 看不出任何异常。拼错 URL 或点过期分享链接的人，会以为自己看到的就是
 * 那个页面。
 *
 * 我先在渲染层加了 `<NotFound>`，测试也写了，但**浏览器里仍显示首页**。
 * 根因在 `currentRoute()` 最后一行 `return "/"` —— 未知路径在**这一层**
 * 就已经被改写成 `/`，上层拿到的 route 永远是已知值，判据根本不可能为真。
 *
 * 这个仓库里同类事故不止一次：**归一化点在哪一层，判据就必须放在它之前，
 * 或者把归一化改掉**。所以这里的判据直接锁 `currentRoute()` 的返回值。
 */

const realLocation = window.location;

function at(path: string) {
  Object.defineProperty(window, "location", {
    configurable: true,
    value: { ...realLocation, pathname: path, search: "", href: `http://x${path}` },
  });
}

afterEach(() => {
  Object.defineProperty(window, "location", { configurable: true, value: realLocation });
});

describe("currentRoute 对未知路径", () => {
  test("已知路由照常返回", () => {
    for (const r of routes) {
      at(r);
      expect(currentRoute(), `${r} 应返回自身`).toBe(r);
    }
  });

  test("个股路径原样返回", () => {
    at("/stock/sh600519");
    expect(currentRoute()).toBe("/stock/sh600519");
  });

  test("未知路径必须**原样返回**，不许塌缩成 /", () => {
    // 这是本文件的核心断言。/log 是最容易踩的那个：它看起来像日志页。
    for (const p of ["/log", "/nonexistent", "/stockk"]) {
      at(p);
      expect(currentRoute(), `${p} 被误归一化成了首页`).toBe(p);
      expect(currentRoute()).not.toBe("/");
    }
  });

  test("已知路由的子路径归一到父路由（这是刻意的，不是缺陷）", () => {
    // `/sector/BK0475` 这类带参数的外观要落到板块页，而不是 404。
    // 与上一条的区别：**已知前缀**才归一，未知前缀必须原样保留。
    at("/pool/extra");
    expect(currentRoute()).toBe("/pool");
    at("/sector/BK0475");
    expect(currentRoute()).toBe("/sector");
  });

  test("根路径仍是 /", () => {
    at("/");
    expect(currentRoute()).toBe("/");
  });
});
