import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    environment: "node",
    include: ["src/**/*.test.ts", "src/**/*.test.tsx"],
    // **`isolate: false`**（v0.2.195）：默认每个测试文件都新起一个隔离环境
    // （jsdom worker 约 5 秒），15 个文件就是 15 次。开发机常年被别的任务
    // 压到 load 200+，实测会稳定报 `Timeout waiting for worker to respond`
    // ——表现为"只跑 4 个文件、11 个 worker 错误"，而断言一条都没错。
    // 关掉隔离后 worker 复用，同一台机器上 15 个文件全部通过（90 个测试）。
    //
    // 代价：同一 worker 里多个文件共享模块状态。本项目的测试都各自
    // `cleanup()` / `vi.unstubAllGlobals()`，且没有跨文件的全局可变状态，
    // 实测顺序无关。若以后新增依赖"模块级单例必须干净"的测试，改回 `true`。
    isolate: false,
  },
});
