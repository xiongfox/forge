import { useCallback, useEffect, useRef, useState } from "react";
import { api, type StageInfo, type ReviewScope, type SystemRunState } from "../lib/api";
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
}

/** 缺章自愈环状态：待补章节清单 + 归属阶段 */
export interface SectionFillState {
  stageId: string;
  entries: { section_id: string; guidance: string; kind?: string }[];
}

export function useStageRun(deps: StageRunDeps) {
  const {
    selectedId, currentCodebaseId, stages, provider, model,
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
  const [streamText, setStreamText] = useState("");
  // 本次运行的状态播报（banner / notice 事件）：阶段入口、评审范围、保存结果等。
  // 与 streamText（文档正文）严格分离——它不算「实时产出」，否则阶段刚启动就会把
  // 思考过程（S0）提前收起。用数组并按文本去重，兼容断线重连的缓冲补发。
  const [streamBanners, setStreamBanners] = useState<string[]>([]);
  // 本次运行的思考过程（thought 事件累加）+ 归属阶段：完成后仍可回看，但只在所属
  // 阶段卡片展示；切换阶段 / 切换需求 / 再次运行都会重置，避免串显到别的阶段
  const [streamThought, setStreamThought] = useState("");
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

  // 切换需求 → 掐断上一需求的流并重置运行态视图（A6：否则旧连接永不释放，
  // 其正文继续 append 到新需求看板，表现为串显 / 正文翻倍）。
  // 原由 loadRequirement 在切换时显式清空，现收拢到此 hook，按 selectedId 变化触发。
  useEffect(() => {
    abortAllConnections();
    // 事件序号属于上一需求的运行会话：不清会让新需求同阶段从旧 cursor 起读，
    // 既漏掉新会话的开头事件，也会因高水位误杀新事件。
    cursorRef.current.clear();
    seenSeqRef.current.clear();
    setRunningStage(null);
    setStreamText("");
    setStreamThought("");
    setStreamBanners([]);
    setThoughtStage(null);
    // 并行运行状态属于上一需求的系统清单，切需求必须清空（否则胶囊会串到新需求）
    setSystemRuns({});
    setPollStage(null);
  }, [selectedId, abortAllConnections]);

  // 卸载（刷新 / 路由离开）同样释放连接
  useEffect(() => () => abortAllConnections(), [abortAllConnections]);

  const handleRun = async (stageId: string, fixMode?: "run" | "reflection_fix" | "section_fill" | null) => {
    if (!selectedId) return;
    // review 阶段：必须先在「编辑需求 · 关联代码库」绑定可用代码库（含本地路径），否则引导去绑定
    // （后端 run_stage 有同款校验 + review_config_required 事件兜底）
    if (stageId === "review") {
      let scope: ReviewScope | null = reviewScope;
      if (!scope) {
        try { scope = await api.getReviewScope(selectedId, currentCodebaseId); setReviewScope(scope); }
        catch { scope = null; }
      }
      if (!scope || !scope.ok) {
        openCodebaseSettings();
        push("评审需要先绑定代码库：请在「编辑需求 · 关联代码库」中绑定本需求的 git 仓库（含本地路径与分支）", "err");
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
  const buildRunHandlers = useCallback((stageId: string): RunHandlers => {
    const seqKey = `${stageId}::${currentCodebaseId || ""}`;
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
    onChunk: (t, seq) => { if (acceptSeq(seq)) setStreamText((prev) => prev + t); },
    onThought: (t, seq) => { if (acceptSeq(seq)) setStreamThought((prev) => prev + t); },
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
      openCodebaseSettings();
      push("评审需要先绑定代码库：请在「编辑需求 · 关联代码库」中绑定本需求的 git 仓库（含本地路径与分支）", "err");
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
    };
  }, [push, gateGuide, openCodebaseSettings, setLedgerOpen, selectedId, refreshStages, refreshMeta, currentCodebaseId, refreshLedger]);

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
      // 新一轮运行从序号 0 开始：清掉上一轮的续看进度与去重高水位，
      // 否则新事件的 seq 会被旧高水位误判为重复而全部丢弃。
      cursorRef.current.delete(followKey);
      seenSeqRef.current.delete(followKey);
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
        // 续看必须从上次已消费的序号接着读：从 0 会把服务端缓冲全量补发一遍，
        // 而 followStage(subscribeOnly) 又刻意保留已有实时内容，正文必然翻倍。
        cursor: subscribeOnly ? (cursorRef.current.get(followKey) ?? 0) : 0,
        onCursor: (n) => {
          // 被新连接替换的旧流不得回写进度，避免旧会话序号污染新会话
          if (connectionsRef.current.get(key) === controller) cursorRef.current.set(followKey, n);
        },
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

  /**
   * 并行运行：一次把同一阶段在**所有已绑定系统**上跑起来（跨系统扇出）。
   *
   * 关键取舍：前端只对「当前聚焦系统」订阅 SSE。N 条流同时向同一个 streamText
   * 追加会把正文拼成乱序碎片（本 hook 只有一份实时文本缓冲），所以扇出后当前系统
   * 沿用原订阅链路看实时正文，其余系统的进度由聚合状态胶囊呈现。
   * 后端 `/fanout` 只负责把 N 个后台任务跑起来（与连接解耦），不吞事件流。
   */
  const handleRunAll = useCallback(async (stageId: string) => {
    if (!selectedId) return;
    const st = stages.find((s) => s.id === stageId);
    setRunningStage(stageId);
    setThoughtStage(stageId);
    setStreamText("");
    setStreamThought("");
    setStreamBanners([]);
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
        res.blocked.length ? `${res.blocked.length} 个被上游门禁拦住` : "",
      ].filter(Boolean).join("，");
      push(
        `并行运行「${st?.name ?? stageId}」：${summary || "没有可启动的系统"}`,
        res.blocked.length || !res.started.length ? "info" : "ok"
      );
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
      else setRunningStage(null);
    } catch (e) {
      setRunningStage(null);
      push("并行运行失败：" + (e as Error).message, "err");
    }
  }, [selectedId, stages, provider, model, currentCodebaseId, followStage, push]);

  /**
   * 停止该阶段所有系统正在运行的执行器子进程。
   *
   * 只对执行器（shell）路径的长驻子进程有效；自研（self）路径是单条 HTTP 流式请求，
   * 没有可独立终止的子进程，因此返回 0 时如实说明，不假装已停止。
   */
  const cancelRunAll = useCallback(async (stageId: string) => {
    if (!selectedId) return;
    try {
      const res = await api.cancelStageRunAll(stageId, selectedId);
      push(
        res.count
          ? `已请求停止 ${res.count} 个系统的执行器子进程`
          : "当前没有可停止的执行器（自研路径无长驻子进程，需等本轮结束）",
        res.count ? "ok" : "info"
      );
      if (res.count) {
        // 已请求停止：立即释放本地订阅并收敛运行态，否则「已停止」仍显示实时输出、
        // 轮询也继续跑（旧实现只弹 Toast，什么都没清）。
        abortAllConnections();
        setRunningStage(null);
        setPollStage(null);
        setSystemRuns({});
      }
    } catch (e) {
      push("停止失败：" + (e as Error).message, "err");
    }
  }, [selectedId, push, abortAllConnections]);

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
    streamText, setStreamText,
    streamBanners, setStreamBanners,
    streamThought, setStreamThought,
    thoughtStage, setThoughtStage,
    exemption, setExemption,
    sectionFill, setSectionFill,
    // 并行运行：逐系统状态 + 一次扇出启动全部系统 + 一次停止全部执行器
    systemRuns, pollStage,
    handleRun, handleRunAll, cancelRunAll, followStage,
  };
}
