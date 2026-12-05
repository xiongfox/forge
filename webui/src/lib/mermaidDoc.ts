/**
 * 文档级 mermaid 块索引与替换（纯函数，供 MarkdownView 与单测使用）。
 *
 * 「在文档中手工纠正 mermaid 图」的定位层：MarkdownView 渲染前把正文里每个
 * ```mermaid 围栏块登记进「块内源码 → 围栏块全文」的映射；Mermaid 组件保存编辑时，
 * 拿自己渲染的源码查回围栏块全文，由调用方在完整文档里做一次字面替换后保存。
 * 这样 Mermaid 组件无需感知文档结构，MarkdownView 也无需给代码块打侵入性标记。
 */

const MERMAID_FENCE_RE = /```mermaid[^\n]*\n([\s\S]*?)```/g;

/**
 * 扫描文档（或文档分段）中所有 mermaid 围栏块，建「块内源码（去尾换行）→ 围栏块全文」映射。
 * 内容完全相同的多个块共享同一映射项：替换时按第一次出现处理（同一份源码在文档里
 * 语义相同，替换任意一处均等价；避免为极端重复场景引入侵入性索引标记）。
 */
export function buildMermaidBlockMap(content: string): Map<string, string> {
  const map = new Map<string, string>();
  if (!content) return map;
  for (const m of content.matchAll(MERMAID_FENCE_RE)) {
    const src = (m[1] || "").replace(/\n$/, "");
    if (src && !map.has(src)) map.set(src, m[0]);
  }
  return map;
}

/** 由块内源码重建围栏块，保留原围栏头的额外参数（如 ```mermaid + 语言修饰）。 */
export function rebuildMermaidBlock(oldBlock: string, nextChart: string): string {
  const m = oldBlock.match(/^(```mermaid[^\n]*)\n/);
  const head = m ? m[1] : "```mermaid";
  return `${head}\n${nextChart}\n\`\`\``;
}

/**
 * 在完整文档中把 oldBlock 替换为 nextChart 重排后的围栏块。
 * 返回 null 表示文档中已找不到该块（并发编辑 / SSE 刷新后正文已变），
 * 调用方应放弃本次保存并提示用户重试，绝不能按替换失败静默丢内容。
 */
export function replaceMermaidBlock(
  content: string,
  oldBlock: string,
  nextChart: string
): string | null {
  const i = content.indexOf(oldBlock);
  if (i < 0) return null;
  const newBlock = rebuildMermaidBlock(oldBlock, nextChart);
  return content.slice(0, i) + newBlock + content.slice(i + oldBlock.length);
}
