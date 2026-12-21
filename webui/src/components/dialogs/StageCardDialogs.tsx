// StageCard 内嵌弹窗（2026-12-05 从 StageCard.tsx 机械抽出，JSX 零改写）。
// 每个弹窗只做展示与回调透传，业务判断全部留在 StageCard 主体。

import { Save, ArrowDown, Check, Wrench } from "lucide-react";
import { Button, Badge, Modal } from "../ui";
import { stageLabel } from "../../lib/stageView";
import type { StageInfo, ReviewFinding } from "../../lib/api";

/** 全屏编辑：点编辑直接全屏大视野编辑阶段产出，保存即回写看板 */
export function StageFullscreenEditDialog({ title, val, onValChange, onSave, onClose }: {
  title: string;
  val: string;
  onValChange: (v: string) => void;
  onSave: () => void;
  onClose: () => void;
}) {
  return (
    <Modal
      open
      onClose={onClose}
      title={title}
      description="大视野编辑，保存后回到看板"
      width="max-w-4xl"
    >
      <textarea
        value={val}
        onChange={(e) => onValChange(e.target.value)}
        className="min-h-[60vh] w-full rounded-lg border border-input bg-card p-4 text-[13px] font-mono leading-7 outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring resize-y"
        spellCheck={false}
      />
      <div className="flex items-center gap-2 pt-3 border-t border-border mt-3">
        <Button size="sm" variant="primary" onClick={onSave}>
          <Save className="h-3.5 w-3.5" /> 保存
        </Button>
        <Button size="sm" variant="ghost" onClick={onClose}>取消</Button>
      </div>
    </Modal>
  );
}

/** 待确认事项未处理完的拦截说明：门禁是这套工作台的核心差异化，拦截必须伴随可执行建议 */
export function StagePendingBlockedDialog({ open, onClose, ownPendingCount, goToPending, stage }: {
  open: boolean;
  onClose: () => void;
  ownPendingCount: number;
  goToPending: () => void;
  stage: StageInfo;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title={`还差 ${ownPendingCount} 项才能继续`}
      description="运行 / 重新运行 / 确认 会在这些事项全部处理后才可用"
      width="max-w-lg"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>知道了</Button>
          <Button size="sm" variant="primary" onClick={goToPending}>
            <ArrowDown className="h-3.5 w-3.5" /> 去逐项确认
          </Button>
        </>
      }
    >
      <div className="space-y-2.5 text-[13px] leading-6">
        <p className="text-muted-foreground">
          本阶段产出里有 <span className="font-bold text-foreground">{ownPendingCount} 项</span>
          需要你拍板（决策项 / 需补真实资料）。这些只能由人确认，
          <span className="font-semibold text-foreground/90">AI 的自我声明不算确认</span>。
        </p>
        {(() => {
          const items = stage.pending_items || [];
          const shown = items.slice(0, 5);
          return (
            <>
              <ul className="space-y-1.5">
                {shown.map((p, i) => (
                  <li
                    key={`${p.text ?? ""}::${i}`}
                    className="flex items-start gap-2 rounded-lg border border-border bg-muted/40 px-2.5 py-1.5"
                  >
                    <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" />
                    <span className="min-w-0 flex-1 text-[12px] leading-5">{p.text}</span>
                    {p.needs_input && <Badge tone="warn" className="shrink-0">需填资料</Badge>}
                  </li>
                ))}
              </ul>
              {items.length > shown.length && (
                <p className="text-[12px] text-fg-3">
                  另有 {items.length - shown.length} 项，去正文「待确认事项」章节里逐条处理。
                </p>
              )}
            </>
          );
        })()}
      </div>
    </Modal>
  );
}

/** 「直接确认（不运行）」二次确认（confirm_without_run 阶段，如 build） */
export function StageExtConfirmDialog({ open, onClose, stage, onConfirm }: {
  open: boolean;
  onClose: () => void;
  stage: StageInfo;
  onConfirm: () => void;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title={stage.has_draft ? "直接确认（不重跑）？" : "直接确认（未运行）？"}
      description={`「${stageLabel(stage)}」${stage.has_draft ? "已在 forge 内运行过产出" : "尚未在 forge 内运行"}`}
      width="max-w-md"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>取消</Button>
          <Button size="sm" variant="ok" onClick={onConfirm}>
            <Check className="h-3.5 w-3.5" /> 确认并解锁下一阶段
          </Button>
        </>
      }
    >
      <p className="text-[13px] leading-6 text-foreground/90">
        {stage.has_draft
          ? "本阶段已在 forge 内运行并产生过产出。若你已确认该产出无需修改、或已通过外部工具完成，可直接确认解锁下一阶段，无需重新运行。"
          : "若你已通过外部工具（如本地 Claude Code 会话 / IDE）完成本阶段工作，可在此直接确认；确认后本阶段标记为「已确认（外部完成）」，并解锁下一阶段。"}
      </p>
      <p className="mt-2 text-[12px] leading-6 text-muted-foreground">
        {stage.has_draft
          ? "如仍需修改，请关闭本弹窗并点击「运行」重新执行本阶段。"
          : "如尚未完成，请关闭本弹窗并点击「运行」，由 forge 执行本阶段。"}
      </p>
    </Modal>
  );
}

/** 采纳修复确认：明确「将严格按建议在真实代码库修改本项文件」，再执行 */
export function StageAdoptConfirmDialog({ open, onClose, adoptBusy, adoptTarget, confirmAdopt }: {
  open: boolean;
  onClose: () => void;
  adoptBusy: boolean;
  adoptTarget: ReviewFinding | null;
  confirmAdopt: () => void;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="采纳并修复该评审发现？"
      description="将严格按建议修改代码，仅限该发现涉及的真实文件"
      width="max-w-lg"
      footer={
        <>
          <Button size="sm" variant="ghost" disabled={adoptBusy} onClick={onClose}>取消</Button>
          <Button size="sm" variant="primary" disabled={adoptBusy} onClick={confirmAdopt}>
            <Wrench className="h-3.5 w-3.5" /> {adoptBusy ? "修复中…" : "采纳修复"}
          </Button>
        </>
      }
    >
      {adoptTarget && (
        <div className="space-y-2 text-[13px] leading-6">
          <div className="text-[11px]"><span className="font-bold text-foreground/70">文件：</span><code className="text-brand">{adoptTarget.file || "（报告未指明，修复时将先定位）"}</code></div>
          <div><span className="font-bold text-foreground/70">问题：</span>{adoptTarget.description}</div>
          <div><span className="font-bold text-foreground/70">建议：</span>{adoptTarget.suggestion}</div>
          <p className="rounded-lg bg-amber-50/60 border border-amber-300/60 px-3 py-2 text-[12px] text-amber-800">
            ⚠️ 该操作会直接修改真实代码库中的对应文件，且只允许改该发现涉及的代码（严格范围受限）。
            请确认你已了解改动影响；如有未提交的工作，建议先提交或 stash。
          </p>
        </div>
      )}
    </Modal>
  );
}
