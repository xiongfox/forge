// 引用（citation）相关的纯函数工具：id 生成、Markdown 标记插入 / 移除、类型识别、默认名称。
// 引用关系内嵌于需求正文 Markdown：选中文字后插入 [文字](ref:<id>)，
// references 结构化列表保存 id → 地址（本地路径 / 外部链接）的映射。

export type CitationKind = "file" | "url";

export interface CitationRef {
  id: string;
  name: string;
  kind: CitationKind;
  path?: string; // kind=file：本地文件路径
  url?: string; // kind=url：外部链接
  description?: string;
}

export function makeRefId(): string {
  return `ref_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

// 识别地址类型：含协议（http://、file://、ftp:// 等）→ 外部链接；否则视为本地文件路径。
export function detectKind(address: string): CitationKind {
  const a = (address || "").trim();
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(a)) return "url";
  return "file";
}

// 默认展示名：url 取 host+path，本地文件取 basename。
export function defaultName(address: string, kind: CitationKind): string {
  const a = (address || "").trim();
  if (kind === "url") {
    try {
      const u = new URL(a);
      const p = u.pathname && u.pathname !== "/" ? u.pathname : "";
      return (u.hostname + p) || a;
    } catch {
      return a;
    }
  }
  const base = a.split(/[\\/]/).pop();
  return base || a;
}

// 把选中文字包成引用标记：[文字](ref:<id>)。对文字中的 ] 与 ( 做转义，避免破坏 Markdown 链接语法。
export function citationMarker(text: string, id: string): string {
  const safe = (text || "")
    .replace(/\\/g, "\\\\")
    .replace(/\]/g, "\\]")
    .replace(/\(/g, "\\(");
  return `[${safe}](ref:${id})`;
}

// 从正文中移除某个引用的所有标记，保留原文字（[文字](ref:id) → 文字）。
export function stripCitation(content: string, id: string): string {
  const esc = (id || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return content.replace(new RegExp(`\\[([^\\]]*)\\]\\(ref:${esc}\\)`, "g"), "$1");
}
