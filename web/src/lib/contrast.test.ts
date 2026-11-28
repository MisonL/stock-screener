import { describe, expect, test } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

/**
 * 设计令牌的对比度必须过 WCAG AA。
 *
 * 起因（2026-11-28）：在真实浏览器里审到导航当前项的对比度是 **4.48**，
 * 差 0.02 不到正文要求的 4.5 —— 这种差距肉眼看不出来，纯靠人眼审查会漏，
 * 所以把它写成一个可计算的判据。
 *
 * 判据只覆盖**设计令牌**（`:root` 里的变量），不扫组件：
 * 组件里的临时颜色改一次就该被重新审，而令牌是全站契约。
 */

const CSS = readFileSync(join(__dirname, "..", "style.css"), "utf8");

function tokens(): Record<string, string> {
  const m = CSS.match(/:root\s*\{([\s\S]*?)\}/);
  if (!m) throw new Error("找不到 :root 令牌块");
  const out: Record<string, string> = {};
  for (const line of m[1].split("\n")) {
    const kv = line.match(/^\s*(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;/);
    if (kv) out[kv[1]] = kv[2];
  }
  return out;
}

function rgb(hex: string): [number, number, number] {
  const h = hex.replace("#", "");
  const f = h.length === 3 ? h.split("").map((c) => c + c).join("") : h.slice(0, 6);
  return [0, 2, 4].map((i) => parseInt(f.slice(i, i + 2), 16)) as [number, number, number];
}

function luminance(hex: string): number {
  const [r, g, b] = rgb(hex).map((v) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function ratio(a: string, b: string): number {
  const l1 = luminance(a);
  const l2 = luminance(b);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

describe("设计令牌对比度（WCAG AA）", () => {
  const T = tokens();
  const BG = T["--bg"];
  const CARD = T["--card"];

  test("令牌齐全", () => {
    for (const k of ["--bg", "--card", "--ink", "--ink-2", "--up", "--flat", "--accent"]) {
      expect(T[k], `缺少令牌 ${k}`).toBeTruthy();
    }
  });

  test("正文色在两种背景上都过 4.5", () => {
    expect(ratio(T["--ink"], BG)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(T["--ink"], CARD)).toBeGreaterThanOrEqual(4.5);
  });

  test("次要文字色（--ink-2）过 4.5", () => {
    expect(ratio(T["--ink-2"], BG)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(T["--ink-2"], CARD)).toBeGreaterThanOrEqual(4.5);
  });

  test("小字号文本专用红 --up-text 过 4.5", () => {
    // 这个令牌就是为它存在的。`--up` 实测 4.48，不达标。
    expect(T["--up-text"]).toBeTruthy();
    expect(ratio(T["--up-text"], BG)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(T["--up-text"], CARD)).toBeGreaterThanOrEqual(4.5);
  });

  test("--up / --flat / --accent 用于图形或大字号，过 3.0 即可", () => {
    for (const k of ["--up", "--flat", "--accent"]) {
      expect(ratio(T[k], BG), `${k} 对比度不足 3.0`).toBeGreaterThanOrEqual(3.0);
    }
  });

  test("导航当前项用的是 --up-text，不是 --up", () => {
    // 判据锁在"用了哪个令牌"上，避免有人把 --up 直接拿回导航：
    // --up 本身是涨跌语义色，不该为一条 13px 文本让步。
    //
    // 必须检查**全部** `nav button.active` 规则：桌面与移动端各有一条，
    // 只匹配第一处的话，把其中一条改回 --up 测试仍会绿（注入实测过）。
    const rules = [...CSS.matchAll(/nav button\.active\s*\{([^}]*)\}/g)].map((m) => m[1]);
    expect(rules.length).toBeGreaterThanOrEqual(2);
    for (const r of rules) {
      if (/color:/.test(r)) {
        // `(?<!-)` 是必须的：`border-top-color: var(--up)` 里也含 "color:"，
        // 没有后视断言会把**正确的边框色**当成违规文本色（实测误报）。
        expect(r, "导航当前项不许用 --up（对比度 4.48 不达标）")
          .not.toMatch(/(?<!-)color:\s*var\(--up\)/);
      }
    }
    expect(rules.some((r) => /color:\s*var\(--up-text\)/.test(r))).toBe(true);
  });
});
