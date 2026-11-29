import { readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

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

const SRC = join(dirname(fileURLToPath(import.meta.url)), "..");
const CSS = readFileSync(join(__dirname, "..", "style.css"), "utf8");

function parseTokens(block: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const line of block.split("\n")) {
    const kv = line.match(/^\s*(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;/);
    if (kv) out[kv[1]] = kv[2];
  }
  return out;
}

/** 亮色令牌（`:root` 的第一块）。 */
function tokens(): Record<string, string> {
  const m = CSS.match(/:root\s*\{([\s\S]*?)\}/);
  if (!m) throw new Error("找不到 :root 令牌块");
  return parseTokens(m[1]);
}

/** 深色令牌（`@media (prefers-color-scheme: dark)` 里的 `:root`）。 */
function darkTokens(): Record<string, string> {
  const m = CSS.match(/@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([\s\S]*?)\}\s*\}/);
  if (!m) throw new Error("找不到深色令牌块");
  return parseTokens(m[1]);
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

  test("深色令牌齐全（缺一个就会露出一块白斑）", () => {
    const D = darkTokens();
    const required = [
      "--bg", "--card", "--line", "--line-strong", "--ink", "--ink-2", "--flat",
      "--up", "--up-text", "--down", "--accent", "--accent-soft", "--accent-strong",
      "--accent-border", "--hover", "--badge-bg", "--badge-ink",
      "--ok-bg", "--ok-ink", "--bad-bg", "--bad-ink", "--err-code", "--row-discounted",
    ];
    const missing = required.filter((k) => !D[k]);
    expect(missing, `深色缺少令牌：${missing.join(", ")}`).toEqual([]);
  });

  test("深色正文与次要文字都过 4.5", () => {
    const D = darkTokens();
    expect(ratio(D["--ink"], D["--bg"])).toBeGreaterThanOrEqual(4.5);
    expect(ratio(D["--ink"], D["--card"])).toBeGreaterThanOrEqual(4.5);
    expect(ratio(D["--ink-2"], D["--bg"])).toBeGreaterThanOrEqual(4.5);
    expect(ratio(D["--ink-2"], D["--card"])).toBeGreaterThanOrEqual(4.5);
  });

  test("深色小字号红色过 4.5", () => {
    const D = darkTokens();
    expect(ratio(D["--up-text"], D["--bg"])).toBeGreaterThanOrEqual(4.5);
    expect(ratio(D["--up-text"], D["--card"])).toBeGreaterThanOrEqual(4.5);
  });

  test("深色徽章的前景/背景都要过 4.5", () => {
    const D = darkTokens();
    // 徽章是自成一体的色块：底和字必须互相成立，不能只跟 --bg 比
    expect(ratio(D["--badge-ink"], D["--badge-bg"])).toBeGreaterThanOrEqual(4.5);
    expect(ratio(D["--ok-ink"], D["--ok-bg"])).toBeGreaterThanOrEqual(4.5);
    expect(ratio(D["--bad-ink"], D["--bad-bg"])).toBeGreaterThanOrEqual(4.5);
  });

  test("深色语义色过 3.0（用于图形或大字号）", () => {
    const D = darkTokens();
    for (const k of ["--up", "--down", "--accent", "--flat"]) {
      expect(ratio(D[k], D["--bg"]), `${k} 在深色背景下对比度不足`).toBeGreaterThanOrEqual(3.0);
    }
  });

  test("组件里不许留字面色值（否则深色会露白斑）", () => {
    // 判据：去掉注释与**令牌定义行**之后，不该再有 `#hex`。
    //
    // 一开始用"把 `:root {}` 和 `@media {}` 整块删掉"来扫，结果误报：
    // 非贪婪块匹配跨不过嵌套的 `}`，令牌行和注释里的色值被当成组件色值。
    // 按行过滤更准确，也不会因为块结构变化而失效。
    const noComments = CSS.replace(/\/\*[\s\S]*?\*\//g, "");
    const componentOnly = noComments
      .split("\n")
      .filter((line) => !/^\s*--[a-z0-9-]+\s*:/.test(line))   // 令牌定义行
      .join("\n");
    const hits = [...componentOnly.matchAll(/#[0-9a-fA-F]{3,8}\b/g)].map((m) => m[0]);
    expect(hits, `组件里还有字面色值，深色模式会露白斑：${hits.join(", ")}`).toEqual([]);
  });

  test("令牌不许自引用（var(--x) 里不能再写 --x）", () => {
    // 2026-11-29 真实回归：批量把 `#f6f8fa` 换成 `var(--hover)` 时，
    // 令牌定义行 `--hover: #f6f8fa` 也被换成 `--hover: var(--hover)`，
    // 变成循环依赖 -> 按规范该自定义属性 guaranteed-invalid ->
    // 亮色模式下所有 `background: var(--hover)` 静默失效（按钮 hover 时
    // 底色整块消失）。深色块另有定义所以深色正常，**两套主题行为不一致，
    // 而 CSS 文本看着完全合理**。只有算 computed 值才暴露。
    //
    // 这条守卫只扫文本，代价极低，能挡住同类误替换。
    const scan = (block: string, name: string) => {
      const selfRefs: string[] = [];
      for (const m of block.matchAll(/^\s*(--[a-z0-9-]+)\s*:\s*([^;]+);/gm)) {
        const key = m[1];
        if (new RegExp(`var\\(\\s*${key}\\s*\\)`).test(m[2])) selfRefs.push(key);
      }
      expect(selfRefs, `${name} 有自引用令牌（会静默失效）：${selfRefs.join(", ")}`).toEqual([]);
    };
    const lightBlock = CSS.match(/:root\s*\{([\s\S]*?)\n\}/);
    expect(lightBlock, "找不到 :root").not.toBeNull();
    scan(lightBlock![1], "亮色");
    const darkBlock = CSS.match(/@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([\s\S]*?)\n\s*\}/);
    expect(darkBlock, "找不到深色块").not.toBeNull();
    scan(darkBlock![1], "深色");
  });

  test("不许引用未定义的令牌（var(--x) 里 --x 必须存在）", () => {
    // 2026-11-29 审查发现 `Chat.tsx` 用了 `var(--bad)`，而 CSS 里只有
    // `--bad-bg` / `--bad-ink`。未定义 + 无 fallback 的 var() 会让该声明
    // invalid-at-computed-value，颜色回落到继承值 —— 视觉上与正文一模一样，
    // 错误提示看起来不像错误。CSS 本身完全合法，只有算 computed 才暴露。
    const defs = new Set(
      [...CSS.matchAll(/^\s*(--[a-z0-9-]+)\s*:/gm)].map((m) => m[1]),
    );
    // **必须连 TSX 一起扫**（第一版只扫 CSS，注入 `var(--bad)` 时没红）：
    // 未定义令牌的用法恰恰都在 JSX 的 inline style 里（`Chat.tsx`）。
    const files: string[] = [];
    const walk = (dir: string) => {
      for (const e of readdirSync(dir, { withFileTypes: true })) {
        const full = join(dir, e.name);
        if (e.isDirectory()) { if (e.name !== "node_modules") walk(full); }
        else if (/\.tsx?$/.test(e.name) && !/\.test\.tsx?$/.test(e.name)) files.push(full);
      }
    };
    walk(SRC);
    const missing: string[] = [];
    for (const f of files) {
      // 去掉注释再扫：`colors.ts` 的说明里写着 `var(--x)` 作示例，
      // 不去注释会误报（第一版就是这么红的）。
      const text = readFileSync(f, "utf8")
        .replace(/\/\*[\s\S]*?\*\//g, "")
        .replace(/^\s*\/\/.*$/gm, "");
      for (const m of text.matchAll(/var\(\s*(--[a-z0-9-]+)\s*\)/g)) {
        if (!defs.has(m[1])) missing.push(`${m[1]} @ ${f.split("/src/")[1]}`);
      }
    }
    for (const m of CSS.matchAll(/var\(\s*(--[a-z0-9-]+)\s*\)/g)) {
      if (!defs.has(m[1])) missing.push(`${m[1]} @ style.css`);
    }
    expect([...new Set(missing)], `引用了未定义的令牌：${missing.join(", ")}`).toEqual([]);

    // **反过来也要扫**：TSX 里不许出现字面色值（2026-11-29）。
    // K 线的 SVG 属性写死了 `#666`/`#999`/`#ccc`：深色下 #666 压在
    // #161b22 上只有 3.3，而那是一个**读数**（箱体上下沿的数值）。
    // 这些不会走 CSS 令牌，只有扫源码才拦得住。
    const hexOffenders: string[] = [];
    for (const f of files) {
      const text = readFileSync(f, "utf8")
        .replace(/\/\*[\s\S]*?\*\//g, "")
        .replace(/^\s*\/\/.*$/gm, "");
      for (const m of text.matchAll(/(?:stroke|fill|color|background)\s*[:=]\s*"?#[0-9a-fA-F]{3,8}/g)) {
        hexOffenders.push(`${m[0]} @ ${f.split("/src/")[1]}`);
      }
    }
    expect(hexOffenders, `TSX 里有字面色值（不会跟随主题）：${hexOffenders.join(", ")}`)
      .toEqual([]);
  });

  test("错误/降级类必须有样式（否则失败与正常长得一样）", () => {
    // `className="bad"`（4 处错误提示）与 `chat-ungrounded`（声称"已灰显"）
    // 曾经在 CSS 里完全没有对应规则 —— 元素拿到的是继承的正文色。
    for (const cls of [".bad", ".chat-ungrounded"]) {
      expect(CSS.includes(cls + " {"), `CSS 里没有 ${cls} 的规则`).toBe(true);
    }
  });

  test("注释不许粘在选择器后面（会把选择器变成后代选择器）", () => {
    // 2026-11-29：`nav /* 注释 */\ntr.discounted` 解析成
    // `nav tr.discounted` —— 而真正用到它的 `<tr>` 没有 nav 祖先，
    // 折半底色从来没生效过。
    const offenders: string[] = [];
    CSS.split("\n").forEach((ln) => {
      const m = /^([a-zA-Z][^{}]*?)\s*\/\*/.exec(ln);
      if (m && !ln.trim().startsWith("/*")) offenders.push(ln.trim());
    });
    expect(offenders, `选择器后面粘了注释：${offenders.join(" | ")}`).toEqual([]);
  });

  test("亮色下所有徽章文字都要过 4.5（含 logbadge）", () => {
    // 2026-11-29：`.badge.logbadge-ok` 用 `--down` 当文字色压在 `--ok-bg` 上
    // = 4.42，`.logbadge-bad` 用 `--up` 压在 `--bad-bg` 上 = 4.05。
    // 徽章是 12px 文本，判据 4.5。深色反而没事（6.25 / 5.05），
    // 所以只有亮色翻车 —— 而原先的深色徽章守卫只查深色。
    const t = tokens();
    const pairs: Array<[string, string]> = [
      ["--ok-ink", "--ok-bg"],
      ["--bad-ink", "--bad-bg"],
      ["--badge-ink", "--badge-bg"],
    ];
    for (const [fg, bg] of pairs) {
      const r = ratio(t[fg], t[bg]);
      expect(r, `亮色 ${fg} on ${bg} = ${r.toFixed(2)}，低于 4.5`).toBeGreaterThanOrEqual(4.5);
    }
    // 规则本身不许再拿语义色当徽章文字色
    for (const cls of [".badge.logbadge-ok", ".badge.logbadge-bad"]) {
      const line = CSS.split("\n").find((l) => l.startsWith(cls + " "));
      expect(line, `找不到 ${cls} 的规则`).toBeTruthy();
      expect(line!, `${cls} 又用上涨跌语义色（对比度不够）`).not.toMatch(/color:\s*var\(--(up|down)\)/);
    }
  });
});
