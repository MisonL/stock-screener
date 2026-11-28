import { usePoll } from "../lib/api";
import { ErrorNote, Loading } from "../components/Status";

type SettingsBody = { strategy: Record<string, unknown>; markets: Record<string, unknown> };

export function Settings() {
  // 原先 `if (!data) return "加载中…"` —— 接口失败时**永远**停在这句话上
  // （2026-11-28 修）。这与 AgentLog 推送列表、自选股列表是同一个病：
  // 失败被渲染成"还在加载"，读者会一直等一个不会来的结果。
  const { data, error } = usePoll<SettingsBody>("/api/settings", 60_000);   // D23：只读展示
  if (error && !data) return <ErrorNote error={error} what="设置" />;
  if (!data) return <Loading label="正在读取设置…" />;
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
