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

/**
 * 渲染前对 Mermaid 源码做轻量修正，规避大模型最常见的语法错误（只改渲染输入，
 * 不改写原始文档；规则与 components/Mermaid.tsx 同源，从组件侧迁来 lib 以便单测）：
 * - 未自闭合的 <br> / <hr> → <br/> / <hr/>（mermaid 11 要求 void 标签自闭合，
 *   否则报 "Syntax error in text"）。
 * - 未加引号的节点标签若含保留字符（& | < >），自动用双引号包裹。
 *   `&` 在流程图里是「节点连接」运算符（如 `A & B --> C`），未加引号的标签含
 *   `&` 会被解析器误判，直接报 "Syntax error in text"。
 * - 方形 `[...]` / 花括号 `{...}` 标签内若含圆括号 ( )，同样加引号包裹：
 *   `A[流程(OLD)]` 里未引号的 `(` 会被当成圆角节点形状语法报错。
 *   圆角形状 `A(圆角)` 本身合法，不处理（外层括号是形状语法、内层才是标签）。
 * - 未加引号的 subgraph 标题若含保留字符（如 ← → & | < > ( ) : 等），
 *   自动用双引号包裹：`subgraph 编排层 ← 本次新增` 会词法报错
 *   "Lexical error ... Unrecognized text"，改写为 `subgraph "编排层 ← 本次新增"`。
 *   已带引号 / 已带 [title] 的标题不动；纯中文/字母数字标题（如 `subgraph 现有`）合法，不动。
 * - `class` 语句多节点列表里逗号后的空格压掉：`class D, F, G, J supported`
 *   会在 `class` 词法报 "got 'SPACE'"（期望 SEMI/COMMA/NODE_STRING…），
 *   mermaid 只接受 `class D,F,G,J supported`。只动 `class` 行，
 *   `classDef`（样式值里空格合法，如 `stroke-dasharray: 5 5`）不受影响。
 */
export function sanitizeMermaid(chart: string): string {
  return chart
    .replace(/<br\s*\/?>/gi, "<br/>")
    .replace(/<hr\s*\/?>/gi, "<hr/>")
    .replace(
      // 方形 / 花括号标签：inner 允许含圆括号（标签如 流程(OLD)），但不允许引号、
      // 方/花括号与换行；仅当 inner 含保留字符（& | < > ( )）时才加引号包裹。
      // 已引号的安全：inner 不含引号字符，无法跨越 " 匹配。
      /([A-Za-z0-9_]+)(\[|\{)([^"'\[\]\{\}\n]*)(\]|\})/g,
      (m, id, open, inner, close) => {
        if (!inner.trim() || !/[&|<>()]/.test(inner)) return m;
        return `${id}${open}"${inner}"${close}`;
      }
    )
    .replace(
      // 圆角 (...) 标签：内含 & | < > → 加引号（不含括号，避免误伤形状语法本身）
      /([A-Za-z0-9_]+)\s*\(\s*([^"'()\[\]\{\}\n]*[&|<>][^"'()\[\]\{\}\n]*)\s*\)/g,
      (_m, id, inner) => `${id}("${inner}")`
    )
    .replace(
      /^(\s*)subgraph\s+(.+?)\s*$/gm,
      (_m, indent, title) => {
        // 已带引号（"..."）或已带 [title] 形式的合法写法不动
        if (title.startsWith('"') || title.includes("[")) return _m;
        // 仅当标题含 mermaid 保留字符时才加引号，避免无谓改写
        if (!/[&|<>()\[\]{}:;"'#←→↑↓⇒]/.test(title)) return _m;
        return `${indent}subgraph "${title.replace(/"/g, "'")}"`;
      }
    )
    .replace(
      /^(\s*)class\s+([A-Za-z0-9_]+(?:\s*,\s*[A-Za-z0-9_]+)+)(\s+[A-Za-z0-9_]+)\s*$/gm,
      (_m, indent, nodes, className) =>
        `${indent}class ${nodes.replace(/\s*,\s*/g, ",")}${className}`
    );
}

/**
 * 降级剥离：去掉全部「装饰语句」（classDef / class / style / linkStyle / click /
 * init 指令 / %% 注释），只保留节点与连线结构。用于「sanitize 后仍解析失败」的图：
 * 结构图能渲染出来总比整块报错好——配色语义丢失，但读者仍能看到流程本身。
 * 每条剥离规则都是完整行（^...$），不动连线行内的任何内容。
 */
export function stripMermaidDecorations(chart: string): string {
  return chart
    // 多行 init 指令（%%{init: {...}%%，可能跨行）
    .replace(/%%\{[\s\S]*?%%\s*/g, "")
    .replace(/^(\s*)%%.*$/gm, "")                       // 注释行
    .replace(/^(\s*)classDef\s+.*$/gm, "")              // 样式定义
    .replace(/^(\s*)class\s+[^\n]*$/gm, "")             // 节点分组配色
    .replace(/^(\s*)style\s+[^\n]*$/gm, "")             // 单节点样式
    .replace(/^(\s*)linkStyle\s+[^\n]*$/gm, "")         // 连线样式
    .replace(/^(\s*)click\s+[^\n]*$/gm, "")             // 点击交互
    .replace(/\n{3,}/g, "\n\n");
}
