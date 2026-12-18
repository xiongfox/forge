import type { ComponentProps } from "react";
import { Modal } from "../ui";
import { InteractionLedgerPanel } from "../InteractionLedgerPanel";
import type { InteractionLedger, StageInfo } from "../../lib/api";

/**
 * 跨系统交互契约台账弹窗（需求级虚拟阶段）。
 *
 * 台账由各系统 Research 的「跨代码库数据交互」章节归并而来，不归属任何单一系统；
 * 条目确认后 plan / design 方可继续。条目操作较多，统一以 actions 传入，避免 9 个平铺 props。
 */

/**
 * 台账条目操作集合。直接从 InteractionLedgerPanel 的 props 派生，避免两侧签名各写一份
 * 后悄悄漂移（此前 onDeleteEntry/onResolveEntry 的参数个数就不一致）。
 */
export type LedgerActions = Pick<
  ComponentProps<typeof InteractionLedgerPanel>,
  | "onConfirm" | "onReingest" | "onRebuild" | "onClear"
  | "onDeleteEntry" | "onConfirmEntry" | "onResolveEntry" | "onMergeEntry"
  | "onEditEntry" | "onRejudge" | "onPromoteCandidate" | "onDismissCandidate" | "onSetScope"
  | "onScanUnregistered" | "onDecideUnregistered"
>;

export function InteractionLedgerDialog({
  open, onClose, ledger, busy, stages, actions,
}: {
  open: boolean;
  onClose: () => void;
  ledger: InteractionLedger | null;
  busy: boolean;
  stages: StageInfo[];
  actions: LedgerActions;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="跨系统交互契约台账"
      description="由各系统 Research 的「跨代码库数据交互」章节归并而来，条目确认后 plan / design 方可继续；不归属任何单一系统。"
      width="max-w-5xl"
    >
      {ledger ? (
        <InteractionLedgerPanel
          data={ledger}
          busy={busy}
          stages={stages}
          onConfirm={actions.onConfirm}
          onReingest={actions.onReingest}
          onRebuild={actions.onRebuild}
          onClear={actions.onClear}
          onDeleteEntry={actions.onDeleteEntry}
          onConfirmEntry={actions.onConfirmEntry}
          onResolveEntry={actions.onResolveEntry}
          onMergeEntry={actions.onMergeEntry}
          onEditEntry={actions.onEditEntry}
          onRejudge={actions.onRejudge}
          onPromoteCandidate={actions.onPromoteCandidate}
          onDismissCandidate={actions.onDismissCandidate}
          onSetScope={actions.onSetScope}
          onScanUnregistered={actions.onScanUnregistered}
          onDecideUnregistered={actions.onDecideUnregistered}
        />
      ) : (
        <p className="text-[13px] text-muted-foreground">加载中…</p>
      )}
    </Modal>
  );
}
