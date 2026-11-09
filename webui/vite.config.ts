import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";

// forge 后端默认 8011；这里把 /api 代理过去，前端无需关心跨域。
// 同时代理 /board 与根路径（若后端将来托管构建产物）。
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
    // mermaid 核心（vendor-diagram ~3.2MB）与 pdfjs worker（~1.4MB）是体积本就庞大的第三方库，
    // 无法再压小；按 Vite 告警自带的「Adjust chunk size limit」建议上调阈值以消除体积告警，
    // 同时 manualChunks 已把应用代码 index 拆到 ~200kB，业务代码膨胀仍会被本阈值兜底感知。
    chunkSizeWarningLimit: 3500,
    // 拆分 vendor：把体积大户（mermaid / pdfjs / react / markdown 等）各自独立成块，
    // 既避免单 chunk 过大触发告警，也利于浏览器按依赖粒度缓存。
    rollupOptions: {
      output: {
        manualChunks(id: string) {
          if (!id.includes("node_modules")) return;
          // 图表 / 可视化大依赖（mermaid 及其 katex/cytoscape/d3/dagre 等依赖）单独成块
          if (
            id.includes("mermaid") ||
            id.includes("katex") ||
            id.includes("cytoscape") ||
            id.includes("dagre") ||
            id.includes("d3") ||
            id.includes("elkjs") ||
            id.includes("roughjs")
          ) return "vendor-diagram";
          // 文档解析（PDF / Word）
          if (id.includes("pdfjs-dist") || id.includes("mammoth")) return "vendor-doc";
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
          if (id.includes("react-dom") || id.includes("react") || id.includes("scheduler")) return "vendor-react";
          return "vendor";
        },
      },
    },
  },
});
