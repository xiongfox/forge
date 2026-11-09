import { useCallback, useEffect, useRef, useState } from "react";
import { api, type StageInfo, type ReviewScope } from "../lib/api";
import { connectStageRun, type RunHandlers, type PendingItem } from "../lib/sse";

/**
 * useStageRun：从 App 上帝组件中抽出的「阶段运行 + SSE 编排」hook（P1-4）。
 *
 * 负责：阶段运行入口 handleRun、事件处理构造 buildRunHandlers、SSE 订阅/续看 followStage，
 * 以及运行态视图状态（runningStage / streamText / streamThought / thoughtStage）与
 * 两类门禁对话框状态（exemption 反思带责豁免、sectionFill 缺章自愈）。
 *
 * 该逻辑深度耦合于「当前需求 / 系统 / 阶段总览 / 供应商模型 / 各类刷新回调」，
 * 故以 deps 对象注入这些跨切面依赖；对外暴露与原组件同名的 state 与 handler，
 * 调用点零改动。
 */
export interface StageRunDeps {
  selectedId: string | null;
  currentCodebaseId: string | null;
  stages: StageInfo[];
  provider: string;
  model: string;
  reviewScope: ReviewScope | null;
  setReviewScope: (v: ReviewScope | null) => void;
  setCodebaseOpen: (v: boolean) => void;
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
}

/** 缺章自愈环状态：待补章节清单 + 归属阶段 */
export interface SectionFillState {
  stageId: string;
  entries: { section_id: string; guidance: string; kind?: string }[];
}

