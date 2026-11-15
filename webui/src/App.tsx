import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  Flag, ChevronLeft, ChevronRight, Focus, Plus, FileText, GitBranch, PanelLeft, Code2,
  MessageSquareCode, Sun, Moon, LogOut, Cpu,
} from "lucide-react";
import { AppHeader } from "./components/AppHeader";
import { AppSkeleton, StageSkeleton } from "./components/AppSkeleton";
import { CommandPalette, type PaletteCommand } from "./components/CommandPalette";
import { HomeWorkbench } from "./components/HomeWorkbench";
import { Sidebar } from "./components/Sidebar";
import { StageCard } from "./components/StageCard";
import { StageStepper } from "./components/StageStepper";
import { StageOverrideDialog } from "./components/StageOverrideDialog";
import { SystemCapsuleBar, type SystemStatus } from "./components/SystemCapsuleBar";
import { CreateRequirementDialog } from "./components/CreateRequirementDialog";
import { RequirementEditDialog } from "./components/RequirementEditDialog";
import { UserManagementDialog } from "./components/UserManagementDialog";
import { Login } from "./components/Login";
import { FullscreenReaderDialog } from "./components/dialogs/FullscreenReaderDialog";
import { InteractionLedgerDialog } from "./components/dialogs/InteractionLedgerDialog";
import { StageTemplateAdminDialog } from "./components/StageTemplateAdminDialog";
import { PipelineCustomizeDialog } from "./components/dialogs/PipelineCustomizeDialog";
import { ProviderConfigDialog } from "./components/dialogs/ProviderConfigDialog";
import { ReflectionExemptionDialog } from "./components/dialogs/ReflectionExemptionDialog";
import { ResetRequirementDialog } from "./components/dialogs/ResetRequirementDialog";
import { SectionFillDialog } from "./components/dialogs/SectionFillDialog";
import { Button, Badge, Spinner, useToast, hasOpenModal } from "./components/ui";
import { api } from "./lib/api";
import { useAuth } from "./hooks/useAuth";
import { useRequirements, readLastRequirementId, clearLastRequirementId } from "./hooks/useRequirements";
import { useProviders } from "./hooks/useProviders";
import { useCodebases, useAllCodebaseNames } from "./hooks/useCodebases";
import { useLedger } from "./hooks/useLedger";
import { useStageRun } from "./hooks/useStageRun";
import { useStageActions } from "./hooks/useStageActions";
import { useRequirementActions } from "./hooks/useRequirementActions";
import { useStages } from "./hooks/useStages";
import { connectStageRun } from "./lib/sse";
import { deriveStageState, deriveRequirementExec } from "./lib/stageState";
import {
  pickCurrentStage, pickActiveStage, stageNeighbors, buildSystemStatuses, isScopeMismatch, stageLabel,
} from "./lib/stageView";

/** 专注模式偏好（localStorage）：用户主动开启后记住，避免每次进来都是"信息荒漠" */
const FOCUS_MODE_KEY = "forge:focus-mode:v1";

