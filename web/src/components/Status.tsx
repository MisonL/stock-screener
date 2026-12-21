import type { PollState } from "../lib/api";

/**
 * 首屏加载中的占位。
 *
 * `role="status"` + `aria-live="polite"`：屏幕阅读器会播报「加载中」，
 * 而不是让视障用户对着一片空白猜页面是不是坏了。
 */
export function Loading({ label = "加载中…" }: { label?: string }) {
  return (
    <p className="loading" role="status" aria-live="polite">
      <span className="spinner" aria-hidden="true" />
      {label}
    </p>
  );
}

/** 错误提示。给出**具体是哪个接口、什么错**，不要只说「出错了」。 */
export function ErrorNote({ error, what }: { error: string; what?: string }) {
  return (
    <div className="errbox" role="alert">
      <strong>{what ? `${what}取数失败` : "取数失败"}</strong>
      <code>{error}</code>
      <span className="muted">（页面会自动重试；持续失败请查看「设置」里的服务状态）</span>
    </div>
  );
}

/**
 * 「列表空着」的两种情况必须分开渲染。
 *
 * 返回 `null` 表示**现在不该渲染空态**（还在加载、或已经报错）；
 * 调用方拿到 `null` 就什么都别画，把位置留给 `<Loading />` / `<ErrorNote />`。
 */
export function emptyHint(state: PollState, text: string) {
  if (state !== "ok") return null;
  return <li className="muted empty">{text}</li>;
}

/**
 * 路由不存在时的提示（2026-11-28 加）。
 *
 * 起因：在真实浏览器里逐页审时发现，访问 `/log`（正确路径是 `/agent-log`）
 * 会**静默渲染首页**——导航、行情、池子 Top 10 全在，看不出任何异常。
 * 拼错 URL 或者点了一个过期的分享链接，读者会以为自己看到的就是那个页面。
 *
 * 这与这一轮修的一整批缺陷同因：**「不存在」被呈现成「存在」**。
 * 空态能让人得出"这里没有"的结论，静默顶替首页连这个结论都给不了。
 *
 * 特意不自动跳回首页：那样读者只会看到地址栏变了一下，仍然不知道
 * 自己输错了。把**他输的路径原样显示出来**，才能自己发现拼写问题。
 */
export function NotFound({ path }: { path: string }) {
  return (
    <div className="errbox" role="alert">
      <strong>这个页面不存在</strong>
      <code>{path}</code>
      <span className="muted">
        下面是现有页面；也可能是链接过期了。
      </span>
      <span className="muted">
        <a href="/">回到首页</a>
        {" ｜ 日志页是 "}
        <a href="/agent-log">/agent-log</a>
      </span>
    </div>
  );
}

/**
 * 「显示的是旧数据」提示（2026-11-29）。
 *
 * 与 `ErrorNote` 是两种情况，不能混用：
 *   · `ErrorNote`   —— 压根没取到，页面是空的
 *   · `StaleNote`   —— 有数据，但**最近一次刷新失败了**，表格里是旧的
 *
 * 原先只有前者。`usePoll` 在 data 非 null 时把 state 恒定为 `ok`，
 * 而所有页面都写 `state === "error" && <ErrorNote/>` —— 于是**首次成功
 * 之后，任何刷新失败都彻底静默**：表格显示着几十分钟前的行情，
 * 没有任何标记，读者以为还在更新。对盯盘工具来说，
 * 「旧数据没有任何提示」比「报错」危险得多。
 */
export function StaleNote({ error, what }: { error: string; what?: string }) {
  return (
    <p className="staleline" role="status" aria-live="polite">
      {what ? `${what}刷新失败` : "刷新失败"}，下面是上次成功取到的数据
      <span className="muted">（{error}）</span>
    </p>
  );
}
