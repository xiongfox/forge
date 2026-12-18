import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowDown, ArrowUp, CircleMinus, CirclePlus, Copy, GitBranch, GitMerge, Link2,
  MoreVertical, Pencil, Play, Plus, RotateCcw, ScrollText, Trash2, Unlink,
} from "lucide-react";
import {
  Badge, Button, Callout, Modal, Spinner, StatusBadge, ShareScopeBadge,
  type StatusTone,
} from "../ui";
import {
  api,
  type CustomStageDef,
  type LedgerMode,
  type PipelineConfig,
  type PipelineStageConfig,
  type ProviderInfo,
  type StageTemplateEntry,
  type User,
} from "../../lib/api";
import { usePlane } from "../../lib/plane";
import { useIsDark } from "../../hooks/useIsDark";
import {
  FLOW_STATUS_LABEL,
  buildPipelineFlowchart,
  groupPipelineStages,
  isParallelLane,
  stageLabel,
  type FlowStatus,
} from "../../lib/stageView";
import { PipelineFlowchart } from "../PipelineFlowchart";
import { executorLabel } from "../../lib/stageForm";
import { cn } from "../../lib/utils";
import {
  CustomStageForm,
  type CustomStageFormSeed, type CustomStageFormSubmit,
} from "../CustomStageForm";

/**
 * 需求级「流程编排」面板（DAG 编排）。
 *
 * - 阶段节点：「使用」把阶段加入生效流程、「移除」把它退出流程（不要调研 / 不要构建），
 *   两者都只改编排、不删阶段定义与已有产出；上移下移改拓扑序；
 * - **依赖可编排**：每个阶段的上游自由勾选（可以分叉、可以汇合）。**初始没有任何依赖**
 *   ——每个阶段都是独立节点，可以单独运行；只有连了线才产生「等谁确认」的关系。
 *   顶部用 **mermaid 流程图**实时反映 DAG 形状（与文档里画出的流程图同源渲染，
 *   点节点可直接跳到该阶段编辑上游），想恢复顺序执行可用「串成线性链」一键连接；
 * - 顺序即拓扑序：上游只能选自排在前面的阶段，因此 DAG 由构造保证无环；
 * - 同层阶段天然可并行（上游相同、互不为上游），列表折叠成泳道，可整段一键起跑；
 * - 自定义阶段：新增 / 编辑 / 删除，含阶段提示词、验收标准、执行器（两态）、模型与共享范围；
 * - 内置阶段的提示词 / 验收标准 / 模型定制仍走阶段卡片「定制」入口（StageOverrideDialog），
 *   这里只负责流程结构，避免同一功能两处重复。
 *
 * 每次结构变更后调用 onChanged 刷新主看板（阶段总览 / 步骤条 / 需求摘要）。
 */

type ToastKind = "ok" | "err" | "info";

/* 「新建阶段」与「阶段模板管理 → 自定义阶段」共用一个 CustomStageForm：
 * 两处都是工具条点按钮 → 工具条正下方展开同一张卡片 → 「创建阶段」/「保存修改」。
 * 执行器 / 共享范围 / 技能 / 校验 / 文案只有一份实现（lib/stageForm.ts 供选项契约），
 * 这里只负责把 payload 写进当前需求并刷新流程配置。 */

/** 并行组就地运行的状态文案（与 /api/stage/run/{stage}/status 的任务态取值对齐）。 */
const GROUP_STATUS_LABEL: Record<string, string> = {
  starting: "启动中",
  pending: "排队中",
  claimed: "已认领",
  running: "运行中",
  done: "已完成",
  failed: "失败",
  error: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
  blocked: "被拦下",
  idle: "空闲",
  unknown: "状态未知",
};

/**
 * 状态色不再在本文件里另写一套 Tailwind 色阶：
 * 图例、列表色点、运行状态徽标统一走 ui.tsx 的 StatusBadge / StatusDot，
 * 它们的底色由 index.css 的五档状态 token 提供，并与 mermaid classDef 逐值对齐。
 * 这样「图上的一个红节点 = 图例的需重跑 = 列表里的需重跑文字」三处口径一致。
 */
/** 就地运行状态 → 语义色档（不是流程进度，但仍复用同一套状态色）。 */
const RUN_STATUS_TONE: Record<string, StatusTone> = {
  done: "confirmed",
  error: "stale",
  blocked: "stale",
  starting: "running",
  running: "running",
  unknown: "pending",
  idle: "pending",
};

/**
 * 契约台账参与模式：**本面板可配**（用户诉求：不是所有阶段都需要契约台账）。
 *
 * - off      不涉及：不注入投影、不做门禁、契约修订也不标脏本阶段；
 * - consume  只读对齐（默认）：把已确认契约写进提示词，但未闭环不拦运行 / 确认；
 * - require  强制对齐：投影 + 未闭环（含未定稿）拦截，适合「方案必须对齐契约」的阶段。
 *
 * 后端解析优先级：需求覆盖（本面板写入）> 阶段定义 ledger_mode > 旧字段
 * require_ledger_confirmed > 全局 consumers 白名单 > 默认 consume。
 */
const LEDGER_MODES: LedgerMode[] = ["off", "consume", "require"];
const LEDGER_MODE_TEXT: Record<LedgerMode, { label: string; desc: string; cls: string }> = {
  off: {
    label: "不涉及",
    desc: "不注入契约、不做门禁；契约修订也不会把它标成需重跑",
    cls: "text-fg-3 border-border",
  },
  consume: {
    label: "只读对齐",
    desc: "注入已确认契约，但未闭环不拦运行 / 确认",
    cls: "text-info-text border-info-line bg-info-soft/40",
  },
  require: {
    label: "强制对齐",
    desc: "注入 + 未闭环时拦截运行 / 确认，须先把台账收干净",
    cls: "text-brand border-brand/40 bg-brand/5",
  },
};

