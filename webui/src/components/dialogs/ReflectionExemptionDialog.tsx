import { AlertTriangle, XCircle, Sparkles, RotateCcw, RefreshCw } from "lucide-react";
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
  /** 哪个门禁在拦：反思质量（默认）、结论值（评审判「不通过」/ 通过率不达标）或
   *  代码引用完整性（写了清单外且仓库里核不到的 path:line）。
   *  三者的动作相同（带责放行），但文案与提交字段不同，故必须显式区分。 */
  kind?: "reflection" | "verdict" | "refs";
  /** kind=verdict 时的机器可读原因码：verdict_reject / pass_rate_low / not_executed */
  verdictCodes?: string[];
};

export function ReflectionExemptionDialog({
  exemption, onClose, onReasonChange, onConfirm, onReReflect, onRerunWithFeedback,
}: {
  exemption: ReflectionExemption | null;
  onClose: () => void;
  onReasonChange: (value: string) => void;
  onConfirm: () => void;
  /** 「改为重新反思」：关闭弹窗并触发该阶段反思重跑（不改写产出） */
  onReReflect: (stageId: string) => void;
  /** 「带反馈重跑」：关闭弹窗并以 gate_fix 重跑本阶段（服务端已把驳回意见 + 真实行号
   *  定位表落进 gate_feedback，重跑时自动注入提示词定向修订）。仅代码引用 / 结论值门禁可用。 */
  onRerunWithFeedback?: (stageId: string) => void;
}) {
  const stale = exemption?.blockedBy === "reflection_stale";
  const verdict = exemption?.kind === "verdict";
  // 代码引用门禁（code_fact_alignment）与结论值门禁同构：判据已算出、产出确实不合格，
  // 出路是「改产出重跑」或「填理由带责放行」。但**误杀代价更高**（拦的是设计里的证据），
  // 所以文案把「重跑」放在第一条，且必须说清留痕字段（code_facts_ack）。
  const refs = exemption?.kind === "refs";
  const codes = exemption?.verdictCodes || [];
  const verdictTitle = codes.includes("evidence_conflict")
    ? "执行记录与报告结论冲突，确认受阻"
    : codes.includes("unverified_claim")
      ? "缺少客观执行证据，确认受阻"
      : codes.includes("pass_rate_low")
      ? "测试通过率未达标，确认受阻"
      : codes.includes("not_executed")
        ? "未读到执行结果，确认受阻"
        : "评审结论为「不合格」，确认受阻";
  return (
    <Modal
      open={!!exemption}
      onClose={onClose}
      title={refs ? "代码引用核不到，确认受阻"
        : verdict ? verdictTitle : stale ? "反思已过期，无法直接确认" : "反思质量未达标，确认受阻"}
      description={
        refs
          // 说清「核不到」的口径：既不在本次注入的代码事实清单里，也扫不到真实行号。
          // 用户最容易误解成「系统在拦新写的接口」，所以「新增」这一类要在文案里排除掉。
          ? "本阶段产出引用的代码路径 / 行号，既不在本次运行的「代码事实清单」里，也没在绑定的代码库中核验到。"
            + "这不是拦新建文件（写了「新增」的已按新文件对待）——只拦把不存在的证据写成事实。"
            + "请优先重跑本阶段（驳回意见会带上真实行号定位表），或填写理由带责放行。"
          : verdict
          // 结论值门禁不是「没写完」，而是「写完了、但结论就是不合格」——
          // 必须先说清这一点，否则用户会去补章节而不是修问题。
          ? codes.includes("evidence_conflict")
            ? "报告声称执行通过（通过率达标 / 全部通过），但系统真实跑出的执行记录里有失败用例（见阻塞条目里的仓库、命令与退出码）。报告结论与客观证据矛盾——请按真实结果修订报告并重跑本阶段，或填写理由带责放行。"
            : codes.includes("unverified_claim")
              ? "报告给出了达标通过率，但系统没有真实执行记录（跳过 / 验不了均不算证据）。自述通过率不能作为达标依据——请补充真实执行记录后重跑本阶段，或填写理由带责放行。"
              : "本阶段产出的结论值（评审判定 / 通过率）未达标，与缺章不同：形态齐备即可通过结构校验，但结论自己说了不合格。请修复问题后重跑本阶段，或填写理由带责放行。"
          : stale
            // 到这里说明「确认时自动重判」没有走通（重判失败 / 重判后仍未更新），
            // 所以文案要给的是「重试」与「带责放行」两条路，而不是再教一遍怎么点确定。
            ? "既有反思结论不适用于当前产出或验收标准，自动重新反思未完成。可先重试「重新反思」，或填写理由带责放行。"
            : "仍有验收标准未满足。勾选改进建议重跑，或填写理由带责确认放行。"
      }
      width="max-w-lg"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>取消</Button>
          {(refs || verdict) && onRerunWithFeedback && (
            <Button
              size="sm"
              variant="primary"
              onClick={() => onRerunWithFeedback(exemption!.stageId)}
              title={refs
                ? "以 gate_fix 重跑本阶段：驳回意见与真实行号定位表已落库，重跑时自动注入提示词定向修订"
                : "以 gate_fix 重跑本阶段：本轮结论值驳回意见已落库，重跑时自动注入提示词定向修订"}
            >
              <RefreshCw className="h-3.5 w-3.5" /> 带反馈重跑
            </Button>
          )}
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
        <div className="space-y-3 min-w-0">
          <div className="rounded-lg border border-amber-300/60 bg-amber-50/60 p-3 space-y-1.5 min-w-0">
            <div className="flex items-center gap-1.5 text-[12px] font-bold text-amber-700">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              {refs
                ? `核不到的代码引用（${exemption.items.length} 条）`
                : verdict
                ? `结论值判定（${exemption.items.length} 项）`
                : stale ? "反思已过期项" : `未达标验收项（${exemption.items.length} 项）`}
            </div>
            <ul className="space-y-1 min-w-0">
              {exemption.items.map((it, i) => (
                <li key={i} className="text-[12px] leading-relaxed text-foreground/90 break-words [overflow-wrap:anywhere] min-w-0">
                  <XCircle className="h-3.5 w-3.5 inline text-rose-600 mr-1 align-middle" />
                  {it.criterion || it.text || "（条目缺失）"}
                  {it.comment && <span className="text-muted-foreground"> —— {it.comment}</span>}
                </li>
              ))}
              {exemption.items.length === 0 && <li className="text-[12px] text-muted-foreground">（无具体条目，请据提示处理）</li>}
            </ul>
          </div>
          {exemption.suggestions.length > 0 && (
            <div className="rounded-lg border border-border bg-muted/40 p-3 space-y-1 min-w-0">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold text-muted-foreground">
                <Sparkles className="h-3.5 w-3.5 shrink-0" /> 改进建议
              </div>
              <ul className="space-y-0.5 min-w-0">
                {exemption.suggestions.map((s, i) => (
                  <li key={i} className="text-[12px] leading-relaxed text-muted-foreground break-words [overflow-wrap:anywhere] min-w-0">· {s}</li>
                ))}
              </ul>
            </div>
          )}
          <div>
            <label className="text-[12px] font-semibold text-foreground/80">豁免理由（必填）</label>
            <textarea
              value={exemption.reason}
              onChange={(e) => onReasonChange(e.target.value)}
              placeholder={refs
                ? "说明这些引用为何仍然成立（如代码库未同步到该分支、或清单本身漏了这批文件），将记入 code_facts_ack 供审计追溯"
                : verdict
                ? "说明为何在一份结论不合格的评审 / 测试产出上仍要确认（将记入 verdict_ack，供审计追溯）"
                : "说明为何跳过反思质量门禁直接确认（将记入确认豁免记录，供审计追溯）"}
              className="mt-1 min-h-[80px] w-full rounded-lg border border-input bg-card p-3 text-[13px] leading-6 outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring resize-y"
              spellCheck={false}
            />
          </div>
          {stale && !verdict && (
            <Button size="sm" variant="primary" onClick={() => onReReflect(exemption.stageId)}>
              <RotateCcw className="h-3.5 w-3.5" /> 重试「重新反思」后再确认
            </Button>
          )}
        </div>
      )}
    </Modal>
  );
}
