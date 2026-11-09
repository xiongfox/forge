import { type ReactNode } from "react";

// 把 markdown 风格标记渲染成富文本节点，避免「**」裸字符泄漏到界面：
//   **加粗** → <strong>；`代码` → <code>。
// 仅处理成对标记；不成对的单个 `*` / 反引号按普通文本原样输出，避免误伤（如乘法、bullet）。
export function renderRich(text?: string): ReactNode {
  if (!text) return null;
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((p, i) => {
    if (p.length >= 4 && p.startsWith("**") && p.endsWith("**")) {
      return <strong key={i}>{p.slice(2, -2)}</strong>;
    }
    if (p.length >= 2 && p.startsWith("`") && p.endsWith("`")) {
      return <code key={i} className="rounded bg-muted px-1 py-0.5 text-[0.92em]">{p.slice(1, -1)}</code>;
    }
    return <span key={i}>{p}</span>;
  });
}

// 清洗系统名 / 方向里的 markdown 与噪声字符（**加粗**、反引号、星号）；
// 清洗后为空 → 视为未标注（用于台账方向列判定）。
export function cleanSysName(name?: string): string {
  if (!name) return "";
  return (name || "").replace(/\*\*/g, "").replace(/[`*]/g, "").trim();
}
