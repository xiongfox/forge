import { useMemo } from "react";
import { Mermaid } from "./Mermaid";
import { buildPipelineFlowchart } from "../lib/stageView";
import { buildCanvasModel } from "../lib/pipelineCanvas";
import { SEMANTIC_EDGE_DESC } from "../lib/stageView";
import type { StageInfo } from "../lib/api";

/**
 * 右侧「流程画布」视图：把阶段依赖画成拓扑图。
 *
 * 与列表视图的分工：
 * - 列表视图回答「现在轮到谁、每个阶段是什么状态」（读单点状态）；
 * - 画布视图回答「这些阶段彼此怎么依赖、哪里断了、该退回哪里」（读结构）。
 *
 * 画布上画三种线：
 * ① 实线箭头 = 依赖（A→B，B 依赖 A），颜色按**下游**状态上色（卡点一眼可见）；
 * ② 红色虚线 = 运行失败回流（B 失败 → 回到上游 A 重做）；
 * ③ 琥珀虚线 = 门禁打回（B 被上游门禁拦住 → 回到 A 解锁）。
 *
 * ②③ 绝不能合并成一种「失败」：一个是执行侧问题、一个是门禁侧问题，
 * 要做的事完全不同（重做 vs 解锁）。
 */
export function StageCanvas({
  stages,
  runningStageId = null,
  runningStageIds,
}: {
  stages: StageInfo[];
  runningStageId?: string | null;
  runningStageIds?: readonly string[];
}) {
  const model = useMemo(
    () => buildCanvasModel(stages, { runningStageId, runningStageIds }),
    [stages, runningStageId, runningStageIds],
  );

  // 画布用 TB（自上而下）：这一栏是竖直窄栏，纵向排布比横向更省宽度。
  const chart = useMemo(() => {
    const { chart: src } = buildPipelineFlowchart(
      model.nodes.map((n) => ({
        id: n.id,
        label: n.label,
        status: n.status,
        input_doc_types: n.upstream,
      })),
      { direction: "TB", semanticEdges: model.semanticEdges },
    );
    return src;
  }, [model]);

  if (!stages.length) {
    return (
      <p className="p-3 text-[12px] leading-5 text-muted-foreground">
        该需求暂无环节，无法绘制流程画布。
      </p>
    );
  }

  return (
    <div className="flex flex-col gap-2 p-2">
      <div className="text-[12px] font-bold text-foreground">流程画布</div>
      <p className="text-[11px] leading-4 text-muted-foreground">
        实线＝依赖关系，虚线＝需要往回走。点节点切换环节请切到「列表」视图。
      </p>

      <div className="rounded-lg border border-border bg-card p-1 overflow-hidden">
        <Mermaid chart={chart} />
      </div>

      {/* 图例：常驻。颜色之外必须有文字说明——深浅两套主题、屏幕与打印、
          色觉差异用户都只靠色相时完全读不出状态。 */}
      <div className="rounded-lg border border-border bg-card px-2.5 py-2 space-y-1.5">
        <div className="text-[11px] font-bold text-foreground">图例</div>
        <ul className="space-y-1 text-[11px] leading-4 text-muted-foreground">
          <li className="flex items-start gap-1.5">
            <span className="mt-[3px] inline-block w-4 shrink-0 border-t-2 border-brand" aria-hidden="true" />
            <span>实线箭头：依赖（下游阶段依赖上游阶段）</span>
          </li>
          <li className="flex items-start gap-1.5">
            <span className="mt-[3px] inline-block w-4 shrink-0 border-t-2 border-dashed border-bad" aria-hidden="true" />
            <span>红色虚线：{SEMANTIC_EDGE_DESC.rerun}</span>
          </li>
          <li className="flex items-start gap-1.5">
            <span className="mt-[3px] inline-block w-4 shrink-0 border-t-2 border-dashed border-warn" aria-hidden="true" />
            <span>琥珀虚线：{SEMANTIC_EDGE_DESC.gate}</span>
          </li>
          <li className="flex items-start gap-1.5">
            <span className="mt-[3px] inline-block w-4 shrink-0 text-center font-bold text-foreground" aria-hidden="true">⛔⚠✕</span>
            <span>节点前缀符号：⛔ 待上游 · ⚠ 运行失败 · ✕ 已驳回（颜色之外的第二编码）</span>
          </li>
        </ul>
      </div>
    </div>
  );
}
