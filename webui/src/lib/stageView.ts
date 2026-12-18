import type { StageInfo, CodebaseBinding } from "./api";
import { isStageDone } from "./stageState";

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
 * 流程当前所处环节：第一个「未完成」阶段；全部完成则落到最后阶段。
 *
 * 口径与 lib/stageState.ts 的 8 态一致：只有「已确认」算完成。
 * 旧实现只判 status !== "confirmed"，于是 status=confirmed 但 stale（需重跑）的阶段
 * 会被当成已完成直接跳过，当前环节错误地落到下游；已驳回同理。
 */
export function pickCurrentStage(stages: StageInfo[]): StageInfo | null {
  return stages.find((s) => !isStageDone(s))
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
  runningStageIds?: readonly string[];
  currentCodebaseId: string | null;
}): Record<string, SystemStatus> {
  const { codebases, codebaseStatuses, stages, runningStage, runningStageIds, currentCodebaseId } = params;
  const out: Record<string, SystemStatus> = {};
  for (const cb of codebases) {
    let s: SystemStatus | undefined = codebaseStatuses[cb.id];
    if (!s) {
      const scoped = stages.filter((x) => !x.codebase_id || x.codebase_id === cb.id);
      s = scoped.length === 0 ? "waiting"
        : (stages.length > 0 && scoped.every((x) => isStageDone(x))
          ? "done" : "running");
    }
    // 正在运行且作用域正是本系统：产出尚未落库也应显示「进行中」
    if (s === "waiting" && currentCodebaseId === cb.id
      && (!!runningStage || !!runningStageIds?.length)) s = "running";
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

/**
 * 并行运行（跨系统扇出）里单个系统的进度语义。
 * idle = 本次并行未在该系统上产生运行（从未跑 / 被门禁拦下且未启动）。
 */
export type ParallelRunStatus = "idle" | "running" | "done" | "error" | "blocked";

export interface ParallelSystemChip {
  id: string;
  name: string;
  status: ParallelRunStatus;
  label: string;
}

const PARALLEL_STATUS_LABEL: Record<ParallelRunStatus, string> = {
  idle: "未运行",
  running: "运行中",
  done: "完成",
  error: "失败",
  blocked: "门禁拦截",
};

/**
 * 后端状态 → 胶囊语义。
 *
 * 两个数据源的状态词表**不同**：旧的本地运行会话回 `running/done/error/blocked`，
 * 而 Agent 任务（并行组 / 扇出改走任务通道后的权威来源）回
 * `pending/claimed/running/done/failed/blocked/cancelled/interrupted`。
 * 少一张映射表，`pending`/`claimed` 会落进「未知 → idle」，真并行时胶囊显示「未运行」、
 * 「停止全部」入口也不出现——等于把修好的并行又藏起来。
 *
 * `cancelled` 归 idle：它既不是完成也不是失败，而 `ParallelRunStatus` 是闭集（新增取值
 * 会漏配色），系统确实没在跑、也没产出，按未运行呈现并靠 tooltip 的 error 说明。
 */
const PARALLEL_STATUS_ALIAS: Record<string, ParallelRunStatus> = {
  idle: "idle",
  // 旧会话态
  running: "running",
  done: "done",
  error: "error",
  blocked: "blocked",
  // Agent 任务态
  pending: "running",
  claimed: "running",
  failed: "error",
  interrupted: "error",
  cancelled: "idle",
};

/**
 * 阶段卡片上的「并行进度」逐系统条目。
 *
 * 两条展示纪律：
 * - 只有 >=2 个绑定系统才谈得上并行（单系统与普通「运行」等价，多一排状态只是噪音）；
 * - 仅在存在并行活动（任一系统非 idle）时返回条目——否则单系统日常运行会平白多出一排灰点。
 *
 * 状态取值来自后端 `/status/all` 的 Agent 任务表；经 `PARALLEL_STATUS_ALIAS` 把任务态
 * （pending / claimed / failed / interrupted / cancelled 等）与历史会话态词表统一归一到
 * 展示态；真·未知取值一律按 idle 处理（后端新增状态不应让前端崩或误显示为「完成」）。
 */
export function parallelSystemChips(
  codebases: CodebaseBinding[] | undefined,
  systemRuns: Record<string, { status?: string }> | undefined,
): ParallelSystemChip[] {
  const cbs = codebases || [];
  if (cbs.length < 2) return [];
  // 先把状态归一化，再据归一化结果判断「是否存在并行活动」——否则未知状态会在
  // 「算不算活动」与「最终怎么显示」两处得出不一致的结论。
  const rows = cbs.map((c) => {
    const raw = String(systemRuns?.[c.id]?.status || "idle").toLowerCase();
    const status: ParallelRunStatus = PARALLEL_STATUS_ALIAS[raw] ?? "idle";
    return { id: c.id, name: c.name, status, label: PARALLEL_STATUS_LABEL[status] };
  });
  return rows.some((r) => r.status !== "idle") ? rows : [];
}

/**
 * 阶段展示名（全站唯一口径）：统一用中文 label；label 缺失时回落 name 的中文部分
 * （name 形如 "Research · 需求调研"，split(" · ")[1] 即中文），再兜底用 id。
 *
 * 历史各处对 name 的截取方式不一（步骤条取英文 split[0]、右侧步骤条取中文 split[1]、
 * 阶段卡用全名），导致同一流程里既出现英文又出现「中英混排」。统一走本函数后，
 * 步骤条 / 侧栏管道条 / 阶段卡 / 提示词弹窗 的环节命名体例完全一致。
 */
export function stageLabel(
  stage: { id: string; name?: string; label?: string } | null | undefined,
): string {
  if (!stage) return "";
  const lbl = stage.label;
  if (lbl && lbl.trim()) return lbl.trim();
  const nm = stage.name || "";
  if (nm.includes(" · ")) return nm.split(" · ")[1] || nm;
  return nm || stage.id;
}

/**
 * 编排面板的泳道分组：把「按拓扑序排列的阶段列表」折叠成「同层泳道」。
 *
 * 分组规则：相邻且 `layer` 相同的阶段并成一段（同层 = 上游相同 / 互不为上游，
 * 可以同时运行）。`layer` 缺失时回落到 `parallel` 标记（旧数据 / 单测桩）。
 * 层号允许回退（`needs=[]` 的阶段排得再靠后也属于第 0 层），因此同一层可能在
 * 列表里出现多段——这是正确的图结构，不要为了「顺眼」把它们强行合并。
 */
export interface PipelineGroupMember {
  id: string;
  parallel?: boolean;
  layer?: number;
  /** 阶段是否**显式**声明过 `needs`（哪怕声明成 `[]`）；缺省 = 用户还没排依赖 */
  needs_declared?: boolean;
}

export interface PipelineStageGroup<T extends PipelineGroupMember> {
  /** 组首阶段 id（层内第一个阶段；串行段即该阶段自身） */
  head: string;
  /** 段内成员数 ≥2 才是真并行（同层兄弟） */
  parallel: boolean;
  /** 层号（同一段内恒定；缺失时用段内首个成员的 layer，再兜底 0） */
  layer: number;
  members: T[];
}

/**
 * 这一段要不要折成「并行泳道」（可整段一键起跑）。
 *
 * 判据不能只看 `layer > 0`：`needs` **没有默认依赖**（见 `pipeline_service.py`：
 * 「未声明即无上游」），所以管道刚建好时所有阶段都落在第 0 层。只认 `layer > 0`
 * 会让泳道在默认管道里永远不出现——连「并行运行本组」入口都点不到。
 *
 * 第 0 层要靠 `needs_declared` 区分两种含义完全不同的同层：
 * - 用户**显式**写了 `needs: []` → 「我就是要它第一层就跑」= 真并行，折泳道；
 * - 从未声明过 → 用户还没排依赖，此时把全部阶段折成一条大泳道纯属噪音，
 *   而且一次「并行运行本组」会把整条管道全放出去，逐行平铺才对。
 */
export function isParallelLane<T extends PipelineGroupMember>(
  g: PipelineStageGroup<T>,
): boolean {
  if (!g.parallel || g.members.length < 2) return false;
  if (g.layer > 0) return true;
  return g.members.every((m) => !!m.needs_declared);
}

export function groupPipelineStages<T extends PipelineGroupMember>(
  stages: T[],
): PipelineStageGroup<T>[] {
  const groups: PipelineStageGroup<T>[] = [];
  for (const s of stages) {
    const cur = groups[groups.length - 1];
    // 同层合并用 layer 判定；没有 layer 的旧数据回落到 parallel 标记
    const sameLayer = !!cur && s.layer !== undefined && cur.layer === s.layer;
    const legacyMerge = !!cur && s.layer === undefined && !!s.parallel;
    if (cur && (sameLayer || legacyMerge)) {
      cur.members.push(s);
      cur.parallel = true;
      continue;
    }
    groups.push({
      head: s.id,
      parallel: false,
      layer: s.layer ?? 0,
      members: [s],
    });
  }
  return groups;
}

/**
 * 把编排结果渲染成 mermaid flowchart 源码。
 *
 * 编排面板不再自己画 SVG，而是直接交给 mermaid：布局（dagre）、圆角节点、贝塞尔
 * 连线、箭头样式全部与文档里由 LLM 画出的流程图同源，视觉上完全一致，也不会出现
 * 「自家画法」与「文档画法」两套观感。本函数只负责「阶段列表 → 源码」的确定性映射，
 * 排版交给 mermaid，因此单测只需断言源码结构。
 *
 * 映射规则：
 * - 节点 key 统一成 `n0`/`n1`…：阶段 id 可能含 `-`、`.` 等 mermaid 不接受的字符；
 *   同时返回双向映射，供「点击节点 → 定位到对应阶段行」使用。
 * - 标签一律双引号包裹并把内部双引号换成单引号，避免中文标点触发词法错误。
 * - 只连「存在于本图且不等于自身」的上游；同一条边去重（多个下游汇合到同一上游时
 *   不会画出重复线）；再默认做一次传递约简（见下方注释），把「A 依赖 B、又依赖
 *   B 的前驱」这类冗余交叉线清掉。
 * - 节点按阶段进度上色（classDef）：已完成绿 / 运行中蓝 / 待确认黄 / 需重跑红 /
 *   未开始灰，暗色主题用深底浅字一套；看图即知流程跑到哪一步。
 * - `direction` 默认 LR：编排面板是横向布局，层数少宽度够，比 TB 更适合宽屏弹窗。
 */
export interface FlowStageInput {
  id: string;
  label?: string;
  name?: string;
  input_doc_types?: string[];
  /** 阶段整体进度：决定节点配色（不传按 pending 处理） */
  status?: FlowStatus;
}

/** 流程图节点的进度态（与后端 pipeline 视图回传的 status 对齐）。 */
export type FlowStatus = "pending" | "draft" | "confirmed" | "running" | "stale";

/** 进度 → mermaid 类名。类名不用中文，避免部分渲染器对非 ASCII class 的兼容问题。 */
const STATUS_CLASS: Record<FlowStatus, string> = {
  confirmed: "stConfirmed",
  running: "stRunning",
  draft: "stDraft",
  stale: "stStale",
  pending: "stPending",
};

/** 浅色主题：绿=已完成、蓝=运行中、黄=有草稿待确认、红=需重跑、灰=未开始。 */
const STYLE_LIGHT: Record<FlowStatus, string> = {
  confirmed: "fill:#dcfce7,stroke:#16a34a,stroke-width:2.2px,color:#14532d",
  running: "fill:#dbeafe,stroke:#2563eb,stroke-width:2.2px,color:#1e3a8a",
  draft: "fill:#fef9c3,stroke:#ca8a04,stroke-width:2.2px,color:#713f12",
  stale: "fill:#fee2e2,stroke:#dc2626,stroke-width:2.2px,color:#7f1d1d",
  // 与 index.css 的 --pending-line(#64748b) 及暗色表逐值对齐：旧值 #cbd5e1 让
  // 「图上 pending 浅灰描边 / 列表 pending 深灰描边」变成两种灰。
  pending: "fill:#f1f5f9,stroke:#64748b,stroke-width:2.2px,color:#475569",
};

/** 暗色主题：同一套语义，改成深底浅字，避免浅色块在暗背景上过曝。 */
const STYLE_DARK: Record<FlowStatus, string> = {
  confirmed: "fill:#052e16,stroke:#4ade80,stroke-width:2.2px,color:#dcfce7",
  running: "fill:#172554,stroke:#60a5fa,stroke-width:2.2px,color:#dbeafe",
  draft: "fill:#422006,stroke:#eab308,stroke-width:2.2px,color:#fef9c3",
  stale: "fill:#450a0a,stroke:#f87171,stroke-width:2.2px,color:#fee2e2",
  pending: "fill:#1e293b,stroke:#64748b,stroke-width:2.2px,color:#cbd5e1",
};

/**
 * 依赖边的颜色：与节点同一套语义，让「链条跑到哪一段」在线条上也读得出来。
 * 边是「通往某个阶段的依赖通道」，用**下游阶段**的状态上色——待确认是黄、已确认是绿、
 * 需重跑是红，一眼看出卡点在哪。
 */
const LINK_LIGHT: Record<FlowStatus, string> = {
  confirmed: "#16a34a",
  running: "#2563eb",
  draft: "#d97706",
  stale: "#dc2626",
  pending: "#94a3b8",
};

const LINK_DARK: Record<FlowStatus, string> = {
  confirmed: "#4ade80",
  running: "#60a5fa",
  draft: "#fbbf24",
  stale: "#f87171",
  pending: "#64748b",
};

/** 图例文案（弹窗里与节点配色一一对应）。 */
export const FLOW_STATUS_LABEL: Record<FlowStatus, string> = {
  confirmed: "已确认",
  running: "运行中",
  draft: "待确认",
  stale: "需重跑",
  pending: "未开始",
};

export interface PipelineFlowchart {
  /** 可直接交给 mermaid.render 的源码 */
  chart: string;
  /** 阶段 id → mermaid 节点 key（n0 / n1 …） */
  keyById: Record<string, string>;
  /** mermaid 节点 key → 阶段 id */
  idByKey: Record<string, string>;
}

/**
 * 语义边：依赖图之外的「反向」关系（回流 / 打回）。
 *
 * 为什么与普通依赖边分开：依赖边是**正向**的（A→B 表示「B 依赖 A」），
 * 而回流 / 打回是**返工**语义——「B 出了问题要回到 A 重做」。这两种边混在一起画，
 * 看图的人分不清「B 需要 A」还是「B 出问题要退回 A」，正是流程图最常见的误读。
 * 因此它们必须：① 用虚线（线型可辨）；② 带文字标签（语义自解释）；③ 用独立配色
 * （不复用依赖边的状态色）。
 *
 * 两类边的语义严格区分，不合并成一种「失败」：
 * - `rerun`：执行失败回流。上一次运行失败 / 中断 → 回到可返工的上游节点重做。
 * - `gate`：门禁打回。被上游门禁拦住（契约 / 章节未确认）→ 回到上游把门禁解开。
 */
export type SemanticEdgeKind = "rerun" | "gate";

export interface SemanticEdge {
  /** 出边阶段 id（出问题的那个） */
  from: string;
  /** 入边阶段 id（要回到的上游） */
  to: string;
  kind: SemanticEdgeKind;
  /** 边上的文字标签；缺省用 kind 的默认文案 */
  label?: string;
}

export const SEMANTIC_EDGE_LABEL: Record<SemanticEdgeKind, string> = {
  rerun: "回流",
  gate: "打回",
};

/** 语义边的完整含义（图例里展开说明，边上只放短标签）。 */
export const SEMANTIC_EDGE_DESC: Record<SemanticEdgeKind, string> = {
  rerun: "运行失败回流：上一次运行失败或中断，需回到上游重做",
  gate: "门禁打回：被上游门禁拦住（契约 / 章节未确认），需回上游解锁",
};

/** 语义边配色：与依赖边的状态色（LINK_*）完全分开，一眼分得清方向语义。 */
const SEMANTIC_EDGE_STYLE: Record<SemanticEdgeKind, { light: string; dark: string }> = {
  // 红=执行侧失败（回原点重做）
  rerun: { light: "#dc2626", dark: "#f87171" },
  // 琥珀=门禁侧拦截（回上游解锁）
  gate: { light: "#ca8a04", dark: "#eab308" },
};

/** 标签里的双引号会提前闭合 mermaid 的引号串；HTML 实体在 antiscript 下安全。 */
function quoteLabel(text: string): string {
  const t = (text || "").replace(/"/g, "'").replace(/\n/g, " ").trim();
  return `"${t || "-"}"`;
}

export function buildPipelineFlowchart(
  stages: FlowStageInput[],
  opts?: {
    direction?: "LR" | "TB";
    minimizeEdges?: boolean;
    theme?: "default" | "dark" | "neutral";
    /**
     * 额外的语义边（回流 / 打回）。它们**不参与**传递约简、也不参与状态上色：
     * 依赖边的颜色表示「链路走到哪」，语义边的颜色表示「为什么往回走」，
     * 两种含义必须分属两套配色。
     */
    semanticEdges?: SemanticEdge[];
  },
): PipelineFlowchart {
  const direction = opts?.direction ?? "LR";
  const keyById: Record<string, string> = {};
  const idByKey: Record<string, string> = {};
  stages.forEach((s, i) => {
    const key = `n${i}`;
    keyById[s.id] = key;
    idByKey[key] = s.id;
  });

  // 状态枚举与取值放在顶部：节点配色、连线配色、图例都按同一顺序输出
  const rank: FlowStatus[] = ["confirmed", "running", "draft", "stale", "pending"];
  const statusOf = (s: FlowStageInput): FlowStatus => s.status || "pending";

  // 画布参数与文档内流程图同源，但节点比 mermaid 默认（16px / padding 15）紧一档：
  // 默认尺寸下阶段名只有 2~4 个汉字，节点会撑成大方块。13px + 7px 内边距是「读得清
  // 又不像按钮」的位置；节点间距略放大，避免块与块挨在一起分不清边界。
  // 主题随界面切换：mermaid 的 default 是浅色画布 + 深色文字，暗色底上会看不清。
  const init =
    `%%{init: {"theme": "${opts?.theme ?? "default"}", `
    + '"themeVariables": {"fontSize": "13px"}, "flowchart": '
    + '{"curve": "basis", "nodeSpacing": 34, "rankSpacing": 46, '
    + '"padding": 7, "htmlLabels": false}}}%%';
  const lines: string[] = [init, `flowchart ${direction}`];
  for (const s of stages) {
    // ( "文本" ) = 圆角矩形，比直角 [] 更接近 mermaid 示例里的常见画法
    const label = (s.label || "").trim() || (s.name || "").trim() || s.id;
    lines.push(`  ${keyById[s.id]}(${quoteLabel(label)})`);
  }
  const seen = new Set<string>();
  const edges: { from: string; to: string }[] = [];
  for (const s of stages) {
    for (const up of s.input_doc_types || []) {
      if (!keyById[up] || up === s.id) continue;   // 悬空上游 / 自环：不画
      const edge = `${keyById[up]}-->${keyById[s.id]}`;
      if (seen.has(edge)) continue;
      seen.add(edge);
      edges.push({ from: up, to: s.id });
    }
  }

  // 传递约简（默认开启）：用户可能同时连了「A→B」和「A→C→B」（手连容易多连），
  // 照画会出现多余的交叉线，观感上离 mermaid 手写流程图很远。而「A 经中间阶段也能
  // 到达 C」这类边在门禁语义上完全冗余（上游照样要全部确认），删掉不丢信息：
  // 线性链收紧成一条直线，分叉 / 汇合才出现多条线，正是流程图该有的样子。
  const drawn = opts?.minimizeEdges === false
    ? edges
    : edges.filter((e) => !hasDetour(edges, e.from, e.to));
  for (const e of drawn) {
    lines.push(`  ${keyById[e.from]}-->${keyById[e.to]}`);
  }

  // 连线也按状态上色：用**下游阶段**的状态（这条线是通往它的依赖通道），
  // 待确认黄 / 已确认绿 / 需重跑红，卡点在哪一段连线条上都看得出来。
  // mermaid 的 linkStyle 按下标指定，下标即边在源码里的声明顺序，与 drawn 一一对应。
  const linkPalette = opts?.theme === "dark" ? LINK_DARK : LINK_LIGHT;
  const linksByStatus = new Map<FlowStatus, number[]>();
  drawn.forEach((e, i) => {
    const target = stages.find((s) => s.id === e.to) ?? { id: e.to };
    const st = statusOf(target);
    const idx = linksByStatus.get(st) ?? [];
    idx.push(i);
    linksByStatus.set(st, idx);
  });
  for (const st of rank) {
    const idx = linksByStatus.get(st);
    if (!idx) continue;
    lines.push(`  linkStyle ${idx.join(",")} stroke:${linkPalette[st]},stroke-width:1.8px`);
  }

  // 语义边（回流 / 打回）：声明在依赖边之后、隐形链之前。
  // 顺序即 linkStyle 的下标基准——mermaid 按源码里链接出现的先后编号，
  // 依赖边占 0..drawn.length-1，语义边接着往后排，隐形链永远排在最后。
  const semanticEdges = (opts?.semanticEdges ?? []).filter(
    (e) => keyById[e.from] && keyById[e.to] && e.from !== e.to,
  );
  if (semanticEdges.length) {
    const dark = opts?.theme === "dark";
    semanticEdges.forEach((e, i) => {
      const label = e.label || SEMANTIC_EDGE_LABEL[e.kind];
      // `-.->|文字|` 是 mermaid 原生的虚线带标签写法：线型（虚线）本身就是语义，
      // 不必再靠 CSS 描边去凑。
      lines.push(`  ${keyById[e.from]} -.->|${label}| ${keyById[e.to]}`);
      const stroke = SEMANTIC_EDGE_STYLE[e.kind][dark ? "dark" : "light"];
      lines.push(`  linkStyle ${drawn.length + i} stroke:${stroke},stroke-width:2px`);
    });
  }

  // 一条依赖都没有（初始「全部断开」）时，特别处理排布：mermaid 会把互不相连的节点
  // 当成各自独立的 component，竖着排成一列——内容只有几十像素宽，放进宽弹窗里就成
  // 了一条细长的竖线。用隐形链（`~~~`）把它们接在同一个 rank 上：视觉上仍是互不
  // 相连的独立节点，但横排成一行，正是「每个阶段都能单独跑」该有的样子。
  // 隐形链不渲染可见线条，也不会产出 path.flowchart-link，不影响「点连线断开」交互。
  if (!drawn.length && stages.length > 1) {
    for (let i = 1; i < stages.length; i += 1) {
      lines.push(`  ${keyById[stages[i - 1].id]} ~~~ ${keyById[stages[i].id]}`);
    }
  }

  // 按进度给节点上色：classDef 只为「实际出现的状态」输出，源码保持精简；
  // 类名与文案集中在上面几张表里，改配色不用动生成逻辑。
  const palette = opts?.theme === "dark" ? STYLE_DARK : STYLE_LIGHT;
  for (const st of rank) {
    if (!stages.some((s) => statusOf(s) === st)) continue;
    lines.push(`  classDef ${STATUS_CLASS[st]} ${palette[st]}`);
  }
  for (const st of rank) {
    const keys = stages.filter((s) => statusOf(s) === st).map((s) => keyById[s.id]);
    if (!keys.length) continue;
    // 一次声明整批：节点多时源码比逐行 `class n0 xxx` 短得多
    lines.push(`  class ${keys.join(",")} ${STATUS_CLASS[st]}`);
  }
  return { chart: `${lines.join("\n")}\n`, keyById, idByKey };
}

/**
 * 去掉直连边后，from 是否仍能沿其它边走到 to（能 → 该直连边是冗余的）。
 * 边只指向后序阶段，图必然无环，朴素 DFS 足够。
 */
function hasDetour(
  edges: { from: string; to: string }[],
  from: string,
  to: string,
): boolean {
  const stack = edges
    .filter((e) => e.from === from && e.to !== to)
    .map((e) => e.to);
  const seen = new Set(stack);
  while (stack.length) {
    const cur = stack.pop()!;
    if (cur === to) return true;
    for (const e of edges) {
      if (e.from === cur && !seen.has(e.to)) {
        seen.add(e.to);
        stack.push(e.to);
      }
    }
  }
  return false;
}
