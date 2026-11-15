import { useEffect, useRef, useState } from "react";
import { configureMermaid } from "../lib/mermaidSetup";
import { useIsDark } from "../hooks/useIsDark";

let seq = 0;

/**
 * 渲染前对 Mermaid 源码做轻量修正，规避大模型最常见的语法错误：
 * - 未自闭合的 <br> / <hr> → <br/> / <hr/>（mermaid 11 要求 void 标签自闭合，
 *   否则报 "Syntax error in text"）。
 * - 未加引号的节点标签若含保留字符（& | < >），自动用双引号包裹。
 *   `&` 在流程图里是「节点连接」运算符（如 `A & B --> C`），未加引号的标签含
 *   `&` 会被解析器误判，直接报 "Syntax error in text"。只修正渲染输入，不改写原始文档。
 * - 未加引号的 subgraph 标题若含保留字符（如 ← → & | < > ( ) : 等），
 *   自动用双引号包裹：`subgraph 编排层 ← 本次新增` 会词法报错
 *   "Lexical error ... Unrecognized text"，改写为 `subgraph "编排层 ← 本次新增"`。
 *   已带引号 / 已带 [title] 的标题不动；纯中文/字母数字标题（如 `subgraph 现有`）合法，不动。
 */
function sanitizeMermaid(chart: string): string {
  return chart
    .replace(/<br\s*\/?>/gi, "<br/>")
    .replace(/<hr\s*\/?>/gi, "<hr/>")
    .replace(
      /([A-Za-z0-9_]+)\s*(\[|\{|\()\s*([^"'\[\]\{\}\(\)\n]*[&|<>][^"'\[\]\{\}\(\)\n]*)\s*(\]|\}|\))/g,
      (_m, id, open, inner, close) => `${id}${open}"${inner}"${close}`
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
    );
}

/**
 * 将 Mermaid 源码渲染为 SVG。失败时回退为可复制的源码块，避免整页渲染崩溃。
 */
export function Mermaid({ chart }: { chart: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const [err, setErr] = useState<string | null>(null);
  // 主题变化必须进 effect 依赖：旧实现模块级单例 + theme:"default" 锁死，
  // 切 .dark 后不重渲染，深底上出现浅色节点块 + 深色边标签，整块不可读。
  const dark = useIsDark();

  useEffect(() => {
    let alive = true;
    const id = `mermaid-${seq++}`;
    // 单图主题指令（照抄 lib/stageView.ts 的成熟做法）绕开 mermaid 全局 config：
    // render() 内部会 reset + addDirective 改写全局配置，多图并存时全局 theme 会互相覆盖。
    // LLM 偶尔自带的 init 指令先去掉，避免它覆盖我们注入的主题。
    const body = sanitizeMermaid(chart).replace(/^\s*%%\{init:[\s\S]*?\}%%\s*/i, "");
    const source = `%%{init: {"theme": "${dark ? "dark" : "default"}"}}%%\n${body}`;
    // 动态 import：mermaid + katex/d3/dagre 约 3.2MB，只有真正渲染图表时才加载，
    // 不再被 Vite 全量 modulepreload 到首屏。
    import("mermaid")
      .then(({ default: mermaid }) => {
        if (!alive) return null;
        configureMermaid(mermaid);
        return mermaid.render(id, source);
      })
      .then((res) => {
        if (alive && res && ref.current) ref.current.innerHTML = res.svg;
      })
      .catch((e) => {
        if (alive) setErr(typeof e === "string" ? e : String(e?.message || e));
      });
    return () => {
      alive = false;
    };
  }, [chart, dark]);

  if (err) {
    return (
      <div className="my-3 overflow-auto rounded-lg border border-red-200 bg-red-50 p-3 text-[12px] leading-5 text-red-700">
        <p className="mb-1 font-semibold">⚠️ Mermaid 渲染失败（源码已保留，可手动修正后重试）</p>
        <pre className="whitespace-pre-wrap"><code>{chart}</code></pre>
        <p className="mt-1 text-[11px] text-red-500">错误：{err}</p>
      </div>
    );
  }
  return (
    <div
      ref={ref}
      className="my-3 flex justify-center overflow-auto rounded-lg border border-border bg-card p-3"
    />
  );
}
