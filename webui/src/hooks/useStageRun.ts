import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, type StageInfo, type ReviewScope, type SystemRunState, type RequirementLock } from "../lib/api";
import { connectStageRun, type RunHandlers, type PendingItem } from "../lib/sse";
import { usePlane } from "../lib/plane";

/** 单个 (阶段, 系统) 的实时视图。并行多阶段时不能再共用一份缓冲，
 *  否则切到 B 阶段会把 A 阶段的正文/思考一起带过去（串显）。 */
interface StageRunView {
  text: string;
  thought: string;
  banners: string[];
}

const EMPTY_RUN_VIEW: StageRunView = { text: "", thought: "", banners: [] };

/** 视图键与后端会话键同构：同一阶段在不同系统上的输出也必须分开存。 */
const runKey = (stageId: string, codebaseId?: string | null) =>
  `${stageId}::${codebaseId || ""}`;

const stageOfKey = (key: string) => key.split("::", 1)[0];

/**
 * useStageRun：从 App 上帝组件中抽出的「阶段运行 + SSE 编排」hook（P1-4）。
 *
 * 负责：阶段运行入口 handleRun、事件处理构造 buildRunHandlers、SSE 订阅/续看 followStage，
 * 以及**按 (阶段, 系统) 隔离**的运行态视图（多阶段可同时跑，来回切换不串显 / 不互清）与
 * 两类门禁对话框状态（exemption 反思带责豁免、sectionFill 缺章自愈）。
 *
 * 该逻辑深度耦合于「当前需求 / 系统 / 阶段总览 / 供应商模型 / 各类刷新回调」，
 * 故以 deps 对象注入这些跨切面依赖；对外暴露与原组件同名的 state 与 handler，
 * 调用点零改动。
 */
export interface StageRunDeps {
  selectedId: string | null;
  currentCodebaseId: string | null;
  /** 工作台当前展示的阶段。传入后实时输出按它取视图，切换阶段即切到该阶段自己的缓冲。 */
  viewingStage?: string | null;
  stages: StageInfo[];
  provider: string;
  model: string;
  reviewScope: ReviewScope | null;
  setReviewScope: (v: ReviewScope | null) => void;
  /** 评审门禁引导：打开「编辑需求」弹窗并定位到「关联代码库」区块 */
  openCodebaseSettings: () => void;
  setLedgerOpen: (v: boolean) => void;
  push: (m: string, k?: "ok" | "err" | "info") => void;
  connectStageRun: typeof connectStageRun;
  refreshStages: (id: string, cb?: string | null) => Promise<StageInfo[]>;
  refreshMeta: () => Promise<Record<string, string[]>>;
  refreshLedger: (id: string, cb?: string | null) => Promise<void>;
  gateGuide: (groups: { id: string; name: string; count: number }[]) => void;
}

/**
 * 反思带责豁免对话框状态：409 反思质量门禁（reflection_unmet / reflection_stale）时弹出，
 * 携带未达标项清单 + 豁免理由输入；理由非空才允许 confirmWithExemption 放行。
 */
export interface ReflectionExemptionState {
  stageId: string;
  blockedBy: string;
  items: { text?: string; criterion?: string; comment?: string }[];
  suggestions: string[];
  reason: string;
  /** 拦人的是哪个门禁：反思质量（默认）、结论值（评审判不合格 / 通过率不达标）或
   *  代码引用完整性（产出写了清单外且仓库里核不到的 path:line）。
   *  文案与提交字段不同：分别发 exempt_reason / accept_verdict / accept_refs。 */
  kind?: "reflection" | "verdict" | "refs";
  /** kind=verdict 时的原因码：verdict_reject / pass_rate_low / not_executed */
  verdictCodes?: string[];
}

/** 缺章自愈环状态：待补章节清单 + 归属阶段 */
export interface SectionFillState {
  stageId: string;
  entries: { section_id: string; guidance: string; kind?: string }[];
}

/**
 * 确认门驳回反馈闭环状态：确认被结构类门禁（交互格式 / 章节形态 / 结论值）拦下时，
 * 弹此对话框逐条展示驳回意见，并提供「带反馈重跑」一键入口
 * （调用 handleRun(stageId, "gate_fix")；后端会把意见注入提示词定向修订既有产出）。
 */
export interface GateFixState {
  stageId: string;
  blockedBy: string;
  issues: string[];
}

/**
 * 「这次运行被需求锁拒了」的凭据。
 *
 * 为什么要单独一份状态，而不是只 push 一条 toast：占用是**别人的执行**造成的，
 * 用户没有任何操作痕迹可循。toast 3 秒消失后，界面上没有任何地方还能回答
 * 「为什么按钮点了没反应、现在是谁在跑、我该怎么办」——他彻底无法自救。
 * 所以留一条常驻信息（App 用 lib/lockView 合并成唯一一条占用条）直到
 * 被重试 / 忽略 / 锁消失。
 */
