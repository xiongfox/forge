import { AlertTriangle, XCircle, Sparkles, RotateCcw } from "lucide-react";
import { Modal, Button } from "../ui";

/**
 * 反思闭环「带责豁免」对话框（F3）。
 *
 * 触发：确认阶段时后端 409 且 blocked_by 为 reflection_unmet（反思质量未达标）或
 * reflection_stale（产出已变、既有反思结论过期）。列出未达标项 + 改进建议，用户须填写
 * 理由才能带责放行；理由会随 confirm_exemptions 落库，供审计追溯。
 *
 * 纯展示组件：状态持有与提交逻辑保留在 App / useStageRun，本组件只负责渲染与输入回调，
 * 避免把「确认 → 刷新阶段 / 台账 / 自动推进」的编排塞进弹窗。
 */

export type ReflectionExemption = {
  stageId: string;
  blockedBy: string;
  items: { text?: string; criterion?: string; comment?: string }[];
  suggestions: string[];
  reason: string;
};

export function ReflectionExemptionDialog({
  exemption, onClose, onReasonChange, onConfirm, onReReflect,
}: {
  exemption: ReflectionExemption | null;
  onClose: () => void;
  onReasonChange: (value: string) => void;
  onConfirm: () => void;
  /** 「改为重新反思」：关闭弹窗并触发该阶段反思重跑（不改写产出） */
  onReReflect: (stageId: string) => void;
}) {
  const stale = exemption?.blockedBy === "reflection_stale";
  return (
    <Modal
      open={!!exemption}
      onClose={onClose}
      title={stale ? "反思已过期，无法直接确认" : "反思质量未达标，确认受阻"}
      description={
        stale
          // 到这里说明「确认时自动重判」没有走通（重判失败 / 重判后仍未更新），
          // 所以文案要给的是「重试」与「带责放行」两条路，而不是再教一遍怎么点确定。
          ? "既有反思结论不适用于当前产出或验收标准，自动重新反思未完成。可先重试「重新反思」，或填写理由带责放行。"
          : "仍有验收标准未满足。勾选改进建议重跑，或填写理由带责确认放行。"
      }
      width="max-w-lg"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>取消</Button>
          <Button
            size="sm"
            variant="ok"
            disabled={!exemption?.reason.trim()}
            onClick={onConfirm}
            title={exemption?.reason.trim() ? "带责确认：记录豁免理由并放行" : "请先填写豁免理由"}
          >
            带责确认放行
          </Button>
        </>
      }
    >
      {exemption && (
        <div className="space-y-3">
          <div className="rounded-lg border border-amber-300/60 bg-amber-50/60 p-3 space-y-1.5">
            <div className="flex items-center gap-1.5 text-[12px] font-bold text-amber-700">
              <AlertTriangle className="h-3.5 w-3.5" />
              {stale ? "反思已过期项" : `未达标验收项（${exemption.items.length} 项）`}
            </div>
            <ul className="space-y-1">
              {exemption.items.map((it, i) => (
                <li key={i} className="text-[12px] leading-relaxed text-foreground/90">
                  <XCircle className="h-3.5 w-3.5 inline text-rose-600 mr-1 align-middle" />
                  {it.criterion || it.text || "（条目缺失）"}
                  {it.comment && <span className="text-muted-foreground"> —— {it.comment}</span>}
                </li>
              ))}
              {exemption.items.length === 0 && <li className="text-[12px] text-muted-foreground">（无具体条目，请据提示处理）</li>}
            </ul>
          </div>
          {exemption.suggestions.length > 0 && (
            <div className="rounded-lg border border-border bg-muted/40 p-3 space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold text-muted-foreground">
                <Sparkles className="h-3.5 w-3.5" /> 改进建议
              </div>
              <ul className="space-y-0.5">
                {exemption.suggestions.map((s, i) => (
                  <li key={i} className="text-[12px] leading-relaxed text-muted-foreground">· {s}</li>
                ))}
              </ul>
            </div>
          )}
          <div>
            <label className="text-[12px] font-semibold text-foreground/80">豁免理由（必填）</label>
            <textarea
              value={exemption.reason}
              onChange={(e) => onReasonChange(e.target.value)}
              placeholder="说明为何跳过反思质量门禁直接确认（将记入确认豁免记录，供审计追溯）"
              className="mt-1 min-h-[80px] w-full rounded-lg border border-input bg-card p-3 text-[13px] leading-6 outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring resize-y"
              spellCheck={false}
            />
          </div>
          {stale && (
            <Button size="sm" variant="primary" onClick={() => onReReflect(exemption.stageId)}>
              <RotateCcw className="h-3.5 w-3.5" /> 重试「重新反思」后再确认
            </Button>
          )}
        </div>
      )}
    </Modal>
  );
}
