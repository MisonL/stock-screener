import { useState } from "react";
import { postJson } from "../lib/api";

type Answer = {
  session_id: number;
  text: string;
  as_of: string | null;
  market: string;
  fallback: boolean;
  grounded: { ungrounded: boolean; failed: boolean };
};

type Line = { role: "user" | "assistant"; text: string; answer?: Answer };

/**
 * AI 对话（§7.4 / §7.5.3）。
 *
 * 三条界面规则都是有原因的：
 * - **未溯源段落灰显**：每个数字都必须能追到本轮工具返回，追不到的那句要肉眼可辨；
 * - **降级要显式**：`fallback=true` 时首行是「AI 暂时不可用」，不能和正常回答长得一样；
 * - **`as_of` 与市场要露出来**：用户得知道看的是哪一刻、哪个市场的数据。
 */
export function Chat({ market }: { market: string }) {
  const [sessionId, setSessionId] = useState<number | null>(null);
  const [lines, setLines] = useState<Line[]>([]);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function send() {
    const question = text.trim();
    if (!question || busy) return;
    setBusy(true);
    setError(null);
    setLines((prev) => [...prev, { role: "user", text: question }]);
    setText("");
    try {
      const answer = await postJson<Answer>("/api/chat", {
        session_id: sessionId,
        text: question,
        market,
      });
      setSessionId(answer.session_id);
      setLines((prev) => [...prev, { role: "assistant", text: answer.text, answer }]);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section>
      <h2>对话</h2>
      <ul className="list">
        {lines.map((l, i) => (
          <li key={i} className={l.role === "assistant" ? "chat-a" : "chat-q"}>
            <div /* **`ungrounded` 也要灰显**（2026-11-29）：`llm/grounding.py` 的两个标志
               分工不同 —— `ungrounded` = 有数字没出处（模型直接吐了一个数），
               `failed` = 有对不上的（重写一次后仍有）。原先只看 `failed`，
               于是"模型编了一个没有出处的数字"这种最需要提醒的情况，
               气泡和正常回答长得一模一样，用户会把编造的数字当成已校验。
               `failed` 是更严重的那一档，两者都该降级显示。 */
            className={(l.answer?.grounded.failed || l.answer?.grounded.ungrounded)
              ? "chat-ungrounded" : undefined}>
              {l.text}
            </div>
            {l.answer && (
              <div className="muted">
                {l.answer.fallback ? "已降级为直接查询 · " : ""}
                {l.answer.market}
                {l.answer.as_of ? ` · 数据 ${l.answer.as_of.slice(11, 19)}` : ""}
                {/* 文案不许声称"单独标注"（2026-11-29）：服务端只给出
                    `failed` / `ungrounded` 两个整体标志，不标记具体数字，
                    前端也不做解析。能说的只有"这段里的数字有问题"。 */}
                {l.answer.grounded.failed
                  ? " · 部分数字未通过校验（整段已灰显，未逐项标注）"
                  : ""}
              </div>
            )}
          </li>
        ))}
        {lines.length === 0 && <li className="muted">问点什么，比如「600519 现在什么情况」。</li>}
      </ul>
      {error && <p style={{ color: "var(--bad-ink)" }}>{error}</p>}
      <div style={{ display: "flex", gap: 8 }}>
        <input
          aria-label="问题"
          value={text}
          onChange={(e) => setText(e.target.value)}
          // **输入法组合中的回车不是发送**（2026-11-29）：中文输入法用回车
          // 确认候选词时 keydown 同样是 Enter，`e.isComposing` 为真。
          // 原先直接 send() —— 用户打"sh"按回车确认候选词，就把半截拼音
          // 当问题发出去了，输入框同时被清空。对中文用户这是常态不是边界。
          onKeyDown={(e) => {
            if (e.key !== "Enter") return;
            // `nativeEvent.isComposing` 兼容 React 合成事件；
            // 老浏览器没有该属性时按"不是组合中"处理。
            const composing = e.nativeEvent?.isComposing ?? false;
            if (composing) return;
            void send();
          }}
          placeholder="600519 现在什么情况"
          style={{ flex: 1 }}
        />
        <button onClick={send} disabled={busy}>
          {busy ? "思考中…" : "发送"}
        </button>
      </div>
    </section>
  );
}
