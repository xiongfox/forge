import type { StageInfo, CodebaseBinding } from "./api";

/**
 * 阶段看板的「派生视图」纯函数（G10 第三步）。
 *
 * 原来这些计算内联在 App 组件体里（IIFE + 三段 find），既没法单测，也只能在
 * 渲染期求值。抽成纯函数后：输入显式（stages / 选中 / 运行态），输出确定，
 * 组件体只剩下组合与 JSX。
 */

/** 胶囊系统条的状态语义：绿=全部完成 / 蓝=进行中 / 灰=等待执行 */
export type SystemStatus = "done" | "running" | "waiting";

/**
 * 流程当前所处环节：第一个「未确认」阶段；全部完成则落到最后阶段。
 */
export function pickCurrentStage(stages: StageInfo[]): StageInfo | null {
  return stages.find((s) => s.status !== "confirmed")
    || (stages.length ? stages[stages.length - 1] : null);
}

/**
 * 中间看板正在展示的环节：显式选择（viewingStage）优先，否则落到当前环节，
 * 再兜底第一阶段。都取不到（无阶段）时返回 null。
 */
export function pickActiveStage(
  stages: StageInfo[],
  viewingStage: string | null,
  currentStageId: string | null,
): StageInfo | null {
  return stages.find((s) => s.id === (viewingStage || currentStageId)) || stages[0] || null;
}

/** 当前环节在流程中的位置与相邻环节（用于「上一环节 / 下一环节」导航条） */
export function stageNeighbors(stages: StageInfo[], activeStage: StageInfo | null) {
  const activeIdx = activeStage ? stages.findIndex((s) => s.id === activeStage.id) : -1;
  return {
    activeIdx,
    prevStage: activeIdx > 0 ? stages[activeIdx - 1] : null,
    nextStage: activeIdx >= 0 && activeIdx < stages.length - 1 ? stages[activeIdx + 1] : null,
  };
}

/**
 * 胶囊系统条的执行状态：每个代码库（=系统）的进度，驱动胶囊配色。
 *
 * 阶段是「按系统」运行的（运行时带上 codebase_id 并随产出落库），因此归属该系统的阶段
 * 数量与完成度即为该系统进度：
 *   waiting 灰色 —— 该系统一个阶段都还没跑
 *   running 蓝色 —— 已开跑但未全部确认（含正在运行、草稿未确认、上游变更待重跑）
 *   done    绿色 —— 全部阶段均已确认且无待重跑
 *
 * 阶段产出已按 (需求, 阶段, 系统) 独立落库，/api/stages 返回的 stages 是「聚焦系统」
 * 视角，无法据此推算其它系统进度，故优先采用后端按全量状态算好的 codebaseStatuses；
 * 后端未给出时回落到本地按 stages 粗算（仅对当前系统可信）。
 */
export function buildSystemStatuses(params: {
  codebases: CodebaseBinding[];
  codebaseStatuses: Record<string, SystemStatus>;
  stages: StageInfo[];
  runningStage: string | null;
  currentCodebaseId: string | null;
}): Record<string, SystemStatus> {
  const { codebases, codebaseStatuses, stages, runningStage, currentCodebaseId } = params;
  const out: Record<string, SystemStatus> = {};
  for (const cb of codebases) {
    let s: SystemStatus | undefined = codebaseStatuses[cb.id];
    if (!s) {
      const scoped = stages.filter((x) => !x.codebase_id || x.codebase_id === cb.id);
      s = scoped.length === 0 ? "waiting"
        : (stages.length > 0 && scoped.every((x) => x.status === "confirmed" && !x.stale)
          ? "done" : "running");
    }
    // 正在运行且作用域正是本系统：产出尚未落库也应显示「进行中」
    if (s === "waiting" && !!runningStage && currentCodebaseId === cb.id) s = "running";
    out[cb.id] = s;
  }
  return out;
}

/**
 * 切换系统作用域后看板主体现状：当前展示阶段的产出不归属当前选中系统时，看板应清空
 * （显示空态 + 提示基于本系统运行），而非残留上一个系统的产出。
 *
 * 仅在产出「明确归属另一个系统」时才清空（activeStageCb 非空且不等于当前系统）。
 * 旧数据 / 无系统共享记录（codebase_id 为 null）不清空——后端聚焦视角已把它作为
 * 本系统兜底返回，一刀切隐藏会让升级前的既有产出凭空消失。
 */
export function isScopeMismatch(
  currentCodebaseId: string | null,
  activeStage: StageInfo | null,
): boolean {
  const activeStageCb = activeStage?.codebase_id ?? null;
  return !!currentCodebaseId && !!activeStageCb && activeStageCb !== currentCodebaseId;
}
