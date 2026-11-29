import { usePoll } from "../lib/api";
import { ErrorNote } from "../components/Status";

type SettingsBody = { strategy: Record<string, unknown>; markets: Record<string, unknown> };

export function Settings() {
  const { data, error, state } = usePoll<SettingsBody>("/api/settings", 60_000);  // D23：只读展示
  // **失败不能渲染成"加载中"**：原来把 error 丢掉，`/api/settings` 一 500 就永远转圈，
  // 用户分不清"还在加载"和"已经坏了"。
  if (!data && state === "error") return <ErrorNote error={error ?? "未知错误"} what="设置" />;
  if (!data) return <p className="muted">加载中…</p>;
  return (
    <section>
      <h2>设置（只读）</h2>
      <h3>市场开关</h3>
      <pre>{JSON.stringify(data.markets, null, 2)}</pre>
      <h3>策略阈值</h3>
      <pre>{JSON.stringify(data.strategy, null, 2)}</pre>
      <p className="muted">阈值改 config/*.yaml 后重启 jobs 生效；页面不提供写入。</p>
    </section>
  );
}
