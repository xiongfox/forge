import { Eraser } from "lucide-react";
import { Modal, Button } from "../ui";

/**
 * 「重置需求」确认弹窗（系统打磨期入口）。
 *
 * 由左侧需求卡片上的重置按钮触发，目标需求可能与当前选中需求不同（resetTargetId 独立于
 * selectedId）。本组件只负责说明与二次确认，真正的重置调用与后续刷新在调用方。
 */
export function ResetRequirementDialog({
  open, name, busy, canReset, onClose, onReset,
}: {
  open: boolean;
  /** 目标需求名称（缺失时调用方退回传 id） */
  name: string;
  busy: boolean;
  /** 是否已确定目标需求（未确定时禁用按钮，避免误清） */
  canReset: boolean;
  onClose: () => void;
  onReset: () => void;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="重置需求"
      description={name}
      width="max-w-lg"
    >
      <div className="flex flex-col gap-3">
        <div className="rounded-lg border border-rose-300 bg-rose-50 px-3.5 py-3">
          <div className="flex items-center gap-1.5 text-[13px] font-semibold text-rose-700">
            <Eraser className="h-4 w-4" /> 重置需求
          </div>
          <p className="mt-1.5 text-[12px] leading-relaxed text-rose-700/90">
            将清空该需求<strong>全部六个阶段</strong>的产出文档（含各自的待确认事项与已确认事项）、
            <strong>跨系统交互契约台账</strong>（条目 / 候选 / 旧归档一并删除，不保留「待重建」状态）、
            以及<strong>评审范围待确认事项</strong>，并把<strong>需求状态</strong>一并回到「未开始 / 待运行」。
          </p>
          <p className="mt-1.5 text-[12px] leading-relaxed text-rose-700/80">
            保留项：代码库绑定、阶段提示词配置、需求原文。
          </p>
          <Button
            size="sm"
            variant="destructive"
            className="mt-3"
            disabled={busy || !canReset}
            onClick={onReset}
          >
            {busy ? "重置中…" : "重置需求"}
          </Button>
        </div>
        <p className="text-[11px] text-muted-foreground">
          提示：若只想重置跨系统契约台账（保留各阶段产出），请在「跨系统交互契约台账」弹窗里用「清空台账」。
        </p>
      </div>
    </Modal>
  );
}
