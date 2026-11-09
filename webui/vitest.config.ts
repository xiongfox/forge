import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import path from "node:path";

// 前端单测配置：jsdom 环境下跑组件 + 纯逻辑，统一用 vitest 一个 runner。
// 纯逻辑用例（lib/*.test.ts）在 §6.7 已落地，这里补齐组件 / 交互层覆盖（§6.9 缺口）。
export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: { "@": path.resolve(__dirname, "src") },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./vitest.setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    css: false,
  },
});
