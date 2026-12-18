/**
 * 阶段主状态的「唯一事实源」。
 *
 * 背景：自定义管道 + 多代码库绑定后，同一个阶段同时叠了五个正交维度
 *  ① 启用态（管道定义层，需求级）② 运行态（SSE，按阶段 × 系统）
 *  ③ stale（上游 / 需求变更 → 需重跑）④ 门禁（runnable + gate_missing）
 *  ⑤ 系统作用域（codebase_id）
 * 过去各处自行组合：STATUS_META（草稿待确认 / 已驳回）、StageStepper 的 SHORT_LABEL
 * （草稿 / 驳回）、StageCard 运行时覆盖「进行中」、stale 徽标却仍把连接线画绿并计入
 * confirmed/total、pickCurrentStage 只认 status !== "confirmed"……同一阶段在不同位置
 * 出现不同文案与不同完成判定。
 *
 * 本模块把「主状态」收敛成 8 个互斥值，按固定优先级命中即停；任何 UI 一律用
 * deriveStageState() 取文案 / 色档 / 完成判定，不再自行拼组合条件。
 * 门禁原因、待确认事项数、版本、负责人、证据等属于「修饰信息层」，由各面板单独展示，
 * 不改写主状态名（见 stageStateTooltip）。
 *
 * 三层聚合方向（P0 前端口径）：
 *  阶段级：n = countsAsConfirmed 的阶段数（只有「已确认」计入）
 *  系统级：done = 该系统全部阶段 isDone（stale / 驳回 / 待确认均不算完成）
 *  需求级：按最慢系统——后端 summary 目前是「任一系统确认即确认」，属 P1 待评审，
 *          前端 deriveRequirementExec 只保证同一份 summary 在各处得到同一个结论。
 */

import { fmtDate } from "./utils";

/** 8 个互斥主状态，按优先级从高到低排列（命中即停） */
export type StageStateKey =
  | "disabled"
  | "stale"
  | "rejected"
  | "running"
  | "pending_confirm"
  | "blocked_upstream"
  | "confirmed"
  | "pending_run";

/** 五档语义色：中性 / 蓝 / 绿 / 琥珀 / 红。全站不再出现第六种状态色 */
export type StageTone = "neutral" | "blue" | "green" | "amber" | "red";

export interface StageStateInput {
  id: string;
  status: "pending" | "draft" | "confirmed" | "rejected";
  stale?: boolean;
  stale_reason?: string;
  stale_from?: string;
  runnable?: boolean;
  gate_missing?: string[];
  confirmed_at?: string;
}

export interface StageStateContext {
  /** 当前正在 SSE 运行的阶段 id（单阶段兼容口径） */
  runningStageId?: string | null;
  /** 并行运行时所有在跑阶段：每个阶段各自命中「运行中」，不互相覆盖。 */
  runningStageIds?: readonly string[];
  /** 管道定义层的停用标记。有效管道不返回停用阶段，此值供流程定制弹窗/未来矩阵视图传入 */
  disabled?: boolean;
}

export interface StageState {
  key: StageStateKey;
  /** 全站唯一主状态文案 */
  label: string;
  /** 右侧窄步骤条用的短标签 */
  shortLabel: string;
  tone: StageTone;
  badgeCls: string;
  /** 步骤条节点圆点配色（不含定位 / 尺寸类） */
  nodeCls: string;
  /** 连接线是否画绿：只有「已确认」为真，stale 不再沿用已确认的绿线 */
  lineDone: boolean;
  /** 是否计入 confirmed/total 的分子 */
  countsAsConfirmed: boolean;
  /** 是否视为「已完成」：驱动 pickCurrentStage 与系统级 done，stale / 驳回均不算 */
  isDone: boolean;
}

const STATE_META: Record<StageStateKey, { label: string; shortLabel: string; tone: StageTone }> = {
  disabled:         { label: "已停用",     shortLabel: "停用",   tone: "neutral" },
  // stale=红：与 stageView.ts 五档状态色（mermaid classDef / 图例 / 色点）逐值对齐——
  // 「同一状态=同一颜色」是 index.css 声明的全站纪律；此前徽标 amber 与流程图 red
  // 是同一状态两种色（2026-12-06 多维度评审 P1）。红留给 stale 与 rejected 两个
  // 「不能直接确认」的否定态；warn 黄只用于「可确认但有条件」的提示语义。
  stale:            { label: "需重跑",     shortLabel: "需重跑", tone: "red" },
  rejected:         { label: "已驳回",     shortLabel: "驳回",   tone: "red" },
  running:          { label: "运行中",     shortLabel: "运行中", tone: "blue" },
  pending_confirm:  { label: "草稿待确认", shortLabel: "待确认", tone: "amber" },
  blocked_upstream: { label: "待上游",     shortLabel: "待上游", tone: "neutral" },
  confirmed:        { label: "已确认",     shortLabel: "已确认", tone: "green" },
  pending_run:      { label: "待运行",     shortLabel: "待运行", tone: "neutral" },
};

