import { Loader2, Sparkles } from "lucide-react";

/**
 * 「模型方案」默认态：一行 36px 只读摘要，把两行 8 个 select 的信息压成
 * 「谁写 / 谁判 / 会不会自评」三个关键事实，需要改时再向下展开配置。
 *
 * 这里展示的是**当前配置的预测**（下一次运行会怎样），不是本轮结论：
 * 本轮事实在 ReflectionPanel 页脚（「本轮为同模型自评」）。因此独立性徽标
 * 一律中性色，警示色只留给展开后可改的配置区——避免把「已发生的既成事实」
 * 误做成好像点一下按钮就能撤销的告警。
 */
export interface ModelPlanSummaryProps {
  configId: string;
  open: boolean;
  busy?: boolean;
  onToggle: () => void;
  /** 执行方案摘要，如「自研 · chat」「Claude CLI · chat」 */
  execText: string;
  /** 验收方案摘要，如「自研 · chat」「执行器 · qwen2.5-72b-instruct」 */
  reviewText: string;
  /** 后端解析好的生效验收方案是否存在（无 reviewer 时不下独立性判断） */
  hasReviewer: boolean;
  independent?: boolean;
  sourceLabel?: string;
}

export function ModelPlanSummary({
  configId, open, busy, onToggle, execText, reviewText,
  hasReviewer, independent, sourceLabel,
}: ModelPlanSummaryProps) {
  return (
    <div className="flex min-h-9 flex-wrap items-center gap-x-2 gap-y-1 px-2.5 py-1 text-[11px]">
      <span className="inline-flex items-center gap-1 font-semibold text-foreground/80">
        <Sparkles className="h-3.5 w-3.5 text-info" aria-hidden="true" />
        模型方案
      </span>
      <span className="text-fg-3" aria-hidden="true">·</span>
      <span className="inline-flex items-center gap-1">
        <span className="font-semibold text-info-text">执行</span>
        <code className="rounded bg-muted px-1 py-px text-[10.5px] text-foreground/80">{execText}</code>
      </span>
      <span className="text-fg-3" aria-hidden="true">·</span>
      <span className="inline-flex items-center gap-1">
        <span className="font-semibold text-emerald-700 dark:text-emerald-400">验收</span>
        <code className="rounded bg-muted px-1 py-px text-[10.5px] text-foreground/80">{reviewText}</code>
      </span>
      {hasReviewer && (
        <span
          className="rounded bg-muted px-1.5 py-0.5 text-[10px] text-fg-2 ring-1 ring-border"
          title={independent
            ? "裁判模型与执行模型不同源，判定更可信"
            : "按当前配置，下一轮验收将与生成共用同一模型，可能存在自评偏差；展开配置可换模型"}
        >
          {independent ? "独立裁判" : "将同模型自评"}
          {sourceLabel ? ` · ${sourceLabel}` : ""}
        </span>
      )}
      {busy && (
        <span role="status" className="inline-flex items-center gap-1 text-[10px] text-info-text">
          <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
          保存中
        </span>
      )}
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        aria-controls={configId}
        className="ml-auto inline-flex items-center gap-1 rounded px-1.5 py-1 text-[11px] font-medium text-foreground/70 hover:bg-muted focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-info"
      >
        {open ? "收起配置 ⌃" : "展开配置 ⌄"}
      </button>
    </div>
  );
}
