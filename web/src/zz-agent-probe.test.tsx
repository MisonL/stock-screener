// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";
import { render, waitFor, cleanup } from "@testing-library/react";
import { AgentLog } from "./pages/AgentLog";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

test("probe malformed agent log numbers and timestamps", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue({
    ok: true,
    json: async () => ({
      summary: { detected: NaN, escalated: 0, spoke: 0, silent: 0, cost_cny: NaN, pricing_is_estimate: true },
      turns: [{ ts: null, decision: "silent", tool_calls: null, schedule_next: NaN }],
    }),
  } as Response);
  const host = render(<AgentLog />);
  await waitFor(() => expect(host.container.textContent).toContain("工作日志"));
  console.log("PROBE-AGENT:", JSON.stringify(host.container.textContent));
});
