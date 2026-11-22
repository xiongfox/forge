import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";

// forge 后端默认 8011；这里把 /api 代理过去，前端无需关心跨域。
// 构建产物可由后端同源托管（/、/board、/assets；容器部署走独立 nginx），开发态仍走本端口 5173。
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { "@": path.resolve(__dirname, "src") },
  },
  server: {
    host: "0.0.0.0",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8011",
        changeOrigin: true,
      },
    },
  },
  // pdfjs 在 vite 下需要排除其 worker 的优化
  optimizeDeps: {
    exclude: ["pdfjs-dist"],
  },
  build: {
    // 不再用 3500 把 3.2MB 的 mermaid 单块「藏」起来：图表/文档解析已改为按需动态 import，
    // 恢复 600kB 阈值让业务代码膨胀重新可见（index 实际约 370kB，旧注释的 ~200kB 已漂移）。
    chunkSizeWarningLimit: 600,
    // 拆分 vendor：把体积大户（mermaid / pdfjs / react / markdown 等）各自独立成块，
    // 既避免单 chunk 过大触发告警，也利于浏览器按依赖粒度缓存。
    rollupOptions: {
      output: {
        manualChunks(id: string) {
          if (!id.includes("node_modules")) return;
          // 关键：不再手动把 mermaid / pdfjs 及其 katex/d3/dagre 依赖分组，也不再用
          // 「兜底 vendor」吸走它们。manualChunks 会把「只被动态 import 引用」的模块和
          // 静态模块混进同一 chunk，导致入口 JS 反过来静态 import 这个大块，Vite 又把整块
          // modulepreload 进 index.html（旧实现首屏 4.89MB raw / ≈1.30MB gzip）。
          // 这些依赖已改为运行时动态 import，交由 Rollup 按 import 边界自动拆成按需 chunk。
          // 下面只分组确定属于首屏的静态依赖，用于浏览器缓存粒度。
          // 图标
          if (id.includes("lucide-react")) return "vendor-icons";
          // Markdown 渲染链（react-markdown / remark / rehype / micromark ...）
          if (
            id.includes("react-markdown") ||
            id.includes("remark") ||
            id.includes("rehype") ||
            id.includes("micromark") ||
            id.includes("mdast") ||
            id.includes("unist") ||
            id.includes("hast") ||
            id.includes("vfile") ||
            id.includes("github-slugger") ||
            id.includes("property-information") ||
            id.includes("space-separated") ||
            id.includes("comma-separated") ||
            id.includes("decode-named") ||
            id.includes("character-entities")
          ) return "vendor-markdown";
          // React 运行时
          if (id.includes("react-dom") || id.includes("scheduler") || id.includes("/react/")) return "vendor-react";
          // 其余一律不手动分组：静态依赖并入入口，动态依赖跟随各自的动态 chunk
          return undefined;
        },
      },
    },
  },
});
