import { StrictMode, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";
import { MARKETS, MARKET_LABEL, marketForRoute, marketFromCode, resolveMarket, setMarket, type Market } from "./lib/market";
import { NAV, currentRoute } from "./routes";
import { Home } from "./pages/Home";
import { Quotes } from "./pages/Quotes";
import { Sector } from "./pages/Sector";
import { Settings } from "./pages/Settings";
import { Stock } from "./pages/Stock";
import { Pool } from "./pages/Pool";
import { Watch } from "./pages/Watch";
import { Signals } from "./pages/Signals";
import { AgentLog } from "./pages/AgentLog";
import { Chat } from "./pages/Chat";
import { useSyncExternalStore } from "react";
import { usePoll, isUnauthorized, subscribeAuth } from "./lib/api";
import { IndexBar, type QuoteRow } from "./components/IndexBar";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { NotFound } from "./components/Status";

const stockCodeOf = (route: string) => route.startsWith("/stock/") ? route.slice("/stock/".length) : null;

/** 会话失效时的顶部提示：**只提示、不自动跳转**。 */
function AuthBanner() {
  // 后端 `/auth` 只接受本机访问或一次性 token，直接跳过去只会拿到 403，
  // 所以这里给一句能照做的话，而不是把用户甩到一个打不开的页面。
  const lost = useSyncExternalStore(subscribeAuth, isUnauthorized, isUnauthorized);
  if (!lost) return null;
  return (
    <div className="auth-banner" role="alert">
      会话已失效。旧链接是一次性的、已经用掉，刷新本页也没用——
      请在服务器本机执行 <code>curl -X POST http://127.0.0.1:5000/api/auth/start</code> 取一条新链接再打开。
    </div>
  );
}

/**
 * 已知的顶层路由。**必须与下面渲染分支保持一致** ——
 * 加页面时忘了往这里加，那个页面会显示「不存在」（一眼能发现）；
 * 反过来（这里列了但没渲染）则会是错误页里一片空白，同样是可见的错。
 * 两边都不可能静默出错，这是有意选的失效方向。
 */
const KNOWN_ROUTES = [
  "/", "/quotes", "/pool", "/watch", "/sector", "/signals",
  "/agent-log", "/chat", "/settings",
];

// 个股路径必须带**非空代码段**（2026-11-29）：`/stock/`（空 code）和
// `/stock/sh600519/`（多一层）都会被 Stock 拼成 404 的 API 地址，
// 用户看到的是"报价 —、K 线加载失败（不是前端路由）"的残页，
// 而不是"这个页面不存在"。这里与 routes.ts 用同一条正则，别让它漂。
const isKnownRoute = (route: string) =>
  KNOWN_ROUTES.includes(route) || /^\/stock\/[A-Za-z0-9]+$/.test(route);

export function App() {
  const [route, setRoute] = useState<string>(() => currentRoute());
  const navRef = useRef<HTMLElement | null>(null);
  // 当前页滚进导航视野（2026-11-29）：窄屏下导航条横向可滚，
  // 但激活项可能在屏幕外——用户看不到自己在哪一页。
  useEffect(() => {
    const el = navRef.current?.querySelector<HTMLElement>("button.active");
    // `?.` 调方法也要判存在：jsdom 里没有 `scrollIntoView`，
    // 直接调会让所有渲染 App 的测试抛 TypeError（实测 3 条当场红）。
    if (typeof el?.scrollIntoView === "function") {
      el.scrollIntoView({ block: "nearest", inline: "center" });
    }
  }, [route]);
  const [market, setCurrent] = useState<Market>(() =>
    // 首屏就走同一份「?m= > storage > 默认」；个股页额外用代码推断市场（§8.1）
    marketForRoute(currentRoute(), new URL(window.location.href), window.localStorage),
  );

  // 路由切换的两条入口（点击导航 pushState、浏览器前进后退 popstate）共用这一份，
  // 否则从个股页点导航离开时，个股按代码推断出来的市场会被带到别的页面（P2-E）
  const applyRoute = (next: string) => {
    setRoute(next);
    if (!next.startsWith("/stock/")) {
      // 离开个股页时回到用户自己的全局市场，不把个股市场带走
      setCurrent(resolveMarket(new URL(window.location.href), window.localStorage, next));
    }
  };

  useEffect(() => {
    // 浏览器前进/后退只改 URL，不会触发 React 重渲染——必须自己听 popstate
    const onPop = () => applyRoute(currentRoute());
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  // 个股页跟随个股自己的市场，不跟切换器：切到港股后翻 A 股仍按 A 股规则显示
  const shownMarket = marketFromCode(stockCodeOf(route)) ?? market;

  // 指数栏按**当前市场**选指数（`IndexBar` 内部决定）；这里不请求 `?market=`
  // —— 指数在快照里的市场分类是「指数」，带上市场参数反而会被筛掉。
  // 指数栏也要把失败**说出来**（2026-11-28）：原先只取 `data`，
  // `/api/quotes` 挂掉时指数栏静默变空，读者以为"这个市场没有指数"。
  const { data: quotes, error: quotesErr } = usePoll<{ rows: QuoteRow[] }>("/api/quotes", 30_000);
  // **只列真正启用的市场**（2026-11-30）：`MARKETS` 是硬编码的六个，而
  // `config/markets.yaml` 里 cn_bse/hk/us 都是 `false`。于是下拉里躺着
  // 三个选中后必定空白的市场 —— 而空态还会说「选股任务可能还没跑」，
  // 把一个**配置上就没开**的市场说成"可能还没跑"，等于让用户去等一个
  // 永远不会来的东西。
  // `/api/status` 本来就带着 markets.yaml 的内容，直接用它。
  const { data: status } = usePoll<{ markets?: Record<string, unknown> }>("/api/status", 300_000);
  const markets = useMemo<Market[]>(() => {
    const raw = status?.markets;
    if (!raw || typeof raw !== "object") return MARKETS;   // 还没取到/形状不对：保持原样，不要突然少几项
    const on = MARKETS.filter((m) => raw[m] === true);
    return on.length > 0 ? on : MARKETS;                   // 全关是异常配置，别把下拉清空
  }, [status]);

  const choose = (m: Market) => {
    setCurrent(m);
    const url = setMarket(m, new URL(window.location.href));
    window.history.replaceState(null, "", url.pathname + url.search);
  };

  const go = (path: string) => {
    window.history.pushState(null, "", path);
    applyRoute(path);                 // 与 popstate 同一份逻辑：市场必须一起重新解析
  };

  return (
    <>
      <header>
        <h1>选股盯盘</h1>
        <label>
          市场{" "}
          <select value={shownMarket} onChange={(e) => choose(e.target.value as Market)}>
            {markets.map((m) => <option key={m} value={m}>{MARKET_LABEL[m]}</option>)}
          </select>
        </label>
      </header>

      <IndexBar rows={quotes?.rows ?? []} market={shownMarket} error={quotesErr} />

      <main>
        {/* 用当前路由做 key：切页时边界自动重置，上一页的错误不会留在下一页 */}
        <AuthBanner />
        <ErrorBoundary key={route}>
        {route === "/" && <Home market={shownMarket} />}
        {route === "/quotes" && <Quotes />}
        {route === "/pool" && <Pool market={shownMarket} />}
        {route === "/watch" && <Watch />}
        {route === "/sector" && <Sector />}
        {route === "/signals" && <Signals market={shownMarket} />}
        {route === "/agent-log" && <AgentLog />}
        {route === "/chat" && <Chat market={shownMarket} />}
        {route === "/settings" && <Settings />}
        {route.startsWith("/stock/") && (
          <Stock code={route.slice("/stock/".length)} market={shownMarket} />
        )}
        {/* 未知路由不能静默落到首页（2026-11-28）：那会让拼错 URL 的人
            以为自己看到的就是那个页面。 */}
        {!isKnownRoute(route) && <NotFound path={route} />}
        </ErrorBoundary>
      </main>

      {/* `overflow-x: auto` 只保证"能滚到"，不保证"当前页在视野里"：
          390px 下第 4 项之后就在屏幕外，用户点进去看到的是自己没选中的
          那几个。路由变化时把激活项滚进来（不改变页面滚动位置 ——
          `block: "nearest"` + `inline: "center"`）。 */}
      <nav ref={navRef}>
        {NAV.map((item) => (
          <button key={item.path} onClick={() => go(item.path)}
                  className={route === item.path ? "active" : ""}>
            {item.label}
          </button>
        ))}
      </nav>
    </>
  );
}

// 测试会 import { App }：没有 #root 时不要 createRoot(null) 炸掉
const rootEl = document.getElementById("root");
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode><App /></StrictMode>,
  );
}
