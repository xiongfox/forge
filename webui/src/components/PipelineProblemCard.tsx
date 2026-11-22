import { Button } from "./ui";
import type { PipelineHealthIssue } from "../lib/api";

/**
 * 流程编排问题卡片：需求流程编排不合法时，工作台主区**只给这一处**提示。
 *
 * 口径（2026-11-18 用户纠偏）：
 * 1. 「提示重复了，不要上面的黄色告警」——同一屏里只允许出现一条编排问题提示，
 *    不再额外加顶部告警条，避免「顶部黄条 + 空态文案」两处说同一件事。
 * 2. 「这种样式更符合现在的界面风格」——沿用工作台既有的**虚线空态卡片**
 *    （rounded-xl + border-dashed + bg-card + 居中文字），不另造红框告警块，
 *    保持主区视觉统一。
 *
 * 卡片承担三件事：
 * 1. 点明「需求流程编排存在问题」；
 * 2. 说清哪里不合法（逐条列后端给出的原因）；
 * 3. 给一条可执行的出口（打开流程编排直接修）。
 */
export function PipelineProblemCard({
  issues,
  onOpenPipeline,
}: {
  issues: PipelineHealthIssue[];
  onOpenPipeline: () => void;
}) {
  return (
    <div className="rounded-xl border border-dashed border-border bg-card px-5 py-10 text-center">
      <div className="mx-auto flex max-w-2xl flex-col items-center gap-1.5">
        <p className="text-[13px] font-bold text-foreground">需求流程编排存在问题</p>
        {issues.length > 0 && (
          <div className="space-y-1">
            {issues.map((it, i) => (
              <p key={`${it.code}-${i}`} className="text-[12px] leading-6 text-muted-foreground">
                {it.message}
              </p>
            ))}
          </div>
        )}
        <Button size="sm" variant="outline" className="mt-2.5" onClick={onOpenPipeline}>
          打开流程编排修复
        </Button>
      </div>
    </div>
  );
}