export interface RunLockBlock {
  stageId: string;
  stageName?: string | null;
  message: string;
  holder: RequirementLock | null;
}

export function useStageRun(deps: StageRunDeps) {
  // 控制面实例没有执行器：UI 按钮已禁用，这里再兜一层，防止命令面板等程序化入口绕过。
  const { executionAvailable } = usePlane();
  const {
    selectedId, currentCodebaseId, viewingStage, stages, provider, model,
    reviewScope, setReviewScope, openCodebaseSettings, setLedgerOpen,
    push, connectStageRun, refreshStages, refreshMeta, refreshLedger, gateGuide,
  } = deps;

  const [runningStage, setRunningStage] = useState<string | null>(null);
  // 反思闭环「带责豁免」对话框状态（类型见 ReflectionExemptionState）
  const [exemption, setExemption] = useState<ReflectionExemptionState | null>(null);
  // 缺章自愈环入口（类型见 SectionFillState）：确认被章节契约门禁拦截，且失败项均为
  // 「纯缺章」（kind=missing）、本阶段尚未自愈过时，弹此对话框提供「自动补章」一键入口
  // （调用 handleRun(stageId, "section_fill")）。
  const [sectionFill, setSectionFill] = useState<SectionFillState | null>(null);
  // 确认门驳回反馈闭环入口（类型见 GateFixState）：确认被结构类门禁拦下时弹窗，
  // 提供「带反馈重跑」一键入口（调用 handleRun(stageId, "gate_fix")）。
  const [gateFix, setGateFix] = useState<GateFixState | null>(null);
  // 本次运行被需求锁拒绝的凭据（类型见 RunLockBlock）：
  // 只记「用户点了运行但没启动」这一事实，是否展示由 App 合并轮询结果后决定。
  const [runBlock, setRunBlock] = useState<RunLockBlock | null>(null);
  // 实时视图按 (阶段, 系统) 分桶：并行跑 research + plan 时两条流各自累加，
  // 工作台切到哪一阶段就取哪一桶，既不会串显，切回来还能接着看刚才的输出。
  const [runViews, setRunViews] = useState<Record<string, StageRunView>>({});
  // 本地正在跟随的 (阶段, 系统) 键；与后端「后台运行」无关，只表示前端有活跃流。
  const [runningKeys, setRunningKeys] = useState<Record<string, boolean>>({});
  const runningKeysRef = useRef<Record<string, boolean>>({});
  // 后端探测到的在跑阶段（刷新页面后本地尚无订阅时也能显示「并行中」）。
  // 键与 runningKeys 同构，值只在探测 / 订阅收尾时写，不做定时轮询。
  const [remoteRunningKeys, setRemoteRunningKeys] = useState<Record<string, boolean>>({});
  // 没有 viewingStage 的调用方（单测 / 嵌入场景）用手动焦点；跟随启动会把它指向该阶段。
  const [manualFocusKey, setManualFocusKey] = useState<string>("::");
  const focusKey = viewingStage ? runKey(viewingStage, currentCodebaseId) : manualFocusKey;
  const currentView = runViews[focusKey] ?? EMPTY_RUN_VIEW;
  const streamText = currentView.text;
  const streamThought = currentView.thought;
  const streamBanners = currentView.banners;
  // thoughtStage 保留为「最近一次跟随的阶段」，供老调用方判断归属；
  // 真正的视图归属已改由 focusKey 决定。
  const [thoughtStage, setThoughtStage] = useState<string | null>(null);
  // 并行运行的逐系统状态（key = codebase_id，空串=无系统）：扇出后由聚合状态轮询填充，
  // 供阶段卡片渲染「哪些系统在跑 / 已完成 / 被门禁拦下」。
  const [systemRuns, setSystemRuns] = useState<Record<string, SystemRunState>>({});
  // 正在轮询聚合状态的阶段 id（null=未轮询）
  const [pollStage, setPollStage] = useState<string | null>(null);

  // 防止同一 (阶段, 系统) 重复订阅；连接注册表用于主动取消（A6）。
  const followingRef = useRef<Set<string>>(new Set());
  // 每个 (阶段,系统) 已消费到的事件序号。订阅续看若不透传它，GET /stream 会把缓冲
  // 事件从 0 全量补发；而续看刻意保留已显示的实时内容，两者叠加即正文/思考翻倍。
  const cursorRef = useRef<Map<string, number>>(new Map());
  // 事件序号高水位：服务端补发边界事件 / 多流并存时，按 seq 幂等丢弃重复内容。
  const seenSeqRef = useRef<Map<string, number>>(new Map());
  // 活跃 SSE 连接：键与 followingRef 的互斥键一致，值是可中止该流的控制器。
  const connectionsRef = useRef<Map<string, AbortController>>(new Map());
  // 同一浏览器标签页的稳定标识：后端据此替换残留的旧订阅，避免双流并存。
  const clientIdRef = useRef<string>(
    `web-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  );

  const abortAllConnections = useCallback(() => {
    for (const controller of connectionsRef.current.values()) controller.abort();
    connectionsRef.current.clear();
    followingRef.current.clear();
  }, []);

  /** 只掐某阶段（含其订阅续看）的流：并行跑多阶段时，停止 A 不能把 B 的流也掐了。 */
  const abortStageConnections = useCallback((stageId: string) => {
    const prefix = `${stageId}::`;
    for (const key of Array.from(connectionsRef.current.keys())) {
      const bare = key.startsWith("sub::") ? key.slice(5) : key;
      if (!bare.startsWith(prefix)) continue;
      connectionsRef.current.get(key)?.abort();
      connectionsRef.current.delete(key);
      followingRef.current.delete(key);
    }
  }, []);

  /** 按视图键写实时内容；键不存在时从空视图起，避免并行阶段互相覆盖。 */
  const patchView = useCallback((
    key: string,
    patch: Partial<StageRunView> | ((prev: StageRunView) => StageRunView),
  ) => {
    setRunViews((prev) => {
      const old = prev[key] ?? EMPTY_RUN_VIEW;
      return { ...prev, [key]: typeof patch === "function" ? patch(old) : { ...old, ...patch } };
    });
  }, []);

  const setKeyRunning = useCallback((key: string, on: boolean) => {
    const next = { ...runningKeysRef.current, [key]: on };
    runningKeysRef.current = next;
    setRunningKeys(next);
  }, []);

  /** runningStage 是兼容口径（最近一次跟随的阶段）；多阶段判据请用 runningStageIds。 */
  const syncRunningStage = useCallback(() => {
    const active = Object.keys(runningKeysRef.current).filter((k) => runningKeysRef.current[k]);
    setRunningStage(active.length ? stageOfKey(active[active.length - 1]) : null);
  }, []);

  const setStreamText = useCallback((v: string | ((prev: string) => string)) => {
    patchView(focusKey, (prev) => ({
      ...prev,
      text: typeof v === "function" ? v(prev.text) : v,
    }));
  }, [focusKey, patchView]);

  const setStreamThought = useCallback((v: string | ((prev: string) => string)) => {
    patchView(focusKey, (prev) => ({
      ...prev,
      thought: typeof v === "function" ? v(prev.thought) : v,
    }));
  }, [focusKey, patchView]);

  const setStreamBanners = useCallback((v: string[] | ((prev: string[]) => string[])) => {
    patchView(focusKey, (prev) => ({
      ...prev,
      banners: typeof v === "function" ? v(prev.banners) : v,
    }));
  }, [focusKey, patchView]);

  const runningStageIds = useMemo(() => {
    const ids = new Set<string>();
    for (const [key, on] of Object.entries(runningKeys)) if (on) ids.add(stageOfKey(key));
    for (const [key, on] of Object.entries(remoteRunningKeys)) if (on) ids.add(stageOfKey(key));
    return Array.from(ids);
  }, [runningKeys, remoteRunningKeys]);

  // 切换需求 → 掐断上一需求的流并重置运行态视图（A6：否则旧连接永不释放，
  // 其正文继续 append 到新需求看板，表现为串显 / 正文翻倍）。
  // 原由 loadRequirement 在切换时显式清空，现收拢到此 hook，按 selectedId 变化触发。
  useEffect(() => {
    abortAllConnections();
    // 事件序号属于上一需求的运行会话：不清会让新需求同阶段从旧 cursor 起读，
    // 既漏掉新会话的开头事件，也会因高水位误杀新事件。
    cursorRef.current.clear();
    seenSeqRef.current.clear();
    runningKeysRef.current = {};
    setRunningKeys({});
    setRemoteRunningKeys({});
    setRunViews({});
    setManualFocusKey("::");
    setRunningStage(null);
    setThoughtStage(null);
    // 占用凭据属于上一需求：留着会把「张工在跑」挂到另一个需求上
    setRunBlock(null);
    // 并行运行状态属于上一需求的系统清单，切需求必须清空（否则胶囊会串到新需求）
    setSystemRuns({});
    setPollStage(null);
  }, [selectedId, abortAllConnections]);

  // 卸载（刷新 / 路由离开）同样释放连接
  useEffect(() => () => abortAllConnections(), [abortAllConnections]);

  // 刷新页面后本地没有任何订阅，但后端仍可能有多个阶段在跑：开局探测一次，
  // 让「并行中」胶囊与步骤条状态从第一帧就正确；不做轮询，避免给每个阶段常驻请求。
  // 探测走 /status（后端只读 Agent 任务表，与订阅同一事实源）。
  const stageIdsKey = stages.map((s) => s.id).join(",");
  useEffect(() => {
    if (!selectedId || !stageIdsKey) return;
    let cancelled = false;
    const ids = stageIdsKey.split(",").filter(Boolean);
    void (async () => {
      const pairs = await Promise.allSettled(ids.map(async (sid) => [
        runKey(sid, currentCodebaseId),
        !!(await api.getStageRunStatus(sid, selectedId, currentCodebaseId)).running,
      ] as const));
      if (cancelled) return;
      const next: Record<string, boolean> = {};
      for (const p of pairs) if (p.status === "fulfilled") next[p.value[0]] = p.value[1];
      setRemoteRunningKeys(next);
    })();
    return () => { cancelled = true; };
  }, [selectedId, currentCodebaseId, stageIdsKey]);

  const handleRun = async (stageId: string, fixMode?: "run" | "reflection_fix" | "section_fill" | "gate_fix" | null) => {
    if (!selectedId || !executionAvailable) return;
    // review 阶段：必须先在「编辑需求 · 关联代码库」绑定可用代码库（含本地路径），否则引导去绑定
    // （后端 run_stage 有同款校验 + review_config_required 事件兜底）
    if (stageId === "review") {
      // 范围状态**现取**，不拿缓存判门禁：确认动作发生在评审卡片的「待确认事项」区，
      // 确认后阶段总览会重刷（待确认项清空、按钮恢复可点），但 reviewScope 是另一份状态，
      // 不会跟着变。旧实现优先用缓存 → 出现死循环：卡片上已经看不到待确认项、按钮亮着，
      // 点下去却被一句「评审范围尚未确认」弹回来，而且没有任何地方能把它变回已确认。
      let scope: ReviewScope | null = null;
      try {
        scope = await api.getReviewScope(selectedId, currentCodebaseId);
        setReviewScope(scope);
      } catch {
        // 采集失败（网络 / git 异常）：保守回落到缓存。后端 run_stage 有同款门禁兜底，
        // 落到后端只会得到结构化事件，不会「无代码空评审」。
        scope = reviewScope;
      }
      if (!scope || !scope.ok) {
        openCodebaseSettings();
        push("评审需要先绑定代码库：请在「编辑需求 · 关联代码库」中绑定本需求的 git 仓库（含本地路径与分支）", "err");
        return;
      }
      // 自定义范围参数重采失败：明确告知原因，绝不让用户「以为改了范围、实际按旧范围跑」
      if (scope.scope_error) {
        push("评审范围无法生效：" + scope.scope_error + "——请调整审查范围参数后重试", "err");
        try { await refreshStages(selectedId, currentCodebaseId); } catch { /* 刷新失败不阻断提示 */ }
        return;
      }
      // 评审范围确认门禁：范围是 review 的前置条件，须在卡片顶部「评审范围」面板
      // 点「确认此范围」后放行；调参后会回到「待确认」，必须重新确认。
      if (!scope.confirmed) {
        const stale = scope.stale_reason ? `（${scope.stale_reason}）` : "";
        push(
          `评审范围尚未确认${stale}——请在评审卡片顶部的「评审范围」面板核对生效范围后点「确认此范围」，再运行评审`,
          "err",
        );
        // 重刷阶段总览：让阶段卡片立即刷新（范围状态在前置条件面板上）
        try { await refreshStages(selectedId, currentCodebaseId); } catch { /* 刷新失败不阻断提示 */ }
        return;
      }
    }
    // 清屏 / 焦点 / 运行态都由 followStage 按 (阶段, 系统) 处理：
    // 这里不能再动全局缓冲，否则并行中的其它阶段内容会被一起抹掉。
    // 新一轮运行先从「无占用」开始：上一轮的占用条若还挂着，会跟这次的运行态同屏矛盾
    setRunBlock(null);
    try {
      // fixMode=reflection_fix 时启动「改进重跑」：后端注入上一轮反思差分反馈并递增 iteration
      await followStage(stageId, false, fixMode ?? null);
    } catch (e) {
      push("运行异常：" + (e as Error).message, "err");
    }
  };

  /** 运行收尾的统一刷新：阶段总览 + 产出正文 + 需求摘要 + 交互台账。
   *
   * 三个来源共用它——`onDone`（正常收尾）、流结束兜底、并行运行轮询结束——避免各写一份
   * 而漏项。**任何一步失败都不抛出**：它是收尾动作，抛出去只会变成 unhandled rejection，
   * 而「少刷一个台账」远不如「整个收尾被打断」严重。 */
  const refreshAfterRun = useCallback(async (reqId: string, cb: string | null) => {
    try {
      await refreshStages(reqId, cb);
    } catch {
      // 阶段总览刷新失败：保留现有看板，等下一次交互（切阶段 / 手工刷新）再试
    }
    await Promise.allSettled([refreshMeta(), refreshLedger(reqId, cb)]);
  }, [refreshStages, refreshMeta, refreshLedger]);

  // 构造阶段运行的事件处理（点击运行 / 重连订阅共用），保证两条路径 UI 表现一致
  const buildRunHandlers = useCallback((stageId: string, markSettled?: () => void, viewKey?: string): RunHandlers => {
    const key = viewKey ?? runKey(stageId, currentCodebaseId);
    const seqKey = key;
    // 同一 (阶段,系统) 只接受严格递增的事件序号；启动运行会在 followStage 里清空
    // 高水位，否则新一轮从 0 开始的事件会被上一轮的高水位全部误杀。
    const acceptSeq = (seq?: number) => {
      if (seq === undefined) return true;   // 未带序号的旧调用方保持原行为
      const last = seenSeqRef.current.get(seqKey) ?? 0;
      if (seq <= last) return false;
      seenSeqRef.current.set(seqKey, seq);
      return true;
    };
    return {
    onChunk: (t, seq) => {
      if (!acceptSeq(seq)) return;
      patchView(key, (prev) => ({ ...prev, text: prev.text + t }));
    },
    onThought: (t, seq) => {
      if (!acceptSeq(seq)) return;
      patchView(key, (prev) => ({ ...prev, thought: prev.thought + t }));
    },
    // 状态播报：只进本阶段状态条，绝不并进正文（否则会被误判为「实时产出已开始」）
    onBanner: (t) => patchView(key, (prev) => ({
      ...prev,
      banners: prev.banners.includes(t) ? prev.banners : [...prev.banners, t],
    })),
    onError: (m) => { push("运行失败：" + m, "err"); },
    // 需求被别的执行占着（跨用户 / 跨节点）：本机没有可订阅的会话，不能当「已在跑」处理。
    // 这里只留凭据，展示交给 App 的单一占用条（避免「顶部一条 + 卡片一条」说同一件事）。
    onLocked: (d) => setRunBlock({
      stageId,
      stageName: stages.find((s) => s.id === stageId)?.name ?? null,
      message: d.message || "",
      holder: d.holder ?? null,
    }),
    onBlocked: (items: PendingItem[]) => {
      // 运行门禁：上游尚有未确认事项 → 不弹窗罗列他阶段事项（每阶段只展示自己的
      // 待确认 / 已确认事项），仅按阶段汇总计数并定位到对应阶段卡片逐项确认
      if (!items || items.length === 0) return;
      // 跨系统交互契约台账门禁：台账不是管道阶段（没有对应卡片），直接打开台账弹窗
      const ledgerItems = items.filter((it) => it.stage === "interaction_ledger");
      if (ledgerItems.length > 0) {
        setLedgerOpen(true);
        push(
          `跨系统交互契约尚有 ${ledgerItems.length} 条未闭环（待确认 / 争议），请先在台账中逐条确认`,
          "info"
        );
        if (selectedId) refreshLedger(selectedId, currentCodebaseId);
        if (ledgerItems.length === items.length) return;
      }
      const groups = new Map<string, { name: string; count: number }>();
      for (const it of items) {
        if (it.stage === "interaction_ledger") continue;
        const g = groups.get(it.stage) || { name: it.stageName, count: 0 };
        g.count += 1;
        groups.set(it.stage, g);
      }
      gateGuide(Array.from(groups.entries()).map(([id, g]) => ({ id, name: g.name, count: g.count })));
    },
    onReviewConfigRequired: () => {
      openCodebaseSettings();
      push("评审需要先绑定代码库：请在「编辑需求 · 关联代码库」中绑定本需求的 git 仓库（含本地路径与分支）", "err");
    },
    onReviewCollectFailed: (m) => { push(m, "err"); },    // 执行器本机未登录：不是「运行失败」，给可照做的登录步骤；登录后直接重跑即可
    onExecutorLoginRequired: (m) => { push(m, "err"); },
    // 代码可信门禁：绑定分支 ≠ 本地检出。这是「结论看起来跟真的一样」的失真源头，
    // 提示里必须同时给两条出路：切分支，或改绑定（分支名写错时后者才是对的）。
    onBindingUntrusted: (m) => { push(m, "err"); },
    // 构建副本待处理（未执行即拦截，不是运行失败）：提示去卡片「构建副本」区域
    // 合入绑定分支或丢弃副本；卡片上的拦截留痕由运行结束后刷新带出（含「处理构建副本」按钮）
    onBuildSandboxPending: (m) => { push(m, "err"); },
    // 后端门禁兜底：评审范围未确认（签名已失效 / 前端状态滞后）→ 提示先确认
    onReviewScopeUnconfirmed: (m) => {
      push(m, "err");
      if (selectedId) {
        api.getReviewScope(selectedId, currentCodebaseId).then(setReviewScope).catch(() => undefined);
      }
    },
    onDone: async () => {
      // 标记「本轮已刷新」：流结束后的兜底刷新据此跳过，避免一次运行刷两遍
      markSettled?.();
      if (selectedId) await refreshAfterRun(selectedId, currentCodebaseId);
    },
    };
  }, [push, gateGuide, openCodebaseSettings, setLedgerOpen, selectedId, refreshAfterRun, currentCodebaseId, refreshLedger, stages, patchView]);

  // 统一的阶段运行连接：启动运行（subscribeOnly=false）或订阅续看（subscribeOnly=true）。
  // 与后端「后台执行」对齐——即使本连接断开（页面切换 / 刷新 / 关闭），后台任务仍跑完并落库；
  // 重新打开阶段时由下方 effect 探测后端运行状态并自动订阅续看。
  const followStage = useCallback(async (stageId: string, subscribeOnly: boolean, fixMode?: "run" | "reflection_fix" | "section_fill" | "gate_fix" | null) => {
    if (!selectedId) return;
    // 跟随键含系统：多代码库下各系统可并行运行同一阶段，去重/清理须互不干扰
    const followKey = runKey(stageId, currentCodebaseId);
    // 进入跟随态：只标记本 (阶段, 系统)，不动其它并行阶段的运行态
    setRunningStage(stageId);
    setKeyRunning(followKey, true);
    setRemoteRunningKeys((prev) => ({ ...prev, [followKey]: false }));
    // 仅「启动运行」清空**本键**已有实时累积；「订阅续看」保留已显示内容，
    // 否则每次续订 / 重连探测都会把正在滚动的实时输出清空。
    if (!subscribeOnly) {
      // 新一轮运行从序号 0 开始：清掉上一轮的续看进度与去重高水位，
      // 否则新事件的 seq 会被旧高水位误判为重复而全部丢弃。
      cursorRef.current.delete(followKey);
      seenSeqRef.current.delete(followKey);
      patchView(followKey, EMPTY_RUN_VIEW);
      setManualFocusKey(followKey);
    }
    setThoughtStage(stageId);
    // 启动运行（subscribeOnly=false）与订阅续看（subscribeOnly=true）用不同键互斥：
    // - 启动运行键 followKey：防止同一阶段重复 POST 双跑；
    // - 订阅续看键 sub::followKey：防止多条订阅流并存导致正文翻倍。
    // 若启动运行实例仍在（followKey 存在），订阅续看不重复发起，由启动实例持续消费；
    // 启动实例因刷新 / 切阶段被浏览器取消后，订阅续看可独立接管续看，避免「实时输出空白」。
    const subKey = `sub::${followKey}`;
    if (subscribeOnly) {
      if (followingRef.current.has(followKey) || followingRef.current.has(subKey)) return;
      followingRef.current.add(subKey);
    } else {
      if (followingRef.current.has(followKey)) return;
      // A6：用户主动重新运行时若已有「订阅续看」流，先掐断它再发 POST，
      // 否则两条流会同时向同一个 streamText append，正文直接翻倍。
      const staleSub = connectionsRef.current.get(subKey);
      if (staleSub) {
        staleSub.abort();
        connectionsRef.current.delete(subKey);
        followingRef.current.delete(subKey);
      }
      followingRef.current.add(followKey);
    }
    const key = subscribeOnly ? subKey : followKey;
    const controller = new AbortController();
    connectionsRef.current.set(key, controller);
    // 本轮是否已经收尾刷新过。`done` 事件是**尽力而为**的：服务端事件缓冲会截断
    // （推理模型 thought+content 双流，长跑很容易超 5000 条），旧实现下截断会让订阅者
    // 在缓冲取尽时静默结束、done 永不送达，前端因此不刷新——阶段跑完但看板 / 文档还是
    // 旧的，只能手工刷新页面。所以流一旦自然结束、而本轮尚未刷新过，这里补一次。
    let settled = false;
    const markSettled = () => { settled = true; };
    // 本轮是否**真的开出过事件流**。见 sse.onOpen 的说明：探测不到活跃任务 / 任务已清理
    // 都是「什么都没连上就返回」的稳态，此时绝不能触发收尾刷新——刷新会生成新的
    // stages 数组 → followStage 身份变化 → 上层「后端还在跑」的探测 effect 重跑 →
    // 又走一次 subscribeOnly → 再刷新……形成自激刷新环（真实现象：整页持续闪烁、
    // 后端被 /stages + /stage/output/* + /status + /tasks/active 打成刷屏）。
    let opened = false;
    try {
      const st = stages.find((s) => s.id === stageId);
      await connectStageRun({
        stage: stageId,
        requirementId: selectedId,
        provider: st?.provider ?? provider,
        model: st?.model ?? model,
        mode: st?.execution_mode,
        shellCli: st?.shell_cli,
        codebaseId: currentCodebaseId,
        fixMode: fixMode ?? null,
        subscribeOnly,
        // 续看必须从上次已消费的序号接着读：从 0 会把服务端缓冲全量补发一遍，
        // 而 followStage(subscribeOnly) 又刻意保留已有实时内容，正文必然翻倍。
        cursor: subscribeOnly ? (cursorRef.current.get(followKey) ?? 0) : 0,
        onCursor: (n) => {
          // 被新连接替换的旧流不得回写进度，避免旧会话序号污染新会话
          if (connectionsRef.current.get(key) === controller) cursorRef.current.set(followKey, n);
        },
        signal: controller.signal,
        clientId: clientIdRef.current,
        onOpen: () => { opened = true; },
        handlers: buildRunHandlers(stageId, markSettled, followKey),
      });
    } catch (e) {
      // 切需求 / 被新运行替换引发的取消不是异常，不打扰用户
      if (!controller.signal.aborted) push("运行异常：" + (e as Error).message, "err");
    } finally {
      // 仅当本连接仍是登记者才收尾：被 abort 的旧流不得误清新流的运行态 / 互斥键
      if (connectionsRef.current.get(key) === controller) {
        connectionsRef.current.delete(key);
        followingRef.current.delete(key);
        // 只清本键：其它并行阶段仍在跑时保留它们的「运行中」状态与实时视图
        setKeyRunning(followKey, false);
        setRemoteRunningKeys((prev) => ({ ...prev, [followKey]: false }));
        syncRunningStage();
        // 兜底刷新：流自然结束（非用户取消）但整轮没收到 done → 补一次，
        // 保证「阶段执行完即可看到新文档」。用户取消（切需求 / 重新运行 abort）不刷，
        // 那会把旧需求的请求打回来。
        // `opened` 是硬前置：一次「没连上任何流」的订阅尝试（探测无活跃任务 / 404）
        // 不构成「运行结束」，刷新它只会把上层探测引成自激环。
        if (opened && !settled && !controller.signal.aborted && selectedId) {
          await refreshAfterRun(selectedId, currentCodebaseId);
        }
      }
    }
  }, [selectedId, stages, provider, model, currentCodebaseId, connectStageRun, buildRunHandlers, push, refreshAfterRun, patchView, setKeyRunning, syncRunningStage]);

  /** 并行组启动后，把**每个**已启动阶段都挂上自己的 SSE（原文按阶段分桶，不会互相覆盖）。 */
  const followManyStages = useCallback((stageIds: string[]) => {
    for (const sid of stageIds) void followStage(sid, true);
  }, [followStage]);

  /**
   * 并行运行：一次把同一阶段在**所有已绑定系统**上跑起来（跨系统扇出）。
   *
   * 关键取舍：前端只对「当前聚焦系统」订阅 SSE。N 条流同时向同一个 streamText
   * 追加会把正文拼成乱序碎片（本 hook 只有一份实时文本缓冲），所以扇出后当前系统
   * 沿用原订阅链路看实时正文，其余系统的进度由聚合状态胶囊呈现。
   * 后端 `/fanout` 只负责把 N 个后台任务跑起来（与连接解耦），不吞事件流。
   */
  const handleRunAll = useCallback(async (stageId: string) => {
    if (!selectedId || !executionAvailable) return;
    const st = stages.find((s) => s.id === stageId);
    // 只清本阶段的视图：其它阶段可能正在并行跑，不能跟着清空
    const key = runKey(stageId, currentCodebaseId);
    patchView(key, EMPTY_RUN_VIEW);
    setRemoteRunningKeys((prev) => ({ ...prev, [key]: false }));
    setThoughtStage(stageId);
    setRunBlock(null);
    try {
      const res = await api.fanoutStageRun(stageId, selectedId, {
        provider: st?.provider ?? provider,
        model: st?.model ?? model,
        mode: st?.execution_mode,
        shellCli: st?.shell_cli,
      });
      const summary = [
        res.started.length ? `已启动 ${res.started.length} 个系统` : "",
        res.already_running.length ? `${res.already_running.length} 个已在运行` : "",
        (res.locked?.length ?? 0) ? `${res.locked.length} 个被占用` : "",
        res.blocked.length ? `${res.blocked.length} 个被上游门禁拦住` : "",
      ].filter(Boolean).join("，");
      push(
        `并行运行「${st?.name ?? stageId}」：${summary || "没有可启动的系统"}`,
        res.blocked.length || res.locked?.length || !res.started.length ? "info" : "ok"
      );
      // 被别的执行占着的系统：留成常驻占用条（文案用后端给的那句，前端不拼）
      const firstLocked = (res.locked || [])[0];
      if (firstLocked?.message) {
        setRunBlock({
          stageId,
          stageName: st?.name ?? null,
          message: firstLocked.message,
          holder: firstLocked.holder ?? null,
        });
      }
      if (res.blocked.length) {
        // 逐系统说明差什么：门禁按系统判定，不能只给一个笼统的「有系统不可运行」
        push(
          res.blocked
            .map((b) => `${b.name}：需先确认 ${(b.missing_names.length ? b.missing_names : b.missing).join("、")}`)
            .join("；"),
          "err"
        );
      }
      // 立刻拉一次聚合状态，让胶囊在第一条 SSE 事件前就有内容
      setPollStage(stageId);
      // 当前系统若确实在跑 → 订阅续看它的实时正文（已在运行的系统同样可续看）
      const cur = currentCodebaseId || "";
      const inRun = [...res.started, ...res.already_running]
        .some((x) => (x.codebase_id || "") === cur);
      if (inRun) await followStage(stageId, true);
      else {
        setKeyRunning(key, false);
        syncRunningStage();
      }
    } catch (e) {
      setKeyRunning(key, false);
      syncRunningStage();
      push("并行运行失败：" + (e as Error).message, "err");
    }
  }, [selectedId, stages, provider, model, currentCodebaseId, followStage, push, executionAvailable, patchView, setKeyRunning, syncRunningStage]);

  /**
   * 停止该阶段所有系统正在运行的执行器子进程。
   *
   * 只对执行器（shell）路径的长驻子进程有效；自研（self）路径是单条 HTTP 流式请求，
   * 没有可独立终止的子进程，因此返回 0 时如实说明，不假装已停止。
   */
  const cancelRunAll = useCallback(async (stageId: string) => {
    if (!selectedId || !executionAvailable) return;
    try {
      const res = await api.cancelStageRunAll(stageId, selectedId);
      push(
        res.count
          ? `已请求取消 ${res.count} 个系统的运行任务（节点收到后中止本地执行）`
          : "当前没有进行中的运行任务",
        res.count ? "ok" : "info"
      );
      if (res.count) {
        // 已请求取消：立即释放本地订阅并收敛运行态，否则「已停止」仍显示实时输出、
        // 轮询也继续跑（旧实现只弹 Toast，什么都没清）。
        abortStageConnections(stageId);
        const key = runKey(stageId, currentCodebaseId);
        setKeyRunning(key, false);
        setRemoteRunningKeys((prev) => ({ ...prev, [key]: false }));
        syncRunningStage();
        setPollStage(null);
        setSystemRuns({});
      }
    } catch (e) {
      push("停止失败：" + (e as Error).message, "err");
    }
  }, [selectedId, push, abortStageConnections, setKeyRunning, syncRunningStage, currentCodebaseId, executionAvailable]);

  // 并行运行的聚合状态轮询：还有任一系统在跑就每 2.5s 拉一次；全部结束后停表并
  // 刷新一次阶段总览（非聚焦系统的产出状态由 refreshStages 带回来）。
  useEffect(() => {
    if (!pollStage || !selectedId) return;
    let stop = false;
    let timer: number | undefined;
    const tick = async () => {
      try {
        const res = await api.getStageRunStatusAll(pollStage, selectedId);
        if (stop) return;
        const map: Record<string, SystemRunState> = {};
        for (const s of res.systems) map[s.codebase_id || ""] = s;
        setSystemRuns(map);
        if (res.running) {
          timer = window.setTimeout(tick, 2500);
          return;
        }
        // cleanup 之后不得再写 App 级 state：refreshStages 内部会 setStages/setContent
        if (stop) return;
        setPollStage(null);
        await refreshStages(selectedId, currentCodebaseId);
      } catch {
        // 轮询失败不致命（后端可能短暂抖动）：降频重试，不打扰用户
        if (!stop) timer = window.setTimeout(tick, 6000);
      }
    };
    void tick();
    return () => {
      stop = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [pollStage, selectedId, currentCodebaseId, refreshStages]);

  return {
    runningStage, setRunningStage,
    /** 并行运行的唯一判据：所有在跑阶段（本地跟随 + 后端探测）的 id。 */
    runningStageIds,
    streamText, setStreamText,
    streamBanners, setStreamBanners,
    streamThought, setStreamThought,
    thoughtStage, setThoughtStage,
    exemption, setExemption,
    sectionFill, setSectionFill,
    gateFix, setGateFix,
    // 需求占用：本次运行被锁拒绝的凭据 + 清除入口（展示由 App 合并轮询结果统一决定）
    runBlock, setRunBlock,
    // 并行运行：逐系统状态 + 一次扇出启动全部系统 + 一次停止全部执行器
    systemRuns, pollStage,
    handleRun, handleRunAll, cancelRunAll, followStage, followManyStages,
  };
}