const TONE_BADGE: Record<StageTone, string> = {
  neutral: "bg-muted/50 text-muted-foreground border border-border",
  blue: "bg-brand text-brand-foreground",
  green: "bg-ok-soft text-ok",
  amber: "bg-warn-soft text-warn",
  red: "bg-bad-soft text-bad",
};

const TONE_NODE: Record<StageTone, string> = {
  neutral: "bg-card border-border text-muted-foreground",
  blue: "bg-brand text-brand-foreground border-brand current-node-ring animate-[breathe_2s_ease-in-out_infinite]",
  green: "bg-ok text-white border-ok",
  amber: "bg-warn-soft border-warn text-warn",
  red: "bg-bad-soft border-bad text-bad",
};

/**
 * 8 态优先级：已停用 > 需重跑 > 已驳回 > 运行中 > 待确认 > 待上游 > 已确认 > 待运行。
 * 「待上游」以 runnable=false 为准：后端 check_gate 把它置为不可运行的原因不止
 * gate_missing（如 review 范围未确认），只看 gate_missing 会漏判。
 */
export function deriveStageState(stage: StageStateInput, ctx: StageStateContext = {}): StageState {
  const running = ctx.runningStageId === stage.id || !!ctx.runningStageIds?.includes(stage.id);
  let key: StageStateKey;
  if (ctx.disabled) key = "disabled";
  else if (stage.stale) key = "stale";
  else if (stage.status === "rejected") key = "rejected";
  else if (running) key = "running";
  else if (stage.status === "draft") key = "pending_confirm";
  else if (stage.status === "pending" && stage.runnable === false) key = "blocked_upstream";
  else if (stage.status === "confirmed") key = "confirmed";
  else key = "pending_run";

  const meta = STATE_META[key];
  const done = key === "confirmed";
  return {
    key,
    label: meta.label,
    shortLabel: meta.shortLabel,
    tone: meta.tone,
    badgeCls: key === "running"
      ? `${TONE_BADGE.blue} animate-[breathe_2s_ease-in-out_infinite]`
      : TONE_BADGE[meta.tone],
    nodeCls: TONE_NODE[meta.tone],
    lineDone: done,
    countsAsConfirmed: done,
    isDone: done,
  };
}

/** 阶段级聚合：n/total 的分子只数「已确认」，stale / 驳回 / 待确认一律不计 */
export function countConfirmed(
  stages: StageStateInput[],
  ctx: StageStateContext = {},
): number {
  return stages.filter((s) => deriveStageState(s, ctx).countsAsConfirmed).length;
}

export function stageProgress(stages: StageStateInput[], ctx: StageStateContext = {}) {
  const total = stages.length;
  const confirmed = countConfirmed(stages, ctx);
  return { confirmed, total, pct: total ? Math.round((confirmed / total) * 100) : 0 };
}

export function isStageDone(stage: StageStateInput, ctx: StageStateContext = {}): boolean {
  return deriveStageState(stage, ctx).isDone;
}

/**
 * 修饰信息层：只补足「为什么是这个状态」，绝不改写主状态名。
 * 门禁原因 / stale 来源 / 确认时间都是附加说明，供 title / tooltip 使用。
 */
export function stageStateTooltip(stage: StageStateInput, state?: StageState): string {
  const st = state || deriveStageState(stage);
  const extra: string[] = [];
  if (st.key === "stale") {
    extra.push(stage.stale_reason
      ? stage.stale_reason.replace(/。.*/, "")
      : `上游（${stage.stale_from || "未知"}）已变更`);
  }
  if (st.key === "blocked_upstream" && stage.gate_missing?.length) {
    extra.push(`需先确认上游：${stage.gate_missing.join("、")}`);
  }
  if (st.key === "confirmed" && stage.confirmed_at) {
    extra.push(`确认于 ${fmtDate(stage.confirmed_at)}`);
  }
  return extra.length ? `${st.label} · ${extra.join(" · ")}` : st.label;
}

/** 需求级执行态（侧栏卡片 / 顶栏计数共用）。输入来自后端 summary，P1 改最慢系统前口径不变 */
export type RequirementExec = "todo" | "doing" | "done" | "error";

export interface RequirementExecInput {
  last_status?: string | null;
  stale_count?: number;
  total: number;
  confirmed: number;
  in_progress?: boolean;
}

export function deriveRequirementExec(
  s: RequirementExecInput,
): { key: RequirementExec; label: string } {
  if (s.last_status === "rejected") return { key: "error", label: "已驳回" };
  if ((s.stale_count ?? 0) > 0) return { key: "error", label: "需重跑" };
  if (s.total > 0 && s.confirmed >= s.total) return { key: "done", label: "已完成" };
  if (s.confirmed > 0 || s.in_progress) return { key: "doing", label: "进行中" };
  return { key: "todo", label: "未开始" };
}
