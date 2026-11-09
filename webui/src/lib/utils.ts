import { splitPendingSection } from "./pendingDisplay";

export function cn(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(" ");
}

export function fmtDate(s?: string): string {
  if (!s) return "";
  const d = new Date(s);
  if (isNaN(d.getTime())) return s;
  return d.toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  });
}

export function fmtSize(n: number): string {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

export type StageStatus = "pending" | "draft" | "confirmed" | "rejected";

// 把文本内容触发为浏览器下载（阶段产出文档 → .md 文件）。
// 前端已有全文内容，直接走 Blob，无需额外后端接口。
// 落盘前先把「待确认事项」章节按勾选状态分成「仍待确认 / 已确认」两组，
// 与页面正文展示保持一致——下载的 .md 文件里同样是分类后的结构。
export function downloadMarkdown(content: string, filename: string): void {
  const classified = splitPendingSection(content || "");
  const blob = new Blob([classified], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// 文件名安全化：替换文件系统保留字符，避免下载失败 / 名字被截断
export function safeFileName(name: string): string {
  const cleaned = (name || "document").replace(/[\\/:*?"<>|]+/g, "_").trim();
  return cleaned || "document";
}

// 阶段产出文档的下载文件名：以「需求标题」为前缀，便于不同需求之间区分。
// 多代码库场景下若指定了「当前系统」（选中某一代码库胶囊），则以代码库名称作为最前缀，
// 格式：<代码库名称>_<需求标题>_<阶段名称>V1.0.md
// （示例：支付系统_冶商购物卡(磁条卡)对接_需求调研V1.29.md）。
// 仅在带需求标题时追加版本号（V1.0 / V1.1…，随阶段重跑递增）；需求原文文档（无 reqName）
// 则不追加，保持标题本身。未选中具体代码库（「全部」）时回落到原 <需求标题>_<阶段> 格式。
export function buildStageDocName(
  reqName: string | undefined,
  stageLabel: string,
  version = "V1.0",
  codebaseName?: string | null,
): string {
  const label = safeFileName(stageLabel);
  const base = reqName && reqName.trim()
    ? `${safeFileName(reqName)}_${label}${version}`
    : label;
  if (codebaseName && codebaseName.trim()) {
    return `${safeFileName(codebaseName)}_${base}.md`;
  }
  return `${base}.md`;
}

export const STATUS_META: Record<StageStatus, { label: string; cls: string }> = {
  pending: { label: "待运行", cls: "bg-pending-soft text-pending" },
  draft: { label: "草稿待确认", cls: "bg-warn-soft text-warn" },
  confirmed: { label: "已确认", cls: "bg-ok-soft text-ok" },
  rejected: { label: "已驳回", cls: "bg-bad-soft text-bad" },
};
