/** 路由表：底部导航与 `/auth` 都由它驱动（测试直接断言这份清单）。 */
export const routes = ["/", "/quotes", "/pool", "/watch", "/sector", "/signals", "/agent-log",
  "/chat", "/settings", "/auth"] as const;

export type Route = (typeof routes)[number];

/** 当前 URL → 前端路由。`popstate` 与首屏共用这一份，避免两套判断漂移。 */
export function currentRoute(): string {
  const path = window.location.pathname;
  if (path.startsWith("/stock/")) return path;
  if (path === "/auth") return "/auth";
  if (path.startsWith("/sector")) return "/sector";
  if (path.startsWith("/settings")) return "/settings";
  if (path.startsWith("/quotes")) return "/quotes";
  if (path.startsWith("/pool")) return "/pool";
  if (path.startsWith("/signals")) return "/signals";
  if (path.startsWith("/agent-log")) return "/agent-log";
  if (path.startsWith("/chat")) return "/chat";
  if (path.startsWith("/watch")) return "/watch";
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
