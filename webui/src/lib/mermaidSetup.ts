import type mermaid from "mermaid";

/**
 * mermaid 全局配置的唯一事实源（2026-11-15 review 修复）。
 *
 * 之前 Mermaid.tsx / PipelineFlowchart.tsx 各维护一份模块级 `initialized` 单例 +
 * `theme:"default"`，共享同一份全局 config；而 mermaid 11 的 render() 内部会
 * `reset() + addDirective()` 改写全局 config，多个图并存 / StrictMode 双挂载时主题互相覆盖，
 * 且切到 .dark 后文档内图表根本不会重渲染。
 *
 * 现在刻意**不设 theme**：主题由每张图源码里的 `%%{init:{"theme":...}}%%` 单图指令注入
 * （编排图见 lib/stageView.ts:341，文档图见 components/Mermaid.tsx），不受全局 config 竞争影响。
 * 配置本身幂等，可在每次 render 前调用。
 */
const MERMAID_CONFIG = {
  startOnLoad: false,
  // antiscript：允许标签内 HTML（<br/> 才能换行），同时屏蔽 <script> / javascript:
  securityLevel: "antiscript" as const,
  fontFamily:
    'ui-sans-serif, system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif',
};

export function configureMermaid(m: typeof mermaid): void {
  m.initialize(MERMAID_CONFIG);
}
