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

/**
 * 侧栏卡片用的紧凑时间：省横向空间，去掉年份与冗余的前导零。
 *  今天 → 「今天 13:42」/ 昨天 → 「昨天 13:42」/ 同年 → 「11-12 13:42」/ 跨年 → 「2025/11/12」。
 * 完整时间（fmtDate）仍用于放大预览 / 详情等需要精确日期的地方，两处口径不同是有意的。
 * 无 title 时会丢信息，调用方需把 fmtDate 的完整值放进 title/aria-label（见 Sidebar）。
 */
export function fmtShortDate(s?: string): string {
  if (!s) return "";
  const d = new Date(s);
  if (isNaN(d.getTime())) return s;
  const now = new Date();
  const p2 = (n: number) => String(n).padStart(2, "0");
  const hm = `${p2(d.getHours())}:${p2(d.getMinutes())}`;
  const dayKey = (x: Date) => `${x.getFullYear()}-${x.getMonth()}-${x.getDate()}`;
  if (dayKey(d) === dayKey(now)) return `今天 ${hm}`;
  const y = new Date(now);
  y.setDate(y.getDate() - 1);
  if (dayKey(d) === dayKey(y)) return `昨天 ${hm}`;
  if (d.getFullYear() === now.getFullYear()) return `${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${hm}`;
  return `${d.getFullYear()}/${p2(d.getMonth() + 1)}/${p2(d.getDate())}`;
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

// 阶段状态文案 / 色档已统一迁移到 lib/stageState.ts 的 8 态派生。
// 这里只保留 StageStatus 类型（api.ts 的 StageInfo.status 依赖它），
// 不再保留第二套 STATUS_META，避免侧栏 / 步骤条 / 阶段卡各取一份口径。