export function useStageRun(deps: StageRunDeps) {
  const {
    selectedId, currentCodebaseId, stages, provider, model,
    reviewScope, setReviewScope, setCodebaseOpen, setLedgerOpen,
    push, connectStageRun, refreshStages, refreshMeta, refreshLedger, gateGuide,
  } = deps;

  const [runningStage, setRunningStage] = useState<string | null>(null);
  // 反思闭环「带责豁免」对话框状态（类型见 ReflectionExemptionState）
  const [exemption, setExemption] = useState<ReflectionExemptionState | null>(null);
  // 缺章自愈环入口（类型见 SectionFillState）：确认被章节契约门禁拦截，且失败项均为
  // 「纯缺章」（kind=missing）、本阶段尚未自愈过时，弹此对话框提供「自动补章」一键入口
  // （调用 handleRun(stageId, "section_fill")）。
  const [sectionFill, setSectionFill] = useState<SectionFillState | null>(null);
  const [streamText, setStreamText] = useState("");
  // 本次运行的状态播报（banner / notice 事件）：阶段入口、评审范围、保存结果等。
  // 与 streamText（文档正文）严格分离——它不算「实时产出」，否则阶段刚启动就会把
  // 思考过程（S0）提前收起。用数组并按文本去重，兼容断线重连的缓冲补发。
  const [streamBanners, setStreamBanners] = useState<string[]>([]);
  // 本次运行的思考过程（thought 事件累加）+ 归属阶段：完成后仍可回看，但只在所属
  // 阶段卡片展示；切换阶段 / 切换需求 / 再次运行都会重置，避免串显到别的阶段
  const [streamThought, setStreamThought] = useState("");
  const [thoughtStage, setThoughtStage] = useState<string | null>(null);

  // 防止同一 (阶段, 系统) 重复订阅；连接注册表用于主动取消（A6）。
  const followingRef = useRef<Set<string>>(new Set());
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

  // 切换需求 → 掐断上一需求的流并重置运行态视图（A6：否则旧连接永不释放，
  // 其正文继续 append 到新需求看板，表现为串显 / 正文翻倍）。
  // 原由 loadRequirement 在切换时显式清空，现收拢到此 hook，按 selectedId 变化触发。
  useEffect(() => {
    abortAllConnections();
    setRunningStage(null);
    setStreamText("");
    setStreamThought("");
    setStreamBanners([]);
    setThoughtStage(null);
  }, [selectedId, abortAllConnections]);

  // 卸载（刷新 / 路由离开）同样释放连接
  useEffect(() => () => abortAllConnections(), [abortAllConnections]);

  const handleRun = async (stageId: string, fixMode?: "run" | "reflection_fix" | "section_fill" | null) => {
    if (!selectedId) return;
    // review 阶段：必须先在「关联代码库」绑定可用代码库（含本地路径），否则引导去绑定
    // （后端 run_stage 有同款校验 + review_config_required 事件兜底）
    if (stageId === "review") {
      let scope: ReviewScope | null = reviewScope;
      if (!scope) {
        try { scope = await api.getReviewScope(selectedId, currentCodebaseId); setReviewScope(scope); }
        catch { scope = null; }
      }
      if (!scope || !scope.ok) {
        setCodebaseOpen(true);
        push("评审需要先绑定代码库：请在「代码库」中绑定本需求的 git 仓库（含本地路径与分支）", "err");
        return;
      }
      // 评审范围确认门禁：build 结束后 4 个待确认事项未确认 → 不允许运行评审
      if (!scope.confirmed) {
        push("评审范围尚未确认：请先确认「代码分支 / 本地代码库地址 / 代码时间范围 / 提交记录匹配关键字」4 项后再运行评审", "err");
        return;
      }
    }
    setRunningStage(stageId);
    setStreamText("");
    setStreamThought("");
    setStreamBanners([]);
    setThoughtStage(stageId);   // 思考内容归属本次运行的阶段（完成后在该阶段卡片可回看）
    try {
      // fixMode=reflection_fix 时启动「改进重跑」：后端注入上一轮反思差分反馈并递增 iteration
      await followStage(stageId, false, fixMode ?? null);
    } catch (e) {
      push("运行异常：" + (e as Error).message, "err");
    }
  };

  // 构造阶段运行的事件处理（点击运行 / 重连订阅共用），保证两条路径 UI 表现一致
  const buildRunHandlers = useCallback((stageId: string): RunHandlers => ({
    onChunk: (t) => setStreamText((prev) => prev + t),
    onThought: (t) => setStreamThought((prev) => prev + t),
    // 状态播报：只进状态条，绝不并进 streamText（否则会被误判为「实时产出已开始」）
    onBanner: (t) => setStreamBanners((prev) =>
      prev.includes(t) ? prev : [...prev, t]),
    onError: (m) => { push("运行失败：" + m, "err"); },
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
      setCodebaseOpen(true);
      push("评审需要先绑定代码库：请在「代码库」中绑定本需求的 git 仓库（含本地路径与分支）", "err");
    },
    onReviewCollectFailed: (m) => { push(m, "err"); },
    // 后端门禁兜底：评审范围未确认（签名已失效 / 前端状态滞后）→ 提示先确认
    onReviewScopeUnconfirmed: (m) => {
      push(m, "err");
      if (selectedId) {
        api.getReviewScope(selectedId, currentCodebaseId).then(setReviewScope).catch(() => undefined);
      }
    },
    onDone: async () => {
      if (selectedId) {
        await refreshStages(selectedId, currentCodebaseId);
        await refreshMeta();
        await refreshLedger(selectedId, currentCodebaseId);
      }
    },
  }), [push, gateGuide, setCodebaseOpen, setLedgerOpen, selectedId, refreshStages, refreshMeta, currentCodebaseId, refreshLedger]);

  // 统一的阶段运行连接：启动运行（subscribeOnly=false）或订阅续看（subscribeOnly=true）。
  // 与后端「后台执行」对齐——即使本连接断开（页面切换 / 刷新 / 关闭），后台任务仍跑完并落库；
  // 重新打开阶段时由下方 effect 探测后端运行状态并自动订阅续看。
  const followStage = useCallback(async (stageId: string, subscribeOnly: boolean, fixMode?: "run" | "reflection_fix" | "section_fill" | null) => {
    if (!selectedId) return;
    // 跟随键含系统：多代码库下各系统可并行运行同一阶段，去重/清理须互不干扰
    const followKey = `${stageId}::${currentCodebaseId || ""}`;
    // 进入跟随态：重置并展示运行视图
    setRunningStage(stageId);
    // 仅「启动运行」清空已有实时累积；「订阅续看」（subscribeOnly）保留已显示的实时内容，
    // 否则每次续订 / 重连探测都会把正在滚动的实时输出清空，表现为「实时输出不展示内容」。
    if (!subscribeOnly) {
      setStreamText("");
      setStreamThought("");
      setStreamBanners([]);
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
        signal: controller.signal,
        clientId: clientIdRef.current,
        handlers: buildRunHandlers(stageId),
      });
    } catch (e) {
      // 切需求 / 被新运行替换引发的取消不是异常，不打扰用户
      if (!controller.signal.aborted) push("运行异常：" + (e as Error).message, "err");
    } finally {
      // 仅当本连接仍是登记者才收尾：被 abort 的旧流不得误清新流的运行态 / 互斥键
      if (connectionsRef.current.get(key) === controller) {
        connectionsRef.current.delete(key);
        followingRef.current.delete(key);
        // 仅当本跟随对应阶段仍是当前 runningStage 时才清除（避免误清其它阶段的运行态）
        setRunningStage((cur) => (cur === stageId ? null : cur));
      }
    }
  }, [selectedId, stages, provider, model, currentCodebaseId, connectStageRun, buildRunHandlers, push]);

  return {
    runningStage, setRunningStage,
    streamText, setStreamText,
    streamBanners, setStreamBanners,
    streamThought, setStreamThought,
    thoughtStage, setThoughtStage,
    exemption, setExemption,
    sectionFill, setSectionFill,
    handleRun, followStage,
  };
}
