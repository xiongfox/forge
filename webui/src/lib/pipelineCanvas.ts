/**
 * 右侧「流程画布」的模型层：把阶段列表 + 运行留痕，换算成一张可读的拓扑图。
 *
 * 为什么要有这一层：右侧那一栏长期是一个 212px 的**线性竖直步进器**——它按
 * 「阶段在流程里的先后顺序」排，只能表达一条链。一旦需求编排成 DAG（一阶段并两阶段、
 * 两阶段汇合），步进器就会把分支画成一条假的直线，看图的人根本不知道谁依赖谁。
 * 而真正的依赖关系一直都在数据里（`StageInfo.input_doc_types` 就是上游阶段 id 列表），
 * 缺的只是一个把它画出来的视图。
 *
 * 两条设计红线：
 * ① **依赖边与返工边必须分开**。依赖边是正向的（A→B＝B 依赖 A），返工边是反向的
 *    （B→A＝B 出问题要退回 A）。两者混画必然被误读，所以语义边单独用虚线 + 文字标签
 *    + 独立配色（见 lib/stageView.ts 的 SemanticEdge）。
 * ② **状态不能只靠颜色**。8 态里有三态（已停用 / 待上游 / 待运行）底色完全相同，
 *    只靠颜色区分不达 WCAG 非色彩信息要求，所以节点标签额外带一个符号标记。
 */

import { deriveStageState } from "./stageState";
import { stageLabel, type FlowStatus, type SemanticEdge } from "./stageView";
import type { StageInfo } from "./api";

/** 画布节点的额外信息：符号标记 + 该节点被回流 / 打回的原因，供 tooltip 与图例使用。 */
export interface CanvasNode {
  id: string;
  /** 节点显示文本（已带符号标记） */
  label: string;
  /** 节点底色档（复用 mermaid 五档配色） */
  status: FlowStatus;
  /** 符号标记：颜色之外的第二编码通道 */
  marker: string;
  /** 标记的说明（tooltip） */
  markerHint: string;
  order: number;
  /** 上游阶段 id 列表（依赖边的来源） */
  upstream: string[];
}

export interface CanvasModel {
  nodes: CanvasNode[];
  /** 返工 / 门禁打回两类语义边 */
  semanticEdges: SemanticEdge[];
  /** 存在回流边（执行失败）的节点 id 集合 */
  rerunNodes: string[];
  /** 存在打回边（门禁拦截）的节点 id 集合 */
  gateNodes: string[];
}

/**
 * 8 态 → mermaid 五档配色。语义保持单一事实源：颜色仍由 lib/stageView.ts 的
 * STYLE_LIGHT / STYLE_DARK 决定，这里只做「状态 → 档位」的一次映射。
 */
function toFlowStatus(key: ReturnType<typeof deriveStageState>["key"]): FlowStatus {
  switch (key) {
    case "confirmed": return "confirmed";
    case "running": return "running";
    case "pending_confirm": return "draft";
    // 已驳回与需重跑同属「产出不可用」，共用红色档（列表里仍各说各的状态名）
    case "stale":
    case "rejected": return "stale";
    default: return "pending";
  }
}

/**
 * 非色彩编码：给「光看颜色分不出来」的状态补一个符号。
 * 灰档的三态（已停用 / 待上游 / 待运行）底色完全一样，全靠颜色等于没区分。
 */
const STATE_MARKER: Record<string, { marker: string; hint: string }> = {
  disabled: { marker: "⊘", hint: "已停用" },
  blocked_upstream: { marker: "⛔", hint: "被上游门禁拦住" },
  pending_run: { marker: "○", hint: "待运行" },
  pending_confirm: { marker: "?", hint: "草稿待确认" },
  rejected: { marker: "✕", hint: "已驳回" },
  stale: { marker: "↻", hint: "需重跑" },
  running: { marker: "◐", hint: "运行中" },
  confirmed: { marker: "✓", hint: "已确认" },
};

/**
 * 从阶段列表构建画布模型。
 *
 * 语义边的来源（两类的判据必须互斥且可解释）：
 * - **回流（rerun）**：该阶段最近一次运行**失败 / 被中断** → 需要回到上游重做。
 *   判据走 lib/runStatus.ts 的 runNotice（失败 / 中断 / 被拦截的唯一口径），
 *   不在这里另判一次「失败」。
 * - **打回（gate）**：该阶段被**上游门禁**拦住（blocked_upstream）→ 回到上游解锁。
 *   判据走 lib/stageState.ts 的 8 态派生，不自己拼 runnable / gate_missing。
 */
export function buildCanvasModel(
  stages: StageInfo[],
  ctx: { runningStageId?: string | null; runningStageIds?: readonly string[] } = {},
): CanvasModel {
  const nodes: CanvasNode[] = [];
  const semanticEdges: SemanticEdge[] = [];
  const rerunNodes = new Set<string>();
  const gateNodes = new Set<string>();

  for (const s of stages) {
    const state = deriveStageState(s, {
      runningStageId: ctx.runningStageId ?? null,
      runningStageIds: ctx.runningStageIds,
    });
    // 运行留痕（失败 / 中断 / 被拦截）与 8 态正交：只影响标记与回流边，不改写产出状态。
    const failed = s.last_run?.result === "failed" || s.last_run?.result === "interrupted";
    const blocked = s.last_run?.result === "blocked";

    let marker = STATE_MARKER[state.key]?.marker ?? "";
    let hint = STATE_MARKER[state.key]?.hint ?? state.label;
    if (failed) {
      marker = "⚠";
      hint = s.last_run?.result === "interrupted" ? "上次运行被中断" : "上次运行失败";
    } else if (blocked) {
      marker = "⊘";
      hint = "上次运行被拦截";
    }

    const name = stageLabel(s);
    // 上游列表：input_doc_types 存的就是上游阶段 id
    const ups = (s.input_doc_types ?? []).filter((u) => u !== s.id);

    nodes.push({
      id: s.id,
      label: marker ? `${marker} ${name}` : name,
      status: toFlowStatus(state.key),
      marker,
      markerHint: hint,
      order: s.order,
      upstream: ups,
    });

    if (failed) {
      rerunNodes.add(s.id);
      for (const up of ups) {
        semanticEdges.push({ from: s.id, to: up, kind: "rerun" });
      }
    }
    if (state.key === "blocked_upstream") {
      gateNodes.add(s.id);
      for (const up of ups) {
        semanticEdges.push({ from: s.id, to: up, kind: "gate" });
      }
    }
  }

  return {
    nodes,
    semanticEdges,
    rerunNodes: [...rerunNodes],
    gateNodes: [...gateNodes],
  };
}
