/** 路由表：底部导航与 `/auth` 都由它驱动（测试直接断言这份清单）。 */
export const routes = ["/", "/quotes", "/pool", "/watch", "/sector", "/signals", "/agent-log",
  "/chat", "/settings", "/auth"] as const;

export type Route = (typeof routes)[number];

/** 当前 URL → 前端路由。`popstate` 与首屏共用这一份，避免两套判断漂移。 */
export function currentRoute(): string {
  const path = window.location.pathname;
  // **前缀必须落在路径段边界上**（2026-11-29，审查发现）。
  //
  // 原先直接 `path.startsWith("/pool")`，于是任何"以已知路由名开头"的
  // 未知路径都被改写成那个路由：`/poolish`→`/pool`、`/settings2`→`/settings`、
  // `/agent-logs`→`/agent-log`、`/chatty`→`/chat`。
  // 表现与刚修过的"`/log` 静默显示首页"一模一样 —— 拼错或过期的 URL
  // 渲染成另一个页面，而 `isKnownRoute` 已为真，NotFound 永远不触发。
  // 判据与后端 `_server_prefixes` 的写法保持一致：等值，或后面紧跟 "/"。
  const at = (base: string) => path === base || path.startsWith(base + "/");

  // `/stock/{code}` 还要校验代码段非空且不含额外层级：
  // `/stock/` 会得到空 code、`/stock/sh600519/` 会拼出 `/api/quote/sh600519/`，
  // 后端对 `/api/*` 一律不回落（返回 404「不是前端路由」），用户看到的是
  // 一张"报价 —、K 线加载失败"的残页，而不是"这个页面不存在"。
  if (path.startsWith("/stock/")) {
    const code = path.slice("/stock/".length);
    if (/^[A-Za-z0-9]+$/.test(code)) return path;
    return path;                       // 交给 NotFound（isKnownRoute 会判假）
  }
  if (path === "/auth") return "/auth";
  for (const base of ["/sector", "/settings", "/quotes", "/pool",
                      "/signals", "/agent-log", "/chat", "/watch"]) {
    if (at(base)) return base;
  }
  // 未知路径**原样返回**，交给上层渲染「页面不存在」。
  //
  // 原先这里写的是 `return "/"` —— 未知路径在**这一层**就被归一化成了首页。
  // 后果：在渲染层加多少 `NotFound` 判断都无效，因为上层拿到的 route
  // 永远是已知值（实测确认：`/log` 加载的是新构建产物，`isKnownRoute`
  // 依然为真）。这类"判断写在错误的层"是本轮反复出现的同一个坑 ——
  // 归一化点在哪一层，判据就必须放在它**之前**或把它改掉。
  return path === "" ? "/" : path;
}

export const NAV: { path: Route; label: string }[] = [
  { path: "/", label: "首页" },
  { path: "/quotes", label: "行情" },
  { path: "/pool", label: "观察池" },
  { path: "/watch", label: "自选" },
  { path: "/sector", label: "板块" },
  { path: "/signals", label: "信号" },
  { path: "/agent-log", label: "日志" },
  { path: "/chat", label: "对话" },
  { path: "/settings", label: "设置" },
];
