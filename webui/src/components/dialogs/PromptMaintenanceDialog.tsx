import { Modal } from "../ui";
import { PromptPanel } from "../PromptPanel";
import { cn } from "../../lib/utils";

/**
 * 全局阶段提示词维护弹窗（顶栏「提示词」入口，无需选中需求）。
 *
 * 阶段胶囊来自 /api/pipeline；选中阶段后内嵌 PromptPanel 做「查看 → 编辑 → 保存」，
 * 自定义提示词对该阶段后续运行立即生效。
 */

export type PipelineStage = { id: string; order: number; name: string };

export function PromptMaintenanceDialog({
  open, onClose, pipeline, stageId, stageName, onSelectStage,
}: {
  open: boolean;
  onClose: () => void;
  pipeline: PipelineStage[];
  stageId: string | null;
  stageName: string;
  onSelectStage: (id: string) => void;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="阶段提示词维护"
      description="选择阶段 → 编辑提示词 → 保存；自定义后运行该阶段立即生效"
      width="max-w-3xl"
    >
      <div className="space-y-3">
        <div className="flex items-center gap-2 flex-wrap">
          {pipeline.map((s) => (
            <button
              key={s.id}
              onClick={() => onSelectStage(s.id)}
              className={cn(
                "px-3 py-1.5 rounded-full text-[12px] font-semibold border transition",
                stageId === s.id
                  ? "bg-brand text-brand-foreground border-brand"
                  : "bg-muted text-muted-foreground border-transparent hover:border-border"
              )}
            >
              {s.order}. {s.name.split(" · ")[0]}
            </button>
          ))}
          {pipeline.length === 0 && <span className="text-xs text-muted-foreground">加载阶段定义…</span>}
        </div>
        {stageId && <PromptPanel stageId={stageId} stageName={stageName} defaultOpen />}
      </div>
    </Modal>
  );
}