export function PipelineCustomizeDialog({
  open, onClose, requirementId, requirementName, providers, onChanged, push, currentUser,
  codebaseId, canRun, onGroupLaunched,
}: {
  open: boolean;
  onClose: () => void;
  requirementId: string;
  /** 目标需求名：入口在需求卡片上，可能不是当前选中需求，显式展示避免误改 */
  requirementName?: string;
  providers: ProviderInfo[];
  onChanged: () => void | Promise<void>;
  push: (msg: string, kind?: ToastKind) => void;
  /** 当前登录用户（取 username / display_name）；用于判断自定义阶段是否归当前用户所有。
   *  自定义阶段的编辑 / 删除严格限定创建人（管理员也不放行）；legacy 空 created_by 视为任意人可改。 */
  currentUser?: User;
  /** 当前聚焦的系统（代码库）；「并行运行本组」在该系统下起跑 */
  codebaseId?: string | null;
  /** 是否允许就地运行（仅当定制的是当前看板需求时）：跨需求看不到运行输出，故只在当前需求开放 */
  canRun?: boolean;
  /** 并行组起跑成功后的回调：主工作台据此为每个阶段挂独立 SSE，切阶段可看各自实时正文 */
  onGroupLaunched?: (stageIds: string[]) => void;
}) {
  const [cfg, setCfg] = useState<PipelineConfig | null>(null);
  // 控制面实例不能起本机执行器进程：组运行入口停用。
  const { executionAvailable } = usePlane();
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  /** 新建 / 编辑共用 CustomStageForm：null = 收起；formKey 每次打开递增，
   *  保证「复用阶段」换 seed 时组件重新挂载，不残留上一次的输入。 */
  const [formMode, setFormMode] = useState<"create" | "edit" | null>(null);
  const [formKey, setFormKey] = useState(0);
  const [formSeed, setFormSeed] = useState<CustomStageFormSeed | undefined>();
  const [assocOpen, setAssocOpen] = useState(false);
  const [assocBuiltin, setAssocBuiltin] = useState<StageTemplateEntry[]>([]);
  const [assocCustom, setAssocCustom] = useState<CustomStageDef[]>([]);
  const [assocLoading, setAssocLoading] = useState(false);
  const [assocErr, setAssocErr] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  // 就地并行运行：stageId → 运行状态（running / done / error / blocked），仅记录本面板发起的组
  const [groupRun, setGroupRun] = useState<Record<string, string>>({});
  const [groupBusy, setGroupBusy] = useState(false);
  // 正在编辑上游的阶段 id（null = 未展开依赖面板）
  const [needsEdit, setNeedsEdit] = useState<string | null>(null);
  // 正在编辑「契约台账参与模式」的阶段 id（null = 未展开）
  const [ledgerEdit, setLedgerEdit] = useState<string | null>(null);
  // 卡片「⋯」次级操作菜单：用 fixed 定位避开 Modal 的 overflow-auto 裁剪
  const [menuFor, setMenuFor] = useState<{ id: string; x: number; y: number } | null>(null);
  // 轮询令牌：面板关闭 / 再次运行都会递增，旧轮询看到不一致即自行退出
  const pollToken = useRef(0);

  const load = useCallback(async () => {
    setErr("");
    try {
      setCfg(await api.getPipelineConfig(requirementId));
    } catch (e) {
      setErr((e as Error).message);
    }
  }, [requirementId]);

  useEffect(() => {
    if (!open) return;
    setFormMode(null);
    setGroupRun({});
    pollToken.current += 1;
    void load();
  }, [open, load]);

  /**
   * 有阶段在跑时轻量轮询配置：图上「运行中」的节点颜色要跟着真实状态走
   * （跑到一半变「待确认」、跑完变「已确认」）。没有运行中的阶段时完全不轮询，
   * 不干扰静态编排。
   */
  useEffect(() => {
    if (!open) return;
    if (!(cfg?.stages || []).some((s) => s.status === "running")) return;
    const t = window.setInterval(() => { void load(); }, 3000);
    return () => window.clearInterval(t);
  }, [open, cfg, load]);

  /** 执行一个结构变更：成功后刷新配置 + 主看板，返回是否成功。 */
  const run = useCallback(async (action: () => Promise<PipelineConfig>, okMsg?: string) => {
    setBusy(true);
    setErr("");
    try {
      const next = await action();
      setCfg(next);
      await onChanged();
      if (okMsg) push(okMsg, "ok");
      return true;
    } catch (e) {
      const msg = (e as Error).message;
      setErr(msg);
      push(msg, "err");
      return false;
    } finally {
      setBusy(false);
    }
  }, [onChanged, push]);

  const active = (cfg?.stages || []).filter((s) => s.enabled);
  const inactive = (cfg?.stages || []).filter((s) => !s.enabled);
  // 共享上游的同层阶段折叠成泳道：成员同号（3a / 3b）并可就地整段起跑。
  // 「算不算泳道」的唯一判据是 `isParallelLane`（第 0 层要看 needs 是否显式声明，
  // 不能只认 layer>0——`needs` 没有默认依赖，默认管道里全阶段都在第 0 层）。
  const groupViews = groupPipelineStages(active);
  const laneCount = groupViews.filter(isParallelLane).length;
  // 并行泳道单独成块；其余（独立 / 串行）阶段统一收进一个 3 列网格，自动三个一排。
  // 注意：groupPipelineStages 会把每个独立阶段拆成「1 个成员的 group」，
  // 若每个 group 各开一个 grid 就排不出跨阶段的三列，因此这里先 flatten 再统一渲染。
  const laneGroups = groupViews.filter(isParallelLane);
  const singleStages = groupViews
    .filter((g) => !isParallelLane(g))
    .flatMap((g) => g.members);
  // 流程图源码（纯函数）：交给 mermaid 渲染，观感与文档里的流程图完全一致。
  // 主题跟随界面：mermaid 默认主题是浅色画布，暗色模式下必须切 dark 才能看清文字。
  const dark = useIsDark();
  const flow = buildPipelineFlowchart(
    active.map((s) => ({
      id: s.id,
      label: stageLabel(s),
      name: s.name,
      input_doc_types: s.input_doc_types || [],
      // 进度上色：后端在 pipeline 视图里按 (阶段, 系统) 聚合出整体状态
      status: s.status || "pending",
    })),
    { theme: dark ? "dark" : "default" },
  );
  // 进度图例常驻全部五种状态（颜色点 + 名称，数量仅在有值时显示），下方统筹展示阶段进度
  const statusCounts = active.reduce<Partial<Record<FlowStatus, number>>>((acc, s) => {
    const st = (s.status || "pending") as FlowStatus;
    acc[st] = (acc[st] || 0) + 1;
    return acc;
  }, {});
  // 上游名 → 展示名：依赖由后端按编排顺序推导，列表只负责把 id 翻成可读标签
  const labelsById: Record<string, string> = Object.fromEntries(
    (cfg?.stages || []).map((s) => [s.id, s.label || s.name]));

  // 契约台账全局口径：全局关闭时阶段级配置不会生效，面板只展示不可点（避免「配了没用」）。
  const ledgerMeta = cfg?.ledger;
  const ledgerEnabled = ledgerMeta?.enabled ?? false;
  const ledgerSource = ledgerMeta?.source_stage || "";
  const ledgerModeOf = (s: PipelineStageConfig): LedgerMode =>
    (s.ledger_mode || (ledgerEnabled ? "consume" : "off")) as LedgerMode;

  // 自定义阶段的编辑 / 删除严格限定创建人（管理员也不放行）；legacy 空 created_by 视为任意人可改。
  // 后端 update_custom_stage / delete_custom_stage 以 403 强制该归属，前端仅做显隐，避免展示不可用的操作。
  const canEdit = (s: PipelineStageConfig): boolean =>
    !s.created_by
    || s.created_by === currentUser?.username
    || s.created_by === currentUser?.display_name;

  const move = (index: number, delta: number) => {
    if (!cfg) return;
    const arr = [...active];
    const j = index + delta;
    if (j < 0 || j >= arr.length) return;
    [arr[index], arr[j]] = [arr[j], arr[index]];
    // 一次性给全部生效阶段重排 1..N，避免浮点插入带来的排序歧义
    const orders: Record<string, number> = {};
    arr.forEach((s, i) => { orders[s.id] = i + 1; });
    void run(() => api.setPipelineOrder(requirementId, orders), "执行顺序已更新");
  };

  const toggle = (s: PipelineStageConfig) =>
    void run(() => api.setStageEnabled(requirementId, s.id, !s.enabled),
      s.enabled ? `已移除「${s.label || s.name}」` : `已使用「${s.label || s.name}」`);

  /**
   * 保存阶段的显式上游（DAG 的边）。
   *
   * 依赖没有默认值：`null` / `[]` 都表示「无上游」（独立节点），
   * 数组 = 只依赖列出的阶段（可多个，因此分叉 / 汇合都成立）。
   */
  const saveNeeds = (s: PipelineStageConfig, needs: string[] | null, msg?: string) =>
    void run(() => api.setStageNeeds(requirementId, s.id, needs),
      msg ?? `「${s.label || s.name}」的依赖已更新`);

  /**
   * 保存阶段的「契约台账参与模式」。
   *
   * `null` = 恢复默认（跟随阶段定义 / 全局口径）。这条改动只影响本阶段：台账本体、
   * 其它阶段的门禁、已有条目都不变，所以不需要重算依赖 / stale。
   */
  const saveLedgerMode = (s: PipelineStageConfig, mode: LedgerMode | null) =>
    void run(() => api.setStageLedgerMode(requirementId, s.id, mode),
      mode
        ? `「${s.label || s.name}」契约台账：${LEDGER_MODE_TEXT[mode].label}`
        : `「${s.label || s.name}」契约台账已恢复默认`);

  /**
   * DAG 守卫：检查「把 up 设为 down 的上游」会不会成环。
   * 从 down 出发沿既有上游链向上追溯；若途中能回到 up，说明 up 已（间接）依赖 down，
   * 再加这条边就会形成环，必须拒绝——流程必须是有向无环图（DAG）。
   */
  const wouldCreateCycle = (downId: string, upId: string): boolean => {
    const byId = new Map(active.map((s) => [s.id, s]));
    const seen = new Set<string>();
    const stack = [downId];
    while (stack.length) {
      const cur = stack.pop()!;
      if (cur === upId) return true;
      if (seen.has(cur)) continue;
      seen.add(cur);
      const ups = byId.get(cur)?.needs ?? byId.get(cur)?.input_doc_types ?? [];
      for (const u of ups) stack.push(u);
    }
    return false;
  };

  /**
   * 批量重排依赖：串成线性链（按当前顺序逐个相连）/ 全部断开（回到独立节点）。
   *
   * 默认不做任何连接，所以「顺序执行」是一次显式动作；一键比逐行连 5 条线更省事。
   */
  const applyChain = (mode: "chain" | "clear") =>
    void run(() => api.bulkSetStageNeeds(requirementId, mode),
      mode === "chain"
        ? "已按当前顺序串成线性链（每个阶段等待前一个阶段）"
        : "已断开全部依赖（每个阶段都是独立节点）");

  /** 勾选 / 取消一个上游（在前序阶段清单里切换）。 */
  const toggleNeed = (s: PipelineStageConfig, upId: string) => {
    const cur = s.needs ?? s.input_doc_types ?? [];
    const has = cur.includes(upId);
    if (!has && wouldCreateCycle(s.id, upId)) {
      const name = s.label || s.name;
      const msg = `已阻止：「${name}」依赖该阶段会形成环，不符合 DAG 要求`;
      setErr(msg);
      push(msg, "err");
      return;
    }
    const next = has ? cur.filter((x) => x !== upId) : [...cur, upId];
    saveNeeds(s, next);
  };

  /**
   * 图上拖拽连线：把两个阶段接成一条依赖。
   *
   * 方向由执行顺序决定——排在前面的阶段是上游，所以从下游往上拖、或从上游往下拖
   * 都能连对，用户不必记住「箭头朝哪边」。已有依赖时只提示、不重复写入。
   */
  const connectStages = (a: string, b: string) => {
    const ia = active.findIndex((x) => x.id === a);
    const ib = active.findIndex((x) => x.id === b);
    if (ia < 0 || ib < 0 || ia === ib) return;
    const up = active[Math.min(ia, ib)];
    const down = active[Math.max(ia, ib)];
    const downName = down.label || down.name;
    const upName = up.label || up.name;
    const cur = down.needs ?? down.input_doc_types ?? [];
    if (cur.includes(up.id)) {
      push(`「${upName}」已经是「${downName}」的上游`, "info");
      return;
    }
    if (wouldCreateCycle(down.id, up.id)) {
      const msg = `连线被阻止：「${downName}」依赖「${upName}」会形成环，不符合 DAG 要求`;
      setErr(msg);
      push(msg, "err");
      return;
    }
    saveNeeds(down, [...cur, up.id], `已连线：「${downName}」依赖「${upName}」`);
  };

  /**
   * 点连线 = 断开这条依赖（从下游的显式上游里摘掉一条）。
   * 摘空后该阶段就没有上游了——它可以直接运行，这正是 DAG 编排该有的效果。
   */
  const cutEdge = (from: string, to: string) => {
    const up = active.find((x) => x.id === from);
    const down = active.find((x) => x.id === to);
    if (!up || !down) return;
    const cur = down.needs ?? down.input_doc_types ?? [];
    if (!cur.includes(from)) return;
    const next = cur.filter((x) => x !== from);
    saveNeeds(
      down,
      next,
      `已断开：「${down.label || down.name}」不再依赖「${up.label || up.name}」`
        + (next.length ? "" : "（现在它没有上游，可直接运行）"),
    );
  };

  /**
   * 点流程图里的节点 → 展开该阶段的上游编辑面板，并把它滚进视野。
   * 图与列表是同一份数据的两种视图，点哪就改哪，不必在长列表里找行。
   */
  const focusStageRow = useCallback((stageId: string) => {
    setNeedsEdit(stageId);
    // 下一帧再滚：面板刚展开时行高还在变，立刻 scrollIntoView 会滚偏
    requestAnimationFrame(() => {
      document
        .getElementById(`pipeline-stage-${stageId}`)
        ?.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
    });
  }, []);

  /** 复制 mermaid 源码：方便贴进需求文档 / 评审记录，图与源码永远对得上。 */
  const copyFlowSource = () => {
    const text = flow.chart;
    void navigator.clipboard?.writeText(text).then(
      () => push("已复制 mermaid 源码", "ok"),
      () => push("复制失败：浏览器未授予剪贴板权限", "err"),
    );
  };

  /**
   * 快捷「与上一阶段并行」：把该阶段的上游设成上一阶段的上游（同层兄弟）。
   *
   * 等价于在依赖面板里手动勾同一批上游，但一点即得——大多数编排只是想「这两步
   * 同时做」，不该逼用户去读上游清单。注意默认本就没有依赖，所以这个开关主要用在
   * 已经串成链的流程上做局部拆分。
   */
  const toggleParallel = (s: PipelineStageConfig) => {
    if (s.parallel) {
      saveNeeds(s, [], `「${s.label || s.name}」不再有上游（独立节点）`);
      return;
    }
    const idx = active.findIndex((x) => x.id === s.id);
    const prev = idx > 0 ? active[idx - 1] : null;
    if (!prev) return;
    saveNeeds(s, [...(prev.input_doc_types || [])],
      `「${s.label || s.name}」与「${prev.label || prev.name}」同层并行`);
  };

  /**
   * 并行运行整组：一个系统内同时起跑组内全部阶段。
   *
   * 只订阅「组内第一个阶段」的实时正文（前端只有一份正文缓冲，多条流会拼成乱序碎片）；
   * 其余阶段的进度用状态轮询补——与跨系统扇出同一套取舍。
   */
  const runGroup = async (members: PipelineStageConfig[]) => {
    const ids = members.filter((m) => m.enabled).map((m) => m.id);
    if (ids.length < 2 || !executionAvailable) return;
    const token = ++pollToken.current;
    setGroupBusy(true);
    setGroupRun(Object.fromEntries(ids.map((id) => [id, "starting"])));
    try {
      const res = await api.runStageGroup(requirementId, ids, codebaseId ?? null);
      if (token !== pollToken.current) return;
      const status: Record<string, string> = {};
      for (const r of res.stages) status[r.stage] = r.status;
      setGroupRun(status);
      // 起跑成功的阶段逐个回主工作台订阅：每条流按阶段分桶，工作台切到哪一阶段
      // 就看哪一阶段的实时正文，不再只有组首stage有输出。
      const launched = res.stages
        .filter((r) => r.status === "started" || r.status === "already_running")
        .map((r) => r.stage);
      if (launched.length) onGroupLaunched?.(launched);
      const blockedRows = res.stages.filter((r) => r.status === "blocked");
      push(
        `并行运行 ${res.total} 个阶段：启动 ${res.started}`
          + (res.already_running ? `，已在运行 ${res.already_running}` : "")
          + (res.blocked ? `，被门禁拦下 ${res.blocked}` : ""),
        res.started ? "ok" : "info",
      );
      if (blockedRows.length) {
        push(blockedRows
          .map((b) => `${b.name}：需先确认 ${(b.missing_names.length ? b.missing_names : b.missing).join("、")}`)
          .join("；"), "err");
      }
      // 起跑后开始轮询：任一阶段还在跑就 2s 后再拉，全部结束刷新看板
      const tick = async (): Promise<void> => {
        if (token !== pollToken.current) return;
        const rows = await Promise.all(ids.map(async (id) => {
          try {
            const st = await api.getStageRunStatus(id, requirementId, codebaseId ?? null);
            return [id, st.running ? "running" : (st.status || "idle")] as [string, string];
          } catch {
            return [id, "unknown"] as [string, string];
          }
        }));
        if (token !== pollToken.current) return;
        setGroupRun(Object.fromEntries(rows));
        if (rows.some(([, st]) => st === "running" || st === "starting" || st === "unknown")) {
          window.setTimeout(() => void tick(), 2000);
          return;
        }
        await onChanged();
      };
      void tick();
    } catch (e) {
      if (token === pollToken.current) {
        setGroupRun({});
        push("并行运行失败：" + (e as Error).message, "err");
      }
    } finally {
      if (token === pollToken.current) setGroupBusy(false);
    }
  };

  /** 打开共享表单：新建无 seed；编辑 / 关联副本带 seed。每次换 key 强制重新挂载。 */
  const openForm = (mode: "create" | "edit", seed?: CustomStageFormSeed,
                    editId: string | null = null) => {
    setEditingId(mode === "edit" ? editId : null);
    setFormSeed(seed);
    setFormKey((k) => k + 1);
    setFormMode(mode);
    setErr("");
  };

  const openCreate = () => openForm("create");

  /** 打开「阶段定义库」选择器：内置模板 + 所有自定义阶段（无论共享）。选中即拷贝一份独立副本到本需求。 */
  const openAssociate = useCallback(async () => {
    setAssocOpen(true);
    setAssocErr("");
    setAssocLoading(true);
    try {
      const [tpl, custom] = await Promise.all([
        api.getStageTemplates(),
        api.listCustomStageDefs(),
      ]);
      setAssocBuiltin(tpl.stages);
      setAssocCustom(custom);
    } catch (e) {
      setAssocErr((e as Error).message);
    } finally {
      setAssocLoading(false);
    }
  }, []);

  /** 从阶段定义库复用（拷贝）一个阶段：预填同一张「新建阶段」表单，副本 id 唯一、默认不共享。
   *  来源可能是内置 multi_doc 模板或存量自定义 multi_doc 定义：多角色能力已下线，
   *  这里把子阶段提示词按声明顺序合并成一份主提示词，执行器统一归一化成两态，
   *  避免关联出一个表单已无法编辑的 multi_doc 副本。 */
  const startAssociate = (src: {
    id: string; name: string; kind: string;
    execution_mode?: string;
    provider?: string; model?: string; prompt?: string;
    acceptance?: string[]; skills?: string[];
    phases?: Array<{ role: string; label?: string; prompt?: string }>;
  }) => {
    const newId = `${src.id}-${Date.now().toString(36).slice(-5)}`;
    // 与 lib/stageForm.executorOf 同口径：存量 doc+shell 也要识别成 Claude CLI
    const isCli = src.kind === "claude_code" || src.execution_mode === "shell";
    const mergedPrompt = src.phases?.length
      ? src.phases.map((ph, i) =>
          `## ${i + 1}. ${ph.label || ph.role}\n${ph.prompt || ""}`.trimEnd())
        .join("\n\n")
      : (src.prompt || "");
    setAssocOpen(false);
    openForm("create", {
      id: newId,
      name: `${src.name}（副本）`,
      order: active.length + 1,
      kind: isCli ? "claude_code" : "doc",
      execution_mode: isCli ? "shell" : "self",
      provider: src.provider || "",
      model: src.model || "",
      prompt: mergedPrompt,
      acceptance: [...(src.acceptance || [])],
      skills: [...(src.skills || [])],
      // 关联即拷贝：副本一律收窄为「仅当前需求可用」，不继承源定义的共享范围
      shared_scope: "requirement",
      shared: false,
    });
  };

  const openEdit = (s: PipelineStageConfig) => {
    openForm("edit", {
      id: s.id,
      name: s.name,
      order: s.order,
      kind: s.kind || "doc",
      execution_mode: s.execution_mode || "self",
      provider: s.provider || "",
      model: s.model || "",
      prompt: s.prompt || "",
      acceptance: [...(s.acceptance || [])],
      skills: s.skills || [],
      // 存量 multi_doc 的子阶段不再回填（表单已无该能力），只传数量用于收敛警示
      legacyPhaseCount: (s.phases || []).length,
      // 旧数据只有 shared bool，归一化交给共享表单
      shared: s.shared,
      shared_scope: s.shared_scope ?? null,
    }, s.id);
  };

  /** 表单只产出 payload；写库 + 刷新流程配置 + toast 由本面板负责。 */
  const submitForm = (v: CustomStageFormSubmit) => {
    void run(
      () => editingId
        ? api.updateCustomStage(requirementId, editingId, v.payload)
        : api.createCustomStage(requirementId, v.payload),
      editingId ? "自定义阶段已更新" : "自定义阶段已加入流程",
    ).then((ok) => { if (ok) setFormMode(null); });
  };

  const remove = (s: PipelineStageConfig) => {
    if (!window.confirm(
      `确定删除自定义阶段「${s.label || s.name}」？\n这会永久删除阶段定义与覆盖（仅退出流程请点「移除」），已有产出文档保留。`)) return;
    void run(() => api.deleteCustomStage(requirementId, s.id), "自定义阶段已删除");
  };

  const reset = () => {
    if (!window.confirm(
      "确定恢复默认流程？\n将清除本需求全部顺序 / 启停设置与自定义阶段定义（已有产出保留）。")) return;
    void run(() => api.resetPipeline(requirementId), "已恢复默认流程");
  };

  /** 上游编辑面板：勾选前序阶段即建立 DAG 的边（可多选，可全不选）。 */
  const renderNeedsEditor = (s: PipelineStageConfig) => {
    const idx = active.findIndex((x) => x.id === s.id);
    const candidates = idx > 0 ? active.slice(0, idx) : [];
    // 未声明即无上游：起点就是空集（没有隐含依赖要从空白重选）
    const cur = s.needs ?? s.input_doc_types ?? [];
    return (
      <div className="rounded-lg border border-brand/30 bg-background p-2.5 space-y-2">
        <div className="text-[11px] text-muted-foreground leading-relaxed">
          选择「{s.label || s.name}」的上游：它只等勾选的阶段确认后才可运行。
          默认不勾任何阶段 = 独立节点，随时可以单独跑。可以多选，因此既能分叉也能汇合。
        </div>
        <div className="flex flex-wrap gap-1.5">
          {candidates.length === 0 && (
            <span className="text-[11px] text-muted-foreground">
              它排在流程第一位，没有可选的上游。
            </span>
          )}
          {candidates.map((c) => {
            const on = cur.includes(c.id);
            return (
              <button
                key={c.id}
                onClick={() => toggleNeed(s, c.id)}
                className={cn(
                  "rounded-full border px-2 py-0.5 text-[11px] transition",
                  on
                    ? "border-brand bg-brand/10 font-medium text-brand"
                    : "border-border text-muted-foreground hover:border-brand/40 hover:text-brand",
                )}
              >
                {on ? "✓ " : ""}{c.label || c.name}
              </button>
            );
          })}
        </div>
        <div className="flex items-center justify-between gap-2">
          <span className="text-[11px] text-muted-foreground">
            {cur.length ? `当前等待 ${cur.length} 个上游` : "当前无上游（独立节点）"}
          </span>
          <div className="flex items-center gap-2">
            <Button size="sm" variant="ghost" disabled={busy || cur.length === 0}
              onClick={() => saveNeeds(s, [], `已清空「${s.label || s.name}」的上游`)}>
              清空
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setNeedsEdit(null)}>收起</Button>
          </div>
        </div>
      </div>
    );
  };

  /**
   * 契约台账参与模式编辑面板（一行三选一）。
   *
   * 与上游编辑同一交互：行内展开、选完即写、不弹窗。说明文字写清「关掉之后会发生什么」，
   * 因为这三档的差别恰恰不在 UI 上，而在提示词注入与确认门禁里。
   */
  const renderLedgerEditor = (s: PipelineStageConfig) => {
    const cur = ledgerModeOf(s);
    return (
      <div className="rounded-lg border border-brand/30 bg-background p-2.5 space-y-2">
        <div className="text-[11px] text-muted-foreground leading-relaxed">
          选择「{s.label || s.name}」参与<b>跨系统契约台账</b>的方式。
          台账是需求级共享产物：这里只改本阶段读不读契约、要不要被它拦住，
          不影响台账本体与其它阶段。
          {s.id === ledgerSource && (
            <span className="text-fg-2"> 该阶段是台账来源：设为「不涉及」后本需求不再从它的调研产出里入账。</span>
          )}
        </div>
        {/* 三档竖排：面板嵌在两列网格的一行里（宽度约 300px），横排三列会把说明
            挤成竖条，读不出「关掉之后到底少了什么」。 */}
        <div className="space-y-1">
          {LEDGER_MODES.map((m) => {
            const on = cur === m;
            return (
              <button
                key={m}
                type="button"
                disabled={busy}
                onClick={() => saveLedgerMode(s, m)}
                className={cn(
                  "flex w-full items-start gap-2 rounded-lg border px-2 py-1.5 text-left transition",
                  on
                    ? "border-brand bg-brand/10"
                    : "border-border bg-card hover:border-brand/40 hover:bg-muted/50",
                )}
              >
                <span
                  aria-hidden
                  className={cn(
                    "mt-[5px] h-2.5 w-2.5 shrink-0 rounded-full border",
                    on ? "border-brand bg-brand" : "border-border bg-transparent",
                  )}
                />
                <span className="min-w-0">
                  <span className="flex items-center gap-1">
                    <span className={cn("text-[12px] font-medium",
                      on ? "text-brand" : "text-foreground")}>
                      {LEDGER_MODE_TEXT[m].label}
                    </span>
                    {on && <span className="text-[11px] text-brand">当前</span>}
                  </span>
                  <span className="mt-0.5 block text-[11px] leading-snug text-muted-foreground">
                    {LEDGER_MODE_TEXT[m].desc}
                  </span>
                </span>
              </button>
            );
          })}
        </div>
        <div className="flex items-center justify-between gap-2">
          <span className="text-[11px] text-fg-3">
            {s.ledger_mode_declared
              ? `本需求已单独配置（当前：${LEDGER_MODE_TEXT[cur].label}）`
              : "跟随默认口径（阶段定义 / 全局白名单）"}
          </span>
          <div className="flex items-center gap-2">
            <Button size="sm" variant="ghost" disabled={busy || !s.ledger_mode_declared}
              title="清除本需求的覆盖，回到阶段定义 / 全局默认"
              onClick={() => saveLedgerMode(s, null)}>
              跟随默认
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setLedgerEdit(null)}>收起</Button>
          </div>
        </div>
      </div>
    );
  };

  const renderRow = (s: PipelineStageConfig, index: number, isActive: boolean,
                     opts?: { seq?: string; inGroup?: boolean }) => {
    // 上游只来自显式 DAG 声明；没有声明就是没有依赖（独立节点）
    const upNames = (s.input_doc_types || []).map((id) => labelsById[id] || id);
    const seq = opts?.seq ?? String(index + 1);
    const runStatus = groupRun[s.id];
    return (
    // id 供流程图节点点击后 scrollIntoView 定位（见 focusStageRow）
    <div key={s.id} id={`pipeline-stage-${s.id}`} className="space-y-1.5">
    <div
      className={cn(
        "flex items-start gap-2.5 rounded-xl border px-3 py-2 transition-colors duration-150",
        s.enabled ? "border-border bg-card" : "border-dashed border-border bg-muted/40 opacity-70",
        opts?.inGroup && s.enabled && "border-info-line/30 bg-info-soft/40",
      )}
    >
      <span className="w-7 shrink-0 pt-0.5 text-center text-[11px] font-medium tabular-nums text-fg-3">
        {isActive ? seq : "—"}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5 flex-wrap">
          {/* 状态用「色点 + 文字」：灰度 / 色弱环境下也能读出「需重跑」还是「未开始」 */}
          {isActive && (
            <StatusBadge
              status={(s.status || "pending") as StatusTone}
              label={FLOW_STATUS_LABEL[(s.status || "pending") as FlowStatus]}
            />
          )}
          <span className="text-[13px] font-medium text-foreground truncate">
            {s.label || s.name}
          </span>
          {/* 「并行」只在真的共享上游时才有意义：无依赖的独立节点谈不上并行 */}
          {s.parallel && (s.input_doc_types || []).length > 0 && (
            <Badge tone="brand">并行</Badge>
          )}
          {runStatus && (
            <Badge tone={RUN_STATUS_TONE[runStatus] === "confirmed" ? "ok"
              : RUN_STATUS_TONE[runStatus] === "stale" ? "bad" : "info"}>
              {GROUP_STATUS_LABEL[runStatus] || runStatus}
            </Badge>
          )}
          {s.is_custom && <Badge tone="brand">自定义</Badge>}
          {s.is_custom && <ShareScopeBadge value={s} />}
          <span className="text-[11px] text-fg-3 font-mono">{s.id}</span>
        </div>
        {/* 主信息：上游依赖完整展示、绝不截断——这是本面板最该被读到的数据。
            三段文案保持连续拼接，供列表 / 读屏 / 测试一致读取。 */}
        {isActive && (
          <button
            className="mt-1 block max-w-full text-left text-[11px] font-medium text-brand hover:underline"
            title="点击编辑上游依赖：可多选（分叉 / 汇合），不选即无上游"
            onClick={() => setNeedsEdit(needsEdit === s.id ? null : s.id)}
          >
            {upNames.length ? `上游：${upNames.join(" · ")}` : "上游：无"}
            {upNames.length ? "（已编排）" : "（独立节点）"}
            {s.parallel && s.parallel_group && labelsById[s.parallel_group]
              ? ` · 与「${labelsById[s.parallel_group]}」同层` : ""}
          </button>
        )}
        {/* 契约台账参与度：与「上游」并列的第二个可点配置项。
            不是所有阶段都需要契约台账——构建 / 评审 / 测试常常只是按契约执行与复核，
            强制对齐只会让确认动作反复卡在台账面板上。 */}
        {isActive && (
          <button
            type="button"
            disabled={!ledgerEnabled}
            className={cn(
              "mt-0.5 flex max-w-full items-center gap-1 text-left text-[11px] transition-colors",
              !ledgerEnabled
                ? "cursor-default text-fg-3"
                : ledgerModeOf(s) === "off"
                  ? "text-fg-3 hover:text-foreground"
                  : "font-medium text-brand hover:underline",
            )}
            title={ledgerEnabled
              ? "配置本阶段是否参与跨系统契约台账：不涉及 / 只读对齐 / 强制对齐"
              : "契约台账已在全局关闭（sdlc.yaml → interaction_ledger.enabled），阶段级配置暂不生效"}
            onClick={() => setLedgerEdit(ledgerEdit === s.id ? null : s.id)}
          >
            <ScrollText className="h-3 w-3 shrink-0" />
            {!ledgerEnabled
              ? "契约台账：全局未启用"
              : s.id === ledgerSource
                ? `契约台账：来源阶段 · ${LEDGER_MODE_TEXT[ledgerModeOf(s)].label}`
                : `契约台账：${LEDGER_MODE_TEXT[ledgerModeOf(s)].label}`}
          </button>
        )}
        {/* 次要信息：执行器 / 模型 / 创建者。长模型名靠 title 查全名，不再挤掉上游。 */}
        <div
          className="mt-0.5 truncate text-[11px] text-fg-3"
          title={`${s.kind || "doc"} · ${s.provider || "默认供应商"}${s.model ? `/${s.model}` : ""}`}
        >
          {s.kind || "doc"} · {s.provider || "默认供应商"}{s.model ? `/${s.model}` : ""}{s.is_custom && s.created_by ? ` · 创建者 ${s.created_by}` : ""}
        </div>
      </div>
      <div className="flex items-center gap-0.5 shrink-0">
        {isActive && (
          <Button size="sm" variant="ghost" disabled={busy}
            title="更多操作：同层并行 / 上移 / 下移" aria-haspopup="menu"
            aria-expanded={menuFor?.id === s.id}
            onClick={(e) => {
              const r = e.currentTarget.getBoundingClientRect();
              setMenuFor(
                menuFor?.id === s.id
                  ? null
                  : { id: s.id, x: r.right, y: r.bottom + 4 },
              );
            }}>
            <MoreVertical className="h-3.5 w-3.5" />
          </Button>
        )}
        {/* 「移除」只让阶段退出当前流程：阶段定义与已有产出都保留，可随时「使用」加回。
            与「⋯」菜单里的「删除阶段」（删掉自定义定义）是两回事，故用圆圈加减号表达
            「加入 / 退出集合」，不用电源开关（启停）或垃圾桶（删除）图标。
            加入流程是主行动，移除是低频操作，所以只有前者用 primary。 */}
        <Button size="sm" variant={s.enabled ? "ghost" : "primary"} disabled={busy}
          title={s.enabled
            ? "从流程移除该阶段：阶段定义与已有产出保留，可在下方点「使用」加回"
            : "把该阶段加回当前生效流程"}
          onClick={() => toggle(s)}>
          {s.enabled
            ? <><CircleMinus className="h-3.5 w-3.5" /> 移除</>
            : <><CirclePlus className="h-3.5 w-3.5" /> 使用</>}
        </Button>
      </div>
      {menuFor?.id === s.id && (
        <>
          <div className="fixed inset-0 z-[60]" onClick={() => setMenuFor(null)} />
          <div
            className="fixed z-[70] w-40 rounded-lg border border-border bg-card shadow-lg py-1 text-[12px]"
            style={{ top: menuFor.y, right: Math.max(8, window.innerWidth - menuFor.x) }}
          >
            {isActive && (
              <button type="button" disabled={busy || index === 0}
                title={index === 0
                  ? "首个阶段没有可并行的同伴"
                  : s.parallel
                    ? "取消同层并行：断开该阶段的上游（变成独立节点）"
                    : "与上一阶段同层并行：两者同时运行，互不等待"}
                className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-muted disabled:opacity-40"
                onClick={() => { toggleParallel(s); setMenuFor(null); }}>
                <GitMerge className="h-3.5 w-3.5" />
                {s.parallel ? "取消同层并行" : "同层并行"}
              </button>
            )}
            {isActive && (
              <button type="button" disabled={busy || index === 0}
                title="上移" className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-muted disabled:opacity-40"
                onClick={() => { move(index, -1); setMenuFor(null); }}>
                <ArrowUp className="h-3.5 w-3.5" /> 上移
              </button>
            )}
            {isActive && (
              <button type="button" disabled={busy || index === active.length - 1}
                title="下移" className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-muted disabled:opacity-40"
                onClick={() => { move(index, 1); setMenuFor(null); }}>
                <ArrowDown className="h-3.5 w-3.5" /> 下移
              </button>
            )}
            {s.is_custom && canEdit(s) && (
              <>
                <div className="my-1 h-px bg-border" />
                <button type="button" disabled={busy}
                  title="编辑自定义阶段"
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-muted"
                  onClick={() => { openEdit(s); setMenuFor(null); }}>
                  <Pencil className="h-3.5 w-3.5" /> 编辑阶段
                </button>
                <button type="button" disabled={busy}
                  title="删除自定义阶段"
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-bad-text hover:bg-bad-soft"
                  onClick={() => { remove(s); setMenuFor(null); }}>
                  <Trash2 className="h-3.5 w-3.5" /> 删除阶段
                </button>
              </>
            )}
            {s.is_custom && !canEdit(s) && (
              <div className="px-3 py-1.5 text-[11px] text-muted-foreground">仅创建人可编辑</div>
            )}
          </div>
        </>
      )}
    </div>
    {isActive && needsEdit === s.id && renderNeedsEditor(s)}
    {isActive && ledgerEdit === s.id && renderLedgerEditor(s)}
    </div>
    );
  };

  return (
    <>
    <Modal
      open={open}
      onClose={onClose}
      title="流程编排"
      width="max-w-4xl"
      actions={
        <Button size="sm" variant="ghost" disabled={busy} onClick={reset} title="恢复默认流程">
          <RotateCcw className="h-3.5 w-3.5" /> 恢复默认
        </Button>
      }
    >
      <div className="space-y-4">
        {/* 表单打开时错误显示在表单内部（紧挨提交按钮），结构变更错误才落在顶部 */}
        {err && !formMode && <Callout tone="bad">{err}</Callout>}

        {!cfg ? (
          <div className="flex items-center gap-2 text-muted-foreground p-4">
            <Spinner /> 加载流程配置…
          </div>
        ) : (
          <>
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-2 text-[13px] font-medium text-foreground">
                <GitBranch className="h-4 w-4 text-brand" /> 生效流程（{active.length} 个阶段
                {laneCount > 0 ? ` · ${laneCount} 段可并行` : ""}）
                <Badge tone="brand" title="流程必须是有向无环图（DAG）：连线只建立「前序 → 后继」依赖，不允许成环">DAG</Badge>
                {/* 台账全局口径：一眼看清「这套流程到底有没有契约约束」，
                    关闭时下方的阶段级开关会自动显示为不可点，避免「配了不生效」。 */}
                <Badge
                  tone={ledgerEnabled ? "brand" : "neutral"}
                  title={ledgerEnabled
                    ? `跨系统契约台账已启用：来源阶段「${labelsById[ledgerSource] || ledgerSource || "首个阶段"}」。`
                      + "每个阶段可在行内选择 不涉及 / 只读对齐 / 强制对齐"
                    : "跨系统契约台账已在 config/sdlc.yaml（interaction_ledger.enabled）关闭，阶段级配置暂不生效"}
                >
                  <ScrollText className="mr-1 h-3 w-3" />
                  契约台账{ledgerEnabled ? "" : " · 全局关闭"}
                </Badge>
                <span className="font-normal text-[11px] text-fg-3">· 初始互不依赖，连线后才产生依赖</span>
              </div>
              <div className="flex items-center gap-1.5 flex-wrap">
                {/* 默认没有任何边：「串成线性链」是当前上下文的主行动，故占据唯一主按钮；
                    「新建阶段」是低频的结构变更，降为次级（与阶段模板管理同名、同交互）。 */}
                <Button size="sm" variant="primary" disabled={busy || active.length < 2}
                  title="按当前执行顺序把每个阶段连到前一个（恢复顺序执行）"
                  onClick={() => applyChain("chain")}>
                  <Link2 className="h-3.5 w-3.5" /> 串成线性链
                </Button>
                <Button size="sm" variant="ghost" disabled={busy}
                  title="断开全部依赖，所有阶段回到独立节点"
                  onClick={() => applyChain("clear")}>
                  <Unlink className="h-3.5 w-3.5" /> 全部断开
                </Button>
                <Button size="sm" variant="outline" disabled={busy}
                  title="从阶段定义库选一个已有定义，拷贝一份独立副本到本需求，可独立编辑"
                  onClick={() => void openAssociate()}>
                  <Copy className="h-3.5 w-3.5" /> 复用阶段
                </Button>
                <Button size="sm" variant="outline" disabled={busy || !!formMode}
                  onClick={openCreate} title="与「阶段模板管理」同一个新建表单；展开在工具条下方">
                  <Plus className="h-3.5 w-3.5" /> 新建阶段
                </Button>
              </div>
            </div>

            {/* 与「阶段模板管理 → 自定义阶段」完全同一张表单卡片，且同样展开在工具条正下方：
                不再把表单藏到长列表最底部（点完按钮常常看不见）。 */}
            {formMode && (
              <CustomStageForm
                key={formKey}
                mode={formMode}
                requirementId={requirementId}
                requirementName={requirementName}
                providers={providers}
                defaultOrder={active.length + 1}
                seed={formSeed}
                busy={busy}
                error={err}
                onCancel={() => setFormMode(null)}
                onSubmit={submitForm}
              />
            )}

            {/* 一片散点时的引导：默认没有依赖，多数人其实想要顺序执行。
                工具条里已经有唯一的主按钮，这里不再重复放一个同名 CTA，避免同一动作两处决策。 */}
            {active.length > 1 && active.every((s) => !(s.input_doc_types || []).length) && (
              <Callout tone="warn" icon={<Unlink className="h-3.5 w-3.5" />}>
                当前 {active.length} 个阶段互不依赖，都可以单独运行。想要「上一步确认后才跑下一步」，
                点上方「串成线性链」一次性连好；也可以直接在流程图里拖节点连线。
              </Callout>
            )}

            {active.length > 0 && (
              <div className="rounded-xl border border-border bg-muted/30 p-2.5">
                <div className="flex items-start justify-between gap-2 px-1 pb-2">
                  <div className="min-w-0">
                    {/* 术语修正：节点是横向同层排布，说「同列」与视觉矛盾 */}
                    <div className="text-[11px] font-medium text-fg-2">
                      流程图 · 拖节点连线 / 点连线断开 / 点节点改上游 · 同一层内的阶段可并行
                    </div>
                  </div>
                  <button
                    className="shrink-0 rounded-md px-2 py-1 text-[11px] text-fg-2 hover:bg-muted hover:text-brand transition-colors"
                    title="复制 mermaid 源码，可粘到任何 mermaid 编辑器 / 文档里"
                    onClick={copyFlowSource}
                  >
                    复制源码
                  </button>
                </div>
                <PipelineFlowchart
                  chart={flow.chart}
                  idByKey={flow.idByKey}
                  onNodeClick={focusStageRow}
                  onConnect={connectStages}
                  onCutEdge={cutEdge}
                />
                {/* 图例与列表状态徽标共用同一个组件；右侧「合计」让计数可被一眼核对 */}
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5 mt-2 pt-2 px-1 border-t border-border">
                  <span className="text-[11px] font-medium text-fg-3">进度图例</span>
                  {(Object.keys(FLOW_STATUS_LABEL) as FlowStatus[]).map((st) => (
                    <StatusBadge
                      key={st}
                      status={st as StatusTone}
                      label={FLOW_STATUS_LABEL[st]}
                      count={statusCounts[st]}
                      className={statusCounts[st] ? "" : "opacity-60"}
                    />
                  ))}
                  <span className="ml-auto text-[11px] text-fg-3">合计 {active.length} 个阶段</span>
                </div>
              </div>
            )}

            <div className="space-y-2">
              {/* 独立 / 串行阶段：统一收进一个 2 列网格，自动两个一排 */}
              {singleStages.length > 0 && (
                <div className="grid grid-cols-2 gap-2">
                  {singleStages.map((s) => {
                    const idx = active.findIndex((x) => x.id === s.id);
                    return renderRow(s, idx, true, { seq: String(idx + 1) });
                  })}
                </div>
              )}
              {/* 并行泳道：各自成块，成员同号加字母后缀（3a / 3b），可整段就地起跑 */}
              {laneGroups.map((g) => {
                const seqOf = (sid: string) =>
                  String(active.findIndex((x) => x.id === sid) + 1);
                return (
                  <div key={g.head}
                    className="rounded-xl border border-brand/30 bg-brand/5 p-2 space-y-1.5">
                    <div className="flex items-center justify-between gap-2 px-1 pt-0.5">
                      <div className="flex items-center gap-1.5 text-[12px] font-medium text-brand">
                        <GitMerge className="h-3.5 w-3.5" />
                        第 {g.layer + 1} 层 · {g.members.length} 个阶段可并行
                        <span className="font-normal text-muted-foreground">
                          （上游
                          {(g.members[0].input_doc_types || [])
                            .map((id) => labelsById[id] || id).join("、") || "无"}
                          ，彼此互不等待）
                        </span>
                      </div>
                      {canRun && (
                        <Button size="sm" variant="outline" disabled={busy || groupBusy || !executionAvailable}
                          title={codebaseId
                            ? "在当前系统下同时启动本段全部阶段（各自沿用自身模型 / 执行器）"
                            : "在当前（未分系统）上下文下同时启动本段全部阶段"}
                          onClick={() => void runGroup(g.members)}>
                          <Play className="h-3.5 w-3.5" /> 并行运行本组
                        </Button>
                      )}
                    </div>
                    <div className="grid grid-cols-2 gap-2 border-l-2 border-brand/25 pl-2">
                      {g.members.map((s, mi) => renderRow(
                        s, active.findIndex((x) => x.id === s.id), true,
                        { seq: `${seqOf(g.head)}${String.fromCharCode(97 + mi)}`, inGroup: true }))}
                    </div>
                  </div>
                );
              })}
            </div>

            {inactive.length > 0 && (
              <div className="space-y-2">
                {/* 分区名与说明分级：先把「已移除」给扫读，再解释这个动作可逆、不等于删除 */}
                <div className="flex flex-wrap items-baseline gap-x-2 pt-1">
                  <span className="text-[12px] font-medium text-fg-2">
                    已移除（{inactive.length}）
                  </span>
                  <span className="text-[11px] text-fg-3">
                    未参与当前流程 · 阶段定义与已有产出保留，点「使用」即可加回
                  </span>
                </div>
                {inactive.map((s) => renderRow(s, -1, false))}
              </div>
            )}

          </>
        )}
      </div>
    </Modal>

    <Modal
      open={assocOpen}
      onClose={() => setAssocOpen(false)}
      title="复用阶段（拷贝为独立副本）"
      width="max-w-2xl"
    >
      <div className="space-y-4">
        {assocLoading && (
          <div className="flex items-center gap-2 text-xs text-muted-foreground py-4">
            <Spinner className="h-4 w-4" /> 加载阶段定义库…
          </div>
        )}
        {assocErr && <p className="text-[12px] text-bad font-medium">{assocErr}</p>}

        <section className="space-y-1.5">
          <div className="text-[12px] font-medium text-foreground">内置阶段模板</div>
          <div className="grid grid-cols-2 gap-2">
            {assocBuiltin.map((t) => (
              <button
                key={t.stage_id}
                type="button"
                onClick={() => startAssociate({
                  id: t.stage_id,
                  name: t.name,
                  kind: t.kind,
                  prompt: t.kind === "multi_doc" ? "" : (t.prompts[0]?.default_prompt || ""),
                  phases: t.kind === "multi_doc"
                    ? t.prompts.map((p) => ({ role: p.key, label: p.label, prompt: p.default_prompt }))
                    : undefined,
                  acceptance: t.acceptance.default,
                  skills: t.skills.default,
                })}
                className="space-y-0.5 rounded-lg border border-border bg-card px-3 py-2 text-left transition hover:border-brand hover:bg-brand/5"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[13px] font-medium text-foreground truncate">{t.name}</span>
                  <span className="shrink-0 text-[11px] text-muted-foreground">
                    {executorLabel(t)}
                  </span>
                </div>
              </button>
            ))}
          </div>
        </section>

        <section className="space-y-1.5">
          <div className="text-[12px] font-medium text-foreground">自定义阶段（跨需求）</div>
          {!assocLoading && assocCustom.length === 0 && (
            <p className="py-1 text-[11px] text-muted-foreground">暂无自定义阶段。</p>
          )}
          <div className="grid grid-cols-2 gap-2">
            {assocCustom.map((d) => {
              const def = d.definition || {};
              return (
                <button
                  key={`${d.requirement_id}:${d.id}`}
                  type="button"
                  onClick={() => startAssociate({
                    id: d.id,
                    name: d.name,
                    kind: d.kind,
                    execution_mode: def.execution_mode,
                    provider: def.provider,
                    model: def.model,
                    prompt: def.prompt,
                    acceptance: def.acceptance,
                    skills: def.skills,
                    phases: (def.phases || []) as Array<{ role: string; label?: string; prompt?: string }>,
                  })}
                  className="space-y-0.5 rounded-lg border border-border bg-card px-3 py-2 text-left transition hover:border-brand hover:bg-brand/5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-[13px] font-medium text-foreground">{d.name}</span>
                    <ShareScopeBadge value={d} />
                  </div>
                  <div className="truncate text-[11px] text-muted-foreground">
                    {d.created_by || "—"} · {d.source_requirement_name}
                  </div>
                </button>
              );
            })}
          </div>
        </section>
      </div>
    </Modal>
    </>
  );
}