export default function App() {
  const { push, node: toast } = useToast();
  const {
    requirements, setRequirements,
    selectedId, setSelectedId,
    selectedRequirement, refreshRequirements,
    reqLoaded,
  } = useRequirements();
  // ---- 供应商 / 模型 / 需求摘要（抽入 useProviders hook）----
  const {
    providers, setProviders,
    executors, selfLabel,
    defaultProvider, setDefaultProvider,
    provider, setProvider,
    model,
    modelsByProvider, setModelsByProvider,
    summaries, setSummaries,
    refreshMeta,
  } = useProviders({ push });
  // ---- 关联代码库 / 当前系统作用域（抽入 useCodebases hook）----
  const {
    codebases, setCodebases,
    currentCodebaseId, setCurrentCodebaseId,
    refreshCodebases,
  } = useCodebases();

  // 侧栏卡片徽标数据（纯前端派生，无后端改动）：
  // - aiReadyIds：已关联需求文档 / 引用，或已有 AI 产出的需求 → 显示「✨ AI」小标。
  //   需求正文引用只随 getRequirement 回填，列表不含，故以 doc_name/doc_path + 阶段产出为准。
  // - codebaseNamesById：卡片只显示「📦 N」，Hover 出名称列表；绑定变更后 bump cbBadgeKey 重取。
  const aiReadyIds = useMemo(() => {
    const ids = new Set<string>();
    for (const r of requirements) {
      if (r.doc_name || r.doc_path || (r.references?.length ?? 0) > 0) ids.add(r.id);
    }
    for (const m of summaries) {
      if (m.confirmed > 0 || m.in_progress || (m.pending_count ?? 0) > 0 || (m.stale_count ?? 0) > 0) ids.add(m.id);
    }
    return ids;
  }, [requirements, summaries]);
  const [cbBadgeKey, setCbBadgeKey] = useState(0);
  const summaryIds = useMemo(() => summaries.map((s) => s.id), [summaries]);
  const codebaseNamesById = useAllCodebaseNames(summaryIds, cbBadgeKey);

  // ---- 供应商（LLM）配置维护入口 + 管理员阶段模板管理 ----
  const [providerOpen, setProviderOpen] = useState(false);
  const [templateAdminOpen, setTemplateAdminOpen] = useState(false);
  const openTemplateAdmin = useCallback(() => setTemplateAdminOpen(true), []);
  const [dark, setDark] = useState(false);
  // 需求级流程编排（顺序 / 启停 / 自定义阶段）面板：入口在左侧需求卡片上，
  // 目标需求独立于当前选中需求（与「重置需求」的 resetTargetId 同范式）
  const [pipelineCustomizeOpen, setPipelineCustomizeOpen] = useState(false);
  const [pipelineTargetId, setPipelineTargetId] = useState<string | null>(null);
  const pipelineReqId = pipelineTargetId ?? selectedId;
  const openPipelineCustomize = useCallback((id: string) => {
    setPipelineTargetId(id);
    setPipelineCustomizeOpen(true);
  }, []);
  const closePipelineCustomize = () => {
    setPipelineCustomizeOpen(false);
    // 不清 targetId：下次从任意卡片打开都会覆盖；避免关闭瞬间 requirementId 变化触发重载
  };

  // 关联代码库入口（openCodebaseEdit / openCodebases）定义在 useRequirementActions 之后：
  // 它依赖该 hook 的 setEditDialogId，必须先完成解构才能声明，避免 TDZ。

  // ---- 阶段总览（stages / content / 评审范围 / 编辑态 / 加载态 / 刷新）抽入 useStages hook ----
  const {
    stages, content, codebaseStatuses, reviewScope, viewingStage, editingStage, editingDirty, loading,
    editingStateRef, setStages, setContent, setCodebaseStatuses, setReviewScope,
    setViewingStage, setEditingStage, setEditingDirty, setLoading,
    loadRequirement, refreshStages, gateGuide, handleSwitch,
  } = useStages({
    currentCodebaseId,
    setSelectedId,
    setCurrentCodebaseId,
    setCodebases,
    push,
  });

  // 启动恢复：刷新后自动回到「上次选中的需求」，避免每次打开都落回空态重新查找。
  // 用 useLayoutEffect：需求列表一就绪就在首次绘制前切走，不闪一帧空态。
  // 仅在「列表已就绪 + 当前没有选中」时判定，避免把加载中的列表误判成空。
  const [restoringLast, setRestoringLast] = useState(false);
  const restoreTriedRef = useRef(false);
  // 空态兜底入口用的「上次需求 id」：启动读一次即可（后续选中会由 setSelectedId 落盘）
  const [lastStoredId] = useState<string | null>(() => readLastRequirementId());
  useLayoutEffect(() => {
    if (restoreTriedRef.current || !reqLoaded || requirements.length === 0) return;
    restoreTriedRef.current = true;
    if (selectedId) return;
    const last = readLastRequirementId();
    if (!last) return;
    // 记录的需求已被删除 / 不在当前数据源：清掉记录，正常落到空态
    if (!requirements.some((r) => r.id === last)) { clearLastRequirementId(); return; }
    setRestoringLast(true);
    // loadRequirement 会一并恢复代码库、阶段总览与评审范围（与点击侧栏卡片同一条链路）
    loadRequirement(last).finally(() => setRestoringLast(false));
  }, [reqLoaded, requirements, selectedId, loadRequirement]);


  // 专注模式（默认关）：主区只保留「当前阶段产出」，需求原文 / 代码库 / 提示词收为一行入口；
  // 左侧需求列表收成细轨，右侧流程进度直接隐藏（不占版面）。
  // 默认关的理由：首次进入时右侧流程进度与需求列表是理解产品的主要线索，直接隐藏会让首屏
  // 变成"信息荒漠"。用户主动开启后记住选择（localStorage），老手不用每次重开。
  const [focusMode, setFocusMode] = useState(() => {
    try { return localStorage.getItem(FOCUS_MODE_KEY) === "1"; } catch { return false; }
  });
  // 左侧需求列表收起态：初始跟随专注模式（专注 = 收起为细轨），也可手动展开 / 收起
  const [sidebarCollapsed, setSidebarCollapsed] = useState(focusMode);
  // 专注模式切换：进入时收起左侧需求列表（右侧流程进度直接隐藏），退出时恢复
  // 用 useCallback（依赖 focusMode）而非内联函数：命令面板把它放进 useMemo 的依赖里，
  // 内联函数每次渲染都是新引用，会让命令集合无谓重建。
  const toggleFocusMode = useCallback(() => {
    const next = !focusMode;
    setFocusMode(next);
    setSidebarCollapsed(next);
    try { localStorage.setItem(FOCUS_MODE_KEY, next ? "1" : "0"); } catch { /* 隐私模式忽略 */ }
  }, [focusMode]);

  // 命令面板（Cmd/Ctrl+K）：把「找需求」和「点按钮」收敛成一条入口。
  // 快捷键挂在 window 上（而非某个容器），任何焦点位置都能唤起；输入框里也允许触发，
  // 因为 forge 没有需要 Cmd+K 的原生编辑语义（不是「插入链接」那种场景）。
  const [paletteOpen, setPaletteOpen] = useState(false);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        // 已有弹窗打开时让位，避免命令面板叠在任意 Modal 之上
        if (hasOpenModal()) return;
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  const [fullscreen, setFullscreen] = useState<{ content: string; title: string; docLabel?: string; reqName?: string; version?: string; codebaseName?: string } | null>(null);
  // 首页工作台的「默认阶段管道」预览：只在没有选中需求时需要，懒加载一次（不阻塞主流程）
  const [defaultPipeline, setDefaultPipeline] = useState<{ id: string; order: number; name: string }[]>([]);

  // ---- 认证态（抽入 useAuth hook，见 ./hooks/useAuth）----
  const { authUser, authChecked, users, refreshUsers, logout, setAuthUser } = useAuth();
  const [userMgmtOpen, setUserMgmtOpen] = useState(false);


  // 主题
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
  }, [dark]);


  useEffect(() => { refreshMeta(); refreshRequirements(); }, [refreshMeta, refreshRequirements]);

  // 首页工作台的默认阶段管道预览：仅在空态可见时拉一次（选中需求后由阶段总览接管）
  useEffect(() => {
    if (selectedId || defaultPipeline.length > 0) return;
    let cancelled = false;
    api.getPipeline()
      .then((sts) => { if (!cancelled) setDefaultPipeline(sts); })
      .catch(() => { /* 预览失败不影响首页其它内容 */ });
    return () => { cancelled = true; };
  }, [selectedId, defaultPipeline.length]);

  // 单一数据加载链路：切需求 / 切系统作用域都走这里，统一拉取阶段总览、产出、评审范围
  // 与台账。loadRequirement 只做事务性的上下文切换，不再重复发同一批请求——旧实现
  // 两个写者同时 setStages/setContent，最后完成的赢，快速切需求会把 A 的产出配给 B。
  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
    setLoading(true);
    (async () => {
      try {
        const { stages: sts, codebaseStatuses: cbs } = await api.listStages(
          selectedId, currentCodebaseId);
        if (cancelled) return;
        setStages(sts);
        setCodebaseStatuses(cbs);
        // 关键修复：切换系统作用域时必须同步重刷各阶段文档正文，否则看板主区仍显示
        // 上一个代码库的产出（阶段状态 / 胶囊进度会刷新，但 content 不刷新 → 表现为切不过去）。
        const outs = await Promise.all(
          sts.map((s) => api.getOutput(selectedId, s.id, "draft", currentCodebaseId)
            .then((o) => [s.id, o.content] as const)));
        if (cancelled) return;
        const map: Record<string, string | null> = {};
        outs.forEach(([sid, c]) => { map[sid] = c; });
        setContent(map);
        const scope = await api.getReviewScope(selectedId, currentCodebaseId).catch(() => null);
        if (cancelled) return;
        setReviewScope(scope);
        // 跨系统交互契约台账：随「当前系统」切换刷新（投影按系统过滤，台账本体是共享的）
        const lg = await api.getInteractionLedger(selectedId, currentCodebaseId).catch(() => null);
        if (cancelled) return;
        setLedger(lg);
      } catch (e) {
        if (cancelled) return;
        // 不再静默吞错：清空陈旧产出，避免「旧需求文档 + 新需求 id」被误确认。
        // 需求本身有效，不回滚选中态，用户可刷新重试。
        setStages([]);
        setContent({});
        setCodebaseStatuses({});
        setReviewScope(null);
        push("加载阶段失败：" + (e as Error).message, "err");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [selectedId, currentCodebaseId]);


  // 跨系统交互契约台账（handle*Ledger* 及数据 / 弹窗态 / 刷新）
  // 已抽入 useLedger hook，按原名对外暴露，调用点零改动。
  const {
    ledger, setLedger,
    ledgerOpen, setLedgerOpen,
    ledgerBusy, setLedgerBusy,
    refreshLedger,
    handleConfirmLedgerItem,
    handleReingestLedger,
    handleRebuildLedger,
    handleClearLedger,
    handleDeleteLedgerEntry,
    handleConfirmLedgerEntry,
    handleResolveLedgerEntry,
    handleMergeLedgerEntry,
    handleEditLedgerEntry,
  } = useLedger({ selectedId, currentCodebaseId, push, refreshStages });

  // 需求域（新建 / 编辑正文 / 上传文档 / 重置产出）及其弹窗开关、目标 id
  // 已抽入 useRequirementActions hook，按原名对外暴露，调用点零改动。
  const {
    createOpen, setCreateOpen,
    editDialogId, setEditDialogId, editDialogReq,
    reqMgmtOpen, reqMgmtBusy, resetTargetId,
    handleEditRequirement,
    saveRequirementById,
    applyDocUpload,
    handleCreated,
    handleResetClick,
    closeResetDialog,
    handleResetOutputs,
  } = useRequirementActions({
    selectedId,
    currentCodebaseId,
    requirements,
    setRequirements,
    setSummaries,
    loadRequirement,
    refreshRequirements,
    refreshMeta,
    refreshStages,
    refreshLedger,
    refreshCodebases,
    push,
  });

  // 关联代码库统一收敛到「编辑需求」弹窗：独立 CodebaseDialog 已移除。
  // 导航条「管理」/ ⌘K 命令 / 评审卡「绑定代码库」/ 侧栏放大预览 / 运行门禁引导，
  // 五个入口都只做一件事——打开目标需求的编辑弹窗，展开并滚到「关联代码库」区块。
  // 目标可来自侧栏卡片（与当前选中需求不同）；此时同步载入看板，避免编辑 A 却是 B 的上下文。
  const [editCodebasesExpanded, setEditCodebasesExpanded] = useState(false);
  const openCodebaseEdit = useCallback((id?: string) => {
    const target = id ?? selectedId;
    if (!target) return;
    setEditCodebasesExpanded(true);
    setEditDialogId(target);
    if (target !== selectedId) loadRequirement(target);
  }, [selectedId, setEditDialogId, loadRequirement]);
  // 侧栏「放大预览」入口：作用于该卡片对应的需求（保留 id 透传）
  const openCodebases = useCallback((id: string) => openCodebaseEdit(id), [openCodebaseEdit]);
  // 运行门禁引导（useStageRun）：无参即作用于当前选中需求
  const openCodebaseSettings = useCallback(() => openCodebaseEdit(), [openCodebaseEdit]);

  const closeEditDialog = () => {
    setEditDialogId(null);
    setEditCodebasesExpanded(false);
    // 关闭时重算评审范围：绑定增删改后签名变化 → 已过期确认由后端自动失效并回退为未确认。
    // 仅当编辑目标就是当前看板需求时回写，避免把别的需求的评审范围灌进当前看板。
    setCbBadgeKey((k) => k + 1);
    if (editDialogId && editDialogId === selectedId) {
      api.getReviewScope(editDialogId, currentCodebaseId).then(setReviewScope).catch(() => setReviewScope(null));
    }
  };

  // 阶段运行 + SSE 编排（handleRun / followStage 及其运行态、门禁对话框）
  // 已抽入 useStageRun hook，按原名对外暴露，调用点零改动。
  const {
    runningStage, setRunningStage,
    streamText, setStreamText,
    streamBanners,
    streamThought, setStreamThought,
    thoughtStage, setThoughtStage,
    exemption, setExemption,
    sectionFill, setSectionFill,
    // 并行运行（跨系统扇出）：逐系统状态 + 一次启动全部系统 + 一次停止全部
    systemRuns,
    handleRun, handleRunAll, cancelRunAll, followStage,
  } = useStageRun({
    selectedId,
    currentCodebaseId,
    stages,
    provider,
    model,
    reviewScope,
    setReviewScope,
    openCodebaseSettings,
    setLedgerOpen,
    push,
    connectStageRun,
    refreshStages,
    refreshMeta,
    refreshLedger,
    gateGuide,
  });

  // 阶段动作域（确认 / 带责豁免 / 驳回 / 保存 / 逐项确认 / 重新反思 / 需求级覆盖）
  // 已抽入 useStageActions hook，按原名对外暴露，调用点零改动。
  const {
    handleConfirm,
    confirmWithExemption,
    handleReject,
    handleSave,
    handleConfirmPending,
    handleReReflect,
    handleLLMChange,
    handleExecutionModeChange,
    handleReviewerChange,
    handleReviewerReset,
  } = useStageActions({
    selectedId,
    currentCodebaseId,
    stages,
    setStages,
    setCodebaseStatuses,
    content,
    setContent,
    editingStateRef,
    setEditingStage,
    setEditingDirty,
    setViewingStage,
    setSectionFill,
    exemption,
    setExemption,
    push,
    refreshStages,
    refreshMeta,
    refreshLedger,
    gateGuide,
  });

  // 阶段定制弹窗（提示词 / 模型 / 验收标准）
  const [overrideStage, setOverrideStage] = useState<string | null>(null);

  // 阶段看板的派生视图（当前环节 / 看板展示环节 / 相邻环节 / 各系统进度 / 作用域错位）
  // 计算已抽到 lib/stageView.ts 的纯函数，组件体只做组合。
  const currentStage = pickCurrentStage(stages);
  const currentStageId = currentStage?.id ?? null;
  const activeStage = pickActiveStage(stages, viewingStage, currentStageId);
  // 顶栏 / 中间看板的状态徽标与右侧步骤条共用 8 态派生（含 SSE 运行态）
  const activeStageState = activeStage
    ? deriveStageState(activeStage, { runningStageId: runningStage })
    : null;
  const { activeIdx, prevStage, nextStage } = stageNeighbors(stages, activeStage);

  // 顶栏副标题：展示「选中需求」的有效管道链（已含自定义 / 停用 / 改序结果），
  // 让全局固定阶段的旧表述跟随需求级定制动态变化；无选中需求时回落「可定制」提示。
  const selectedSummary = summaries.find((s) => s.id === selectedId);
  const pipelineLabel = selectedSummary?.pipeline?.labels?.length
    ? selectedSummary.pipeline.labels.join(" → ")
    : null;
  const pipelineCustomized = !!selectedSummary?.pipeline
    && (selectedSummary.pipeline.custom_count > 0 || selectedSummary.pipeline.disabled_count > 0);
  const systemStatuses: Record<string, SystemStatus> = buildSystemStatuses({
    codebases, codebaseStatuses, stages, runningStage, currentCodebaseId,
  });
  // 切换系统作用域后看板主体现状：当前展示阶段的产出明确归属另一个系统时，看板应清空
  // （显示空态 + 提示基于本系统运行），而非残留上一个系统的产出。
  const scopeMismatch = isScopeMismatch(currentCodebaseId, activeStage);
  // 空态兜底：上次记录的需求仍在列表里时，给一个「继续上次」入口
  // （自动恢复成功时该分支不可见；恢复失败 / 被跳过时才作为手动入口出现）
  // 用 summaries 而非 requirements：首页卡片 / 顶栏统计都以 summary 为准，避免两套口径混用
  const lastReq = !selectedId && lastStoredId
    ? summaries.find((r) => r.id === lastStoredId) ?? null
    : null;
  // 顶栏摘要（未选中需求时用）：进行中需求数 / 全站待确认事项数
  // 需求级执行态与侧栏卡片共用同一个函数：进行中 + 异常（需重跑 / 已驳回）都算未收口。
  // 后端 summary 目前按「任一系统确认即确认」聚合，改为「最慢系统」属 P1，此处不动。
  const inProgressCount = summaries.filter((s) => {
    const exec = deriveRequirementExec(s);
    return exec.key === "doing" || exec.key === "error";
  }).length;
  const pendingTotal = summaries.reduce((n, s) => n + (s.pending_count ?? 0), 0);

  // LLM 配置的统一打开动作：顶栏与 ⌘K 共用。打开时重拉一次供应商清单——
  // 初始化若因后端/代理异常失败，providers 会是空的，此时恰恰需要进配置页修地址与密钥，
  // 不能让弹窗一直沿用那份空列表。
  const openLlmConfig = useCallback(() => {
    setProviderOpen(true);
    void refreshMeta();
  }, [refreshMeta]);

  // 命令面板的命令集合：操作类在前、需求在后。
  // 只列出「当前上下文点了有反应」的命令（未选中需求时不放流程编排 / 代码库），
  // 避免面板里出现一堆禁用项——命令面板的价值就在于盲选也对。
  const paletteCommands = useMemo<PaletteCommand[]>(() => {
    const ops: PaletteCommand[] = [
      {
        id: "new-requirement",
        title: "新建需求",
        group: "操作",
        keywords: "create new 新建 创建 需求 requirement",
        icon: <Plus className="h-3.5 w-3.5" />,
        run: () => setCreateOpen(true),
      },
      {
        id: "focus-mode",
        title: focusMode ? "退出专注模式" : "进入专注模式",
        group: "操作",
        keywords: "focus 专注 沉浸 zen",
        icon: <Focus className="h-3.5 w-3.5" />,
        run: toggleFocusMode,
      },
      {
        id: "toggle-sidebar",
        title: sidebarCollapsed ? "展开需求列表" : "收起需求列表",
        group: "操作",
        keywords: "sidebar 侧栏 侧边栏 列表 收起 展开",
        icon: <PanelLeft className="h-3.5 w-3.5" />,
        run: () => setSidebarCollapsed((c) => !c),
      },
    ];
    if (selectedId) {
      ops.push(
        {
          id: "pipeline",
          title: "流程编排（当前需求）",
          group: "操作",
          keywords: "pipeline 流程 编排 阶段 顺序 启停 定制",
          icon: <GitBranch className="h-3.5 w-3.5" />,
          run: () => openPipelineCustomize(selectedId),
        },
        {
          id: "codebases",
          title: "编辑需求 · 关联代码库",
          group: "操作",
          keywords: "codebase 代码库 仓库 系统 分支 绑定 编辑需求",
          icon: <Code2 className="h-3.5 w-3.5" />,
          run: () => openCodebaseEdit(),
        },
      );
    }
    ops.push(
      {
        // LLM 配置的键盘路径：顶栏齿轮是同名的常驻直达入口，两处都走 openLlmConfig。
        id: "llm-config",
        title: "LLM 配置",
        group: "操作",
        keywords: "llm 大模型 模型 供应商 provider 密钥 api_key 服务地址 网关 配置 litellm providers.yaml",
        hint: "服务地址与密钥",
        icon: <Cpu className="h-3.5 w-3.5" />,
        run: () => openLlmConfig(),
      },
      // 管理员专属：维护系统内置阶段的「内容模板」（仅新需求模板），见 StageTemplateAdminDialog。
      // 与本需求 × 本阶段的「阶段定制」是不同作用域，标题 / hint 直接写清，避免混淆。
      // 仅管理员可见：非管理员打开会因权限不足被后端拦截，没必要暴露入口。
      ...(authUser?.role === "admin"
        ? [{
            id: "stage-templates",
            title: "阶段模板管理",
            group: "操作",
            keywords: "prompt 提示词 模板 全局 默认 阶段 内置 验收 技能",
            hint: "仅管理员 · 定义新需求默认模板",
            icon: <MessageSquareCode className="h-3.5 w-3.5" />,
            run: () => openTemplateAdmin(),
          }]
        : []),
      {
        id: "theme",
        title: dark ? "切换到浅色主题" : "切换到深色主题",
        group: "操作",
        keywords: "theme dark light 主题 深色 浅色 暗黑 亮色",
        icon: dark ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />,
        run: () => setDark((d) => !d),
      },
      {
        id: "logout",
        title: "退出登录",
        group: "操作",
        keywords: "logout 退出 登出 账号 切换用户",
        icon: <LogOut className="h-3.5 w-3.5" />,
        run: () => { void logout(); },
      },
    );
    // 需求项：按创建时间倒序（与后端默认序一致，不读拖拽排序——命令面板里"最近建的"更好找）
    const reqs: PaletteCommand[] = [...summaries]
      .sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""))
      .map((s) => ({
        id: `req:${s.id}`,
        title: s.name,
        group: "需求",
        keywords: (s.collaborators ?? []).join(" "),
        icon: <FileText className="h-3.5 w-3.5" />,
        // 右侧补充信息：有卡点先报卡点，否则给进度分数
        hint: (s.pending_count ?? 0) > 0
          ? `待确认 ${s.pending_count}`
          : s.total > 0 ? `${s.confirmed}/${s.total}` : "未开始",
        run: () => { void loadRequirement(s.id); },
      }));
    return [...ops, ...reqs];
  }, [
    focusMode, sidebarCollapsed, selectedId, dark, summaries, authUser,
    toggleFocusMode, openPipelineCustomize, openCodebaseEdit, loadRequirement, logout, openTemplateAdmin,
    openLlmConfig,
  ]);

  // 后端运行态感知：打开某阶段时，若后端该阶段正在后台运行，自动订阅其事件流
  // （断线 / 刷新 / 关闭页面后重新打开均可续看；运行本身不依赖本连接，落库照常）。
  // 放在 activeStage 声明之后，避免反向引用导致的 TDZ。
  useEffect(() => {
    const sid = activeStage?.id;
    if (!sid || !selectedId) return;
    let cancelled = false;
    (async () => {
      try {
        const st = await api.getStageRunStatus(sid, selectedId, currentCodebaseId);
        if (cancelled) return;
        if (st.running) {
          await followStage(sid, true);
        } else {
          // 后端已无该阶段在跑任务：兜底清掉本地运行态，确保「实时产出」面板在阶段执行 /
          // 重新执行结束（或中断）后一定隐藏。否则若本次 SSE 流未正常收尾（如执行器进程
          // 已结束但前端 reader 仍挂着），runningStage 不会被 followStage.finally 清掉，
          // 实时输出区会残留显示，与「执行后应隐藏实时输出」的预期相悖。
          setRunningStage((cur) => (cur === sid ? null : cur));
        }
      } catch {
        /* 探测失败忽略 */
      }
    })();
    return () => { cancelled = true; };
  }, [activeStage?.id, selectedId, followStage]);

  // 右侧「阶段文档」点击 → 全屏查看该阶段产出（只读）
  const handleViewDoc = (id: string) => {
    const c = content[id];
    if (!c) return;
    const st = stages.find((s) => s.id === id);
    // 文档名与下载文件名保持一致：<阶段中文名> V<minor>（如「需求调研 V1.0」）
    const docLabel = stageLabel(st) || id;
    const ver = `V1.${st?.minor_version ?? 0}`;
    setFullscreen({ content: c, title: `${docLabel} ${ver}`, docLabel, reqName: selectedRequirement?.name, version: ver, codebaseName: codebases.find((c) => c.id === currentCodebaseId)?.name ?? undefined });
  };

  // 会话未校验完成 → 用真实布局的骨架屏占位（比居中转圈更像"页面正在成形"，也避免白屏闪烁）
  if (!authChecked) {
    return <AppSkeleton />;
  }
  // 未登录 → 全屏登录页
  if (!authUser) {
    return (
      <Login
        onLogin={async (u) => {
          setAuthUser(u);
          await refreshUsers();
          refreshMeta();
          refreshRequirements();
        }}
      />
    );
  }

  return (
    <div className="h-screen flex flex-col bg-background text-foreground">
      <AppHeader
        onOpenProviderConfig={openLlmConfig}
        dark={dark}
        onToggleDark={() => setDark((d) => !d)}
        authUser={authUser}
        onOpenUserManagement={() => setUserMgmtOpen(true)}
        onOpenStageTemplates={openTemplateAdmin}
        onLogout={logout}
        pipelineLabel={pipelineLabel}
        pipelineCustomized={pipelineCustomized}
        onOpenPalette={() => setPaletteOpen(true)}
        reqCount={summaries.length}
        inProgressCount={inProgressCount}
        pendingCount={pendingTotal}
      />

      {/* 主体：三栏（侧栏 | 主区：需求+单个环节 | 右侧 step 节点）
          专注模式下左侧收成细轨、右侧直接隐藏，主区让位给当前阶段产出 */}
      <div className="flex flex-1 min-h-0">
        <Sidebar
          summaries={summaries}
          users={users}
          selectedId={selectedId}
          onSelect={loadRequirement}
          onNew={() => setCreateOpen(true)}
          onEdit={(id) => {
            // 普通「编辑」入口保持代码库区块收起，避免上一次从「关联代码库」入口打开的状态残留
            setEditCodebasesExpanded(false);
            handleEditRequirement(id);
          }}
          onReset={handleResetClick}
          onCustomizePipeline={openPipelineCustomize}
          onOpenCodebases={openCodebases}
          aiReadyIds={aiReadyIds}
          codebaseNamesById={codebaseNamesById}
          collapsed={sidebarCollapsed}
          onToggle={() => setSidebarCollapsed((c) => !c)}
        />

        <main className="flex-1 min-w-0 overflow-y-auto thin-scroll p-4 space-y-4">
          {/* 空态：直接给出「新建 / 浏览已有 / 继续上次」三个出口，而不是一句「请从左侧选择」——
              侧栏默认收成细轨，首屏必须自己给得出入口 */}
          {/* 需求列表首拉完成前不渲染空态：否则会先闪一帧「从一个需求开始」再跳到上次的需求 */}
          {!selectedId && (!reqLoaded || loading || restoringLast) && (
            <div className="h-full flex items-center justify-center gap-2 text-muted-foreground">
              <Spinner /> {restoringLast ? "正在恢复上次需求…" : "加载中…"}
            </div>
          )}
          {!selectedId && reqLoaded && !loading && !restoringLast && (
            <HomeWorkbench
              summaries={summaries}
              pipeline={defaultPipeline}
              lastReq={lastReq}
              onSelect={loadRequirement}
              onNew={() => setCreateOpen(true)}
              onBrowse={() => setSidebarCollapsed(false)}
              onContinue={loadRequirement}
              // 默认管道区块的一级入口：只有管理员能维护系统内置阶段的内容模板
              onOpenStageTemplates={authUser?.role === "admin" ? openTemplateAdmin : undefined}
            />
          )}

          {selectedId && selectedRequirement && (
            <>
              {/* 环节/系统工具条：压成**单行**，按语义分三段（环节 | 系统 | 视图）。
                  此前是 flex-wrap 单行塞不下就折成两行：上一环节在最左、下一环节在最右，
                  中间夹着一排彩色系统胶囊，主区开头先吃掉两行高度且视觉割裂。
                  现在上下环节合为一组图标按钮放在左侧（右侧步骤条已给出完整流程），
                  系统胶囊常驻但只占中间弹性区（可横向滚动，不再把整条撑折行）。
                  所有图标按钮都带 title，键盘与读屏仍能拿到被压缩掉的文字信息。 */}
              {stages.length > 0 && (
                <div className="flex items-center gap-2 rounded-xl border border-border bg-card shadow-sm px-2.5 py-1.5 min-w-0">
                  {/* 段 1：环节上下文（上一 / 当前 / 下一 + 状态 + 序号），整体不收缩 */}
                  <div className="flex items-center gap-1 shrink-0">
                    {prevStage ? (
                      <Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => handleSwitch(prevStage.id)}
                        title={`上一环节：${stageLabel(prevStage)}`} aria-label={`上一环节：${stageLabel(prevStage)}`}>
                        <ChevronLeft className="h-4 w-4" />
                      </Button>
                    ) : (
                      <span className="h-7 w-7 flex items-center justify-center text-muted-foreground/35 select-none" title="已是首个环节">
                        <ChevronLeft className="h-4 w-4" />
                      </span>
                    )}
                    {activeStage && (
                      <>
                        <span className="text-[13px] font-bold text-foreground whitespace-nowrap">{stageLabel(activeStage)}</span>
                        <Badge className={activeStageState?.badgeCls}>
                          {activeStageState?.label}
                        </Badge>
                        <span
                          className="text-[10.5px] tabular-nums text-muted-foreground whitespace-nowrap"
                          title={`第 ${activeIdx + 1} 个环节 / 共 ${stages.length} 个`}
                        >
                          {activeIdx + 1}/{stages.length}
                        </span>
                      </>
                    )}
                    {nextStage ? (
                      <Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => handleSwitch(nextStage.id)}
                        title={`下一环节：${stageLabel(nextStage)}`} aria-label={`下一环节：${stageLabel(nextStage)}`}>
                        <ChevronRight className="h-4 w-4" />
                      </Button>
                    ) : (
                      <span className="h-7 w-7 flex items-center justify-center text-muted-foreground/35 select-none" title="已是最后一个环节">
                        <ChevronRight className="h-4 w-4" />
                      </span>
                    )}
                    {currentStageId && activeStage && activeStage.id !== currentStageId && (
                      <Button size="icon" variant="ghost" className="h-7 w-7 text-brand" onClick={() => handleSwitch(currentStageId)}
                        title="回到流程当前所处环节" aria-label="回到流程当前所处环节">
                        <Flag className="h-3.5 w-3.5" />
                      </Button>
                    )}
                  </div>

                  <span className="h-4 w-px bg-border shrink-0" aria-hidden="true" />

                  {/* 段 2：系统上下文（常驻可见、宽度弹性、内部横向滚动） */}
                  <div className="flex-1 min-w-0">
                    <SystemCapsuleBar
                      codebases={codebases}
                      currentCodebaseId={currentCodebaseId}
                      onSelect={(id) => {
                        setCurrentCodebaseId(id);
                        // 切换系统作用域时退出编辑态，避免残留其它系统的草稿编辑态
                        setEditingStage(false);
                        setEditingDirty(false);
                      }}
                      statuses={systemStatuses}
                      users={users}
                      // 跨系统契约入口胶囊：多代码库需求（≥2 个绑定代码库）常驻显示，
                      // 空台账也给出中性入口（可点开面板 / 触发懒入账），不再因 total=0 整颗消失；
                      // 单代码库 / 未绑定代码库的需求不显示（规格：单库零感知）。
                      ledger={ledger?.enabled && (codebases?.length ?? 0) >= 2
                        ? { total: ledger.total, unclosed: ledger.unclosed }
                        : null}
                      onLedger={() => {
                        setLedgerOpen(true);
                        if (selectedId) refreshLedger(selectedId, currentCodebaseId);
                      }}
                    />
                  </div>

                  {/* 段 3：视图开关（专注模式），与系统操作区分开 */}
                  <Button
                    size="icon"
                    variant={focusMode ? "primary" : "ghost"}
                    className="h-7 w-7 shrink-0"
                    onClick={toggleFocusMode}
                    title={`专注模式（当前${focusMode ? "已开启，点击退出" : "关闭，点击开启"}）：主区只显示当前阶段产出，自动收起需求列表、隐藏流程进度`}
                    aria-label="切换专注模式"
                  >
                    <Focus className="h-3.5 w-3.5" />
                  </Button>
                </div>
              )}

              {loading ? (
                // 切需求 / 切系统时保持主区结构（导航条 + 产出卡），只把内容换成骨架，
                // 避免每次都"整块塌成一行加载文字"再重新长出来
                <StageSkeleton />
              ) : activeStage ? (
                <>
                  {/* 当前阶段产出 —— 看板主体，置顶优先占据视口 */}
                  <StageCard
                    key={activeStage.id}
                    stage={activeStage}
                    content={content[activeStage.id] ?? null}
                    scopeMismatch={scopeMismatch}
                    running={runningStage === activeStage.id}
                    streamText={streamText}
                    streamBanners={thoughtStage === activeStage.id ? streamBanners : []}
                    streamThought={thoughtStage === activeStage.id ? streamThought : ""}
                    editing={editingStage}
                    onEditingChange={setEditingStage}
                    onDirtyChange={setEditingDirty}
                    onRun={() => handleRun(activeStage.id)}
                    onConfirm={() => handleConfirm(activeStage.id)}
                    onReject={() => handleReject(activeStage.id)}
                    // 反思闭环：改进重跑（F2/F7，依据上一轮反思差分反馈重跑）+ 重新反思（F5，仅重跑反思不清迭代）
                    onReRunFix={() => handleRun(activeStage.id, "reflection_fix")}
                    onReReflect={() => handleReReflect(activeStage.id)}
                    onSave={(c) => handleSave(activeStage.id, c)}
                    onFullscreen={handleViewDoc}
                    onConfirmPending={(t, inp) => handleConfirmPending(activeStage.id, t, inp)}
                    // 每阶段独立 LLM：生效值（需求覆盖 > 阶段静态默认 > 全局默认）
                    llm={{
                      provider: activeStage.provider ?? provider,
                      model: activeStage.model ?? model,
                    }}
                    providers={providers}
                    // 执行器清单（claude / workbuddy / qoder / trae / dsh，含本机安装探测）
                    executors={executors}
                    selfLabel={selfLabel}
                    modelsByProvider={modelsByProvider}
                    onLLMChange={(p, m) => handleLLMChange(activeStage.id, p, m)}
                    // 生效执行模式（自研 self / 执行器 shell）与执行器 CLI：决定卡片徽章与下拉形态
                    executionMode={activeStage.execution_mode}
                    shellCli={activeStage.shell_cli}
                    onExecutionModeChange={(mode, cli, clear) => handleExecutionModeChange(activeStage.id, mode, cli, clear)}
                    // 验收方案（谁判产出是否达标）：与执行方案独立，可各自选执行器 / 供应商 / 模型
                    // 生效值直接读 activeStage.reviewer（后端已按四层优先级解析）
                    onReviewerChange={(patch) => handleReviewerChange(activeStage.id, patch)}
                    onReviewerReset={() => handleReviewerReset(activeStage.id)}
                    onCustomize={() => setOverrideStage(activeStage.id)}
                    reviewScope={reviewScope}
                    onBindCodebase={() => openCodebaseEdit()}
                    requirementId={selectedId}
                    requirementName={selectedRequirement?.name}
                    currentSystemName={codebases.find((c) => c.id === currentCodebaseId)?.name ?? null}
                    references={selectedRequirement?.references}
                    stages={stages}
                    // 并行运行：>=2 个已绑定系统时卡片底部出现「并行运行全部系统」
                    codebases={codebases}
                    systemRuns={systemRuns}
                    onRunAll={() => handleRunAll(activeStage.id)}
                    onCancelAll={() => cancelRunAll(activeStage.id)}
                  />

                  {/* 需求原文不再在主区常驻显示（去重：查看 / 编辑走侧栏卡片「编辑」弹窗，
                      阶段产出全屏走卡片「全屏」）。仅保留专注模式退出提示。 */}
                  {focusMode && (
                    <button
                      onClick={toggleFocusMode}
                      className="w-full rounded-xl border border-dashed border-border px-4 py-2.5 text-[12px] text-muted-foreground hover:border-brand hover:text-brand transition"
                    >
                      专注模式：主区仅显示当前阶段产出，需求列表已收起、流程进度已隐藏 · 点击退出并恢复
                    </button>
                  )}
                </>
              ) : null}
            </>
          )}
        </main>

        {/* 右侧：流程节点 step 面板（点击节点即联动中间看板；专注模式下直接隐藏，不占版面） */}
        {selectedId && stages.length > 0 && !focusMode && (
          <StageStepper
            stages={stages}
            currentId={currentStageId}
            viewingId={activeStage?.id ?? null}
            activeStage={activeStage}
            outputs={content}
            onSwitch={handleSwitch}
            onViewDoc={handleViewDoc}
            requirementName={selectedRequirement?.name}
            codebaseName={codebases.find((c) => c.id === currentCodebaseId)?.name ?? null}
            runningStageId={runningStage}
          />
        )}
      </div>

      {/* 全屏阅读器（需求原文 / 阶段产出主动放大） */}
      <FullscreenReaderDialog
        doc={fullscreen}
        onClose={() => setFullscreen(null)}
        references={selectedRequirement?.references}
      />

      {/* 关联代码库已并入下方 RequirementEditDialog，不再有独立弹窗 */}

      {/* 跨系统交互契约台账（需求级虚拟阶段）：条目表 + 逐条确认 + 重新归并 */}
      <InteractionLedgerDialog
        open={ledgerOpen}
        onClose={() => setLedgerOpen(false)}
        ledger={ledger}
        busy={ledgerBusy}
        stages={stages}
        actions={{
          onConfirm: handleConfirmLedgerItem,
          onReingest: handleReingestLedger,
          onRebuild: handleRebuildLedger,
          onClear: handleClearLedger,
          onDeleteEntry: handleDeleteLedgerEntry,
          onConfirmEntry: handleConfirmLedgerEntry,
          onResolveEntry: handleResolveLedgerEntry,
          onMergeEntry: handleMergeLedgerEntry,
          onEditEntry: handleEditLedgerEntry,
        }}
      />

      {/* 需求管理：系统打磨阶段入口（一键重置需求），由左侧需求卡片上的重置按钮触发 */}
      <ResetRequirementDialog
        open={reqMgmtOpen}
        name={summaries.find((s) => s.id === resetTargetId)?.name || resetTargetId || ""}
        busy={reqMgmtBusy}
        canReset={!!selectedId}
        onClose={closeResetDialog}
        onReset={handleResetOutputs}
      />

      {/* 阶段定制（提示词 / 模型 / 验收标准）：每需求 × 每阶段覆盖 */}
      {selectedId && overrideStage && (
        <StageOverrideDialog
          requirementId={selectedId}
          stageId={overrideStage}
          stageName={stageLabel(stages.find((s) => s.id === overrideStage)) || overrideStage}
          isAdmin={authUser?.role === "admin"}
          // 作用域互跳：本弹窗只改「本需求 × 本阶段」，默认模板由管理员在「阶段模板管理」维护。
          // 两个 Modal 不叠加，先关当前再开全局。仅管理员可见该跳转。
          onOpenStageTemplates={() => { setOverrideStage(null); openTemplateAdmin(); }}
          onClose={() => setOverrideStage(null)}
          onSaved={async () => {
            await refreshStages(selectedId);
            await refreshMeta();
          }}
        />
      )}

      {/* 反思闭环「带责豁免」对话框（F3）：反思质量门禁（reflection_unmet / reflection_stale）下，
          列出未达标项 + 改进建议，用户须填理由才能带责放行（后端记录 confirm_exemptions）。 */}
      <ReflectionExemptionDialog
        exemption={exemption}
        onClose={() => setExemption(null)}
        onReasonChange={(v) => setExemption((p) => (p ? { ...p, reason: v } : p))}
        onConfirm={confirmWithExemption}
        onReReflect={(sid) => { setExemption(null); handleReReflect(sid); }}
      />

      {/* 缺章自愈环：确认被章节契约拦下、且失败项均为纯缺章时，提供一键自动补章入口 */}
      <SectionFillDialog
        sectionFill={sectionFill}
        onClose={() => setSectionFill(null)}
        onFill={(sid) => { setSectionFill(null); handleRun(sid, "section_fill"); }}
      />

      {/* 管理员阶段模板管理（一级入口：顶栏「阶段模板」/ 首页「管理默认模板」；
          另有 ⌘K 键盘路径与阶段定制弹窗的「改默认模板」上下文跳转）：
          系统内置阶段的内容模板，仅作为新需求模板 */}
      <StageTemplateAdminDialog
        open={templateAdminOpen}
        onClose={() => setTemplateAdminOpen(false)}
        providers={providers}
        currentRequirementId={selectedId || undefined}
        currentRequirementName={selectedRequirement?.name}
      />

      {/* 需求级流程编排（左侧需求卡片入口）：顺序 / 启停 / 自定义阶段 */}
      {pipelineReqId && (
        <PipelineCustomizeDialog
          open={pipelineCustomizeOpen}
          onClose={closePipelineCustomize}
          requirementId={pipelineReqId}
          requirementName={summaries.find((s) => s.id === pipelineReqId)?.name}
          providers={providers}
          push={push}
          // 就地并行运行：定制当前需求时带上聚焦系统；定制别的需求时落到「无系统」上下文
          // （跨需求看不到实时正文，但编排页有逐阶段状态徽标，且运行本就与连接解耦）。
          codebaseId={pipelineReqId === selectedId ? currentCodebaseId : null}
          canRun
          onChanged={async () => {
            // 定制的就是当前看板需求时，阶段总览 / 步骤条需跟着变；
            // 定制其它需求只需刷新需求摘要（进度 Badge 随有效阶段数变化）
            if (selectedId && pipelineReqId === selectedId) {
              await refreshStages(selectedId, currentCodebaseId);
            }
            // 刷新需求摘要：侧栏管道条与顶栏副标题的「有效管道链」都依赖 summaries.pipeline
            await refreshRequirements();
            await refreshMeta();
          }}
        />
      )}

      {/* LLM 配置（所有大模型访问统一经 LiteLLM 代理转发到真实地址；本弹窗维护 providers.yaml） */}
      <ProviderConfigDialog
        open={providerOpen}
        onClose={() => setProviderOpen(false)}
        providers={providers}
        current={provider || defaultProvider}
        onChanged={async () => { await refreshMeta(); }}
        onSaved={async () => {
          setProviderOpen(false);
          push("供应商配置已保存并生效", "ok");
          // 保存后重拉：全局默认模型、各阶段模型下拉的清单都以 providers.yaml 为准。
          // 顶栏已无「全局默认模型」切换入口，无需再单独重建顶栏下拉的模型列表。
          await refreshMeta();
        }}
      />

      <CreateRequirementDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        users={users}
        onCreate={api.createRequirement}
        onCreateFromDoc={async (title, markdown, collaborators, sourceNames) => {
          const res = await api.createRequirementFromDoc(title, markdown, collaborators, sourceNames);
          return res.requirement;
        }}
        onCreated={handleCreated}
      />

      <RequirementEditDialog
        requirement={editDialogReq}
        users={users}
        initialCodebasesExpanded={editCodebasesExpanded}
        onClose={closeEditDialog}
        onSave={saveRequirementById}
        onUploadDoc={async (id, markdown, sourceName) => {
          // 与 CodebasePanel 一致：文档导入即时落盘，不等「保存修改」。
          // FormData 文件名必须是 .md（原始 docx/pdf 早已在浏览器侧转换完毕）。
          const res = await api.uploadRequirementDoc(
            id,
            new Blob([markdown], { type: "text/markdown" }),
            `${editDialogReq?.name || "需求文档"}.md`,
          );
          await applyDocUpload(id, res);
          push(`已从 ${sourceName} 导入需求文档，相关阶段已标记需重新运行`, "ok");
        }}
        onCodebasesChanged={async (id) => {
          setCbBadgeKey((k) => k + 1); // 侧栏「📦 N」徽标即时反映新绑定
          await refreshMeta();
          // 只有编辑目标 = 当前看板需求时才刷看板：否则会把别的需求的阶段 / 代码库列表
          // 灌进当前视图（原独立弹窗在多需求并行时就有这个串数据隐患）。
          if (id === selectedId) {
            await refreshStages(id);
            await refreshCodebases(id);
          }
        }}
        onCodebasesChange={(id, items) => {
          if (id === selectedId) setCodebases(items);
        }}
      />

      <UserManagementDialog
        open={userMgmtOpen}
        currentUser={authUser}
        onClose={() => setUserMgmtOpen(false)}
        onChanged={async () => {
          await refreshUsers();
          await refreshRequirements();
        }}
      />

      {/* 命令面板（Cmd/Ctrl+K）：搜索需求 + 执行操作；置于所有弹窗之后，保证层级最高 */}
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        commands={paletteCommands}
      />

      {toast}
    </div>
  );
}
