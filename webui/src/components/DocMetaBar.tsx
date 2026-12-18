import { History } from "lucide-react";
import type { DocMeta } from "../lib/api";
import { cn } from "../lib/utils";

/**
 * 产出署名条：**谁 / 哪台机器 / 哪个模型 / 第几版**。
 *
 * 三条设计约束（与项目既有口径一致）：
 * 1. 只展示服务端给的事实（`stage_states.last_*`），不在前端拼「按运行记录推断的执行人」；
 * 2. 元信息不进正文——拼进 AI 生成的正文会污染 content_hash 与下一次提示词；
 * 3. 无版本记录时如实说「尚无版本记录」，**不显示 r0**（历史数据 / 单机直跑确实没有链）。
 */
export function DocMetaBar({
  meta, onOpenHistory, className,
}: {
  meta?: DocMeta | null;
  onOpenHistory?: () => void;
  className?: string;
}) {
  const at = fmtTime(meta?.at);
  const actor = meta?.actor_label || meta?.actor || null;
  const node = meta?.node_label || meta?.node || null;

  if (!meta) {
    return (
      <div className={cn(
        "flex items-center justify-between gap-2 rounded-md border border-dashed border-border px-3 py-1.5 text-[11px] text-muted-foreground",
        className,
      )}>
        {/* 窄屏：左侧长句可截断，右侧「版本」按钮必须保持单行——否则按钮被 flex 压到
            一个字的宽度，两个汉字就竖排成「版 / 本」。 */}
        <span className="min-w-0 truncate">尚无版本记录（单机直跑或历史数据）</span>
        {onOpenHistory && (
          <button
            type="button"
            onClick={onOpenHistory}
            className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded px-1.5 py-0.5 hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
          >
            <History className="h-3 w-3" />版本
          </button>
        )}
      </div>
    );
  }

  return (
    <div className={cn(
      "flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md border border-border bg-muted/40 px-3 py-1.5 text-[11px] text-muted-foreground",
      className,
    )}>
      {meta.revision_no != null && (
        <span className="font-medium text-foreground">第 {meta.revision_no} 版</span>
      )}
      <span aria-hidden>·</span>
      <span title={meta.note || undefined}>
        执行人 {actor || "未绑定执行人"}
      </span>
      {node && (
        <>
          <span aria-hidden>·</span>
          <span>{node}</span>
        </>
      )}
      {meta.model && (
        <>
          <span aria-hidden>·</span>
          <span className="font-mono">{meta.model}</span>
        </>
      )}
      {at && (
        <>
          <span aria-hidden>·</span>
          <time dateTime={meta.at || undefined}>{at}</time>
        </>
      )}
      {/* 发起人 ≠ 执行人：只在两者都有且不同时才显示，避免噪声 */}
      {meta.requested_by && meta.actor && meta.requested_by !== meta.actor && (
        <>
          <span aria-hidden>·</span>
          <span>发起人 {shortId(meta.requested_by)}</span>
        </>
      )}
      {onOpenHistory && (
        <button
          type="button"
          onClick={onOpenHistory}
          className="ml-auto inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded px-1.5 py-0.5 hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
        >
          <History className="h-3 w-3" />历史版本
        </button>
      )}
    </div>
  );
}

function fmtTime(v?: string | null): string | null {
  if (!v) return null;
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return String(v).slice(0, 16).replace("T", " ");
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function shortId(v: string): string {
  // 注意：JS 的 split(sep, limit) 里 limit 是「数组最大长度」，不是「切几次」。
  // 用 split(":", 1)[1] 会永远拿到 undefined（Python 习惯的坑）。
  const s = v.includes(":") ? v.slice(v.indexOf(":") + 1) : v;
  return s.slice(0, 8);
}
