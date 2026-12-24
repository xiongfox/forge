import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Flag, ChevronLeft, ChevronRight, Focus, Plus, FileText, GitBranch, PanelLeft, Code2,
  MessageSquareCode, Sun, Moon, LogOut, Cpu,
} from "lucide-react";
import { AppHeader } from "./components/AppHeader";
import { AppSkeleton, StageSkeleton, StageStepperSkeleton } from "./components/AppSkeleton";
import { CommandPalette, type PaletteCommand } from "./components/CommandPalette";
import { HomeWorkbench } from "./components/HomeWorkbench";
import { Sidebar } from "./components/Sidebar";
import { StageCard } from "./components/StageCard";
import { StageStepper } from "./components/StageStepper";
import { PipelineProblemCard } from "./components/PipelineProblemCard";
import { LockBanner } from "./components/LockBanner";
import { StageOverrideDialog } from "./components/StageOverrideDialog";
import { SystemCapsuleBar, type SystemStatus } from "./components/SystemCapsuleBar";
import { CreateRequirementDialog } from "./components/CreateRequirementDialog";
import { RequirementConfigDialog } from "./components/RequirementConfigDialog";
import { RequirementContentWorkspace } from "./components/RequirementContentWorkspace";
import { UserManagementDialog } from "./components/UserManagementDialog";
import { Login } from "./components/Login";
import { FullscreenReaderDialog } from "./components/dialogs/FullscreenReaderDialog";
import { InteractionLedgerDialog } from "./components/dialogs/InteractionLedgerDialog";
import { StageTemplateAdminDialog } from "./components/StageTemplateAdminDialog";
import { RoleAdminDialog } from "./components/RoleAdminDialog";
import { PipelineCustomizeDialog } from "./components/dialogs/PipelineCustomizeDialog";
import { ProviderConfigDialog } from "./components/dialogs/ProviderConfigDialog";
import { ReflectionExemptionDialog } from "./components/dialogs/ReflectionExemptionDialog";
import { ResetRequirementDialog } from "./components/dialogs/ResetRequirementDialog";
import { SectionFillDialog } from "./components/dialogs/SectionFillDialog";
import { GateFixDialog } from "./components/dialogs/GateFixDialog";
import { Button, Badge, Spinner, useToast, hasOpenModal, Callout } from "./components/ui";
import { RecycleBinDialog } from "./components/RecycleBinDialog";
import { api, type GateResult } from "./lib/api";
import { PlaneProvider, usePlane } from "./lib/plane";
import { useAuth } from "./hooks/useAuth";
import { useRequirements, readLastRequirementId } from "./hooks/useRequirements";
import { useProviders } from "./hooks/useProviders";
import { useCodebases, useAllCodebaseNames } from "./hooks/useCodebases";
import { useLedger } from "./hooks/useLedger";
import { useStageRun } from "./hooks/useStageRun";
import { useRequirementLock } from "./hooks/useRequirementLock";
import { useStageActions } from "./hooks/useStageActions";
import { useRequirementActions } from "./hooks/useRequirementActions";
import { useStages } from "./hooks/useStages";
import { useIsMobile, useIsWide } from "./hooks/useIsMobile";
import { connectStageRun } from "./lib/sse";
import { ledgerEntryVisible } from "./lib/ledgerVisibility";
import { deriveStageState } from "./lib/stageState";
import { lockView } from "./lib/lockView";
import { summarizeRequirements } from "./lib/reqStats";
import {
  pickCurrentStage, pickActiveStage, stageNeighbors, buildSystemStatuses, isScopeMismatch, stageLabel,
} from "./lib/stageView";

/** 专注模式偏好（localStorage）：用户主动开启后记住，避免每次进来都是"信息荒漠" */
const FOCUS_MODE_KEY = "forge:focus-mode:v1";

/** 部署角色在 Provider 里拉一次；放在最外层，保证登录页 / 骨架屏也能收到同一份值。 */
export default function App() {
  return <PlaneProvider><AppInner /></PlaneProvider>;
}

function AppInner() {
  const { executionAvailable } = usePlane();
  const { push, node: toast } = useToast();
  const {
    requirements, setRequirements,
    selectedId, setSelectedId,
    selectedRequirement, refreshRequirements,
    reqLoaded,
  } = useRequirements();
  // ---- 供应商 / 模型 / 需求摘要（抽入 useProviders hook）----
  const {
    providers,
    executors, selfLabel,
    executorModels, loadExecutorModels,
    defaultProvider,
    provider,
    model,
    modelsByProvider,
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
  // 节点上报的门禁结论（需求级），供阶段卡片展示三态：通过 / 有阻塞 / 未验证。
  // 后端 gate-results 端点已按指纹标注 fresh；前端只在 fresh && passed 时才视作「可确认」，
  // 不自行编造绿灯（违反「不编数 / 可见性同源」）。
  const [gateResults, setGateResults] = useState<Record<string, GateResult>>({});
  const [cbBadgeKey, setCbBadgeKey] = useState(0);
  // 评审范围是唯一要跑 git 采集的辅助数据（本机实测 200~500ms），独立于主区骨架加载：
  // review 卡片据此区分「正在采集」与「确实没绑定代码库」，避免采集期间闪一句错误引导。
  const [scopeLoading, setScopeLoading] = useState(false);
  // 正在切换到的需求 id：点击后立刻给侧栏卡片一个加载态（阶段总览要 100~300ms 才回来，
  // 期间旧卡片仍是选中样式会让用户以为点击没生效，只能再点一次）。
  const [pendingSelectId, setPendingSelectId] = useState<string | null>(null);
  // 首页「待我处理」直达阶段：切换需求的同时记住要落到的阶段 id，
  // 等阶段总览加载完（loading → false）再定位，否则会被 useStages 的重置覆盖。
  const [pendingFocusStage, setPendingFocusStage] = useState<string | null>(null);
  const pendingEnteredLoadingRef = useRef(false);
  const summaryIds = useMemo(() => summaries.map((s) => s.id), [summaries]);
  const codebaseNamesById = useAllCodebaseNames(summaryIds, cbBadgeKey);

  // ---- 供应商（LLM）配置维护入口 + 管理员阶段模板管理 ----
  const [providerOpen, setProviderOpen] = useState(false);
  const [templateAdminOpen, setTemplateAdminOpen] = useState(false);
  const [roleAdminOpen, setRoleAdminOpen] = useState(false);
  const openTemplateAdmin = useCallback(() => setTemplateAdminOpen(true), []);
  const openRoleAdmin = useCallback(() => setRoleAdminOpen(true), []);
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
    stages, content, codebaseStatuses, pipelineHealth, reviewScope, viewingStage, editingStage, loading,
    editingStateRef, setStages, setContent, setCodebaseStatuses, setPipelineHealth, setReviewScope,
    setViewingStage, setEditingStage, setEditingDirty, setLoading,
    loadRequirement, refreshStages, gateGuide, handleSwitch,
  } = useStages({
    currentCodebaseId,
    setSelectedId,
    setCurrentCodebaseId,
    setCodebases,
    push,
  });

  // 默认落首页：登录后 / 刷新后不再自动恢复到「上次选中的需求」。
  // 用户明确要求「登录后直接进入首页看板」——自动恢复会把用户直接丢进需求详情，
  // 首页反而成了需要点「返回概览」才能到的第二屏。想要续做上次需求，首页看板里
  // 有显式的「继续上次」入口（lastReq → onContinue），由用户主动选择，不默认恢复。
  // lastStoredId 仍读一次，供首页「继续上次」卡片使用。
  const [lastStoredId] = useState<string | null>(() => readLastRequirementId());


  // 专注模式（默认关）：主区只保留「当前阶段产出」，需求原文 / 代码库 / 提示词收为一行入口；
  // 左侧需求列表收成细轨，右侧流程进度直接隐藏（不占版面）。
  // 默认关的理由：首次进入时右侧流程进度与需求列表是理解产品的主要线索，直接隐藏会让首屏
  // 变成"信息荒漠"。用户主动开启后记住选择（localStorage），老手不用每次重开。
  const [focusMode, setFocusMode] = useState(() => {
    try { return localStorage.getItem(FOCUS_MODE_KEY) === "1"; } catch { return false; }
  });

  // 窄屏（<768px）：侧栏从 300px 常驻列改为「56px 细轨 / 浮层抽屉」，否则详情页主区只剩 32px，
  // 顶部环节工具条的 shrink-0 段会把页面撑出横向滚动（实测 390 → 544px）。
  const isMobile = useIsMobile();
  // 三栏（侧栏 300 + 主区 + 右栏 212）需要 ≥1024：768–1023 强行三栏会把主区压到 256–468px，
  // 卡片标题逐字竖排、操作条折 4 行（实测 768 宽）。右栏在该区间不渲染，用顶部前后环节按钮导航。
  const isWide = useIsWide();

  // 左侧需求列表收起态：默认收起（桌面端首屏也收成 56px 细轨，让首页看板占满宽度），
  // 用户可手动展开 / 收起；窄屏强制收起。collapsed=true 即细轨。
  const [sidebarCollapsed, setSidebarCollapsed] = useState(true);
  // 视口切到窄屏时强制收起；回到桌面不覆盖用户原有选择
  useEffect(() => { if (isMobile) setSidebarCollapsed(true); }, [isMobile]);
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


  // 元数据 / 需求列表的首拉：必须等登录态确定后再发。
  // 旧实现无条件在挂载时拉一次，未登录（登录页）时这两个请求都是 401 → 右上角连弹
  // 4 条「未登录或会话已过期」红色提示，把还停在登录页的用户直接吓一跳。
  useEffect(() => {
    if (!authUser) return;
    refreshMeta();
    refreshRequirements();
  }, [authUser, refreshMeta, refreshRequirements]);

  // 首页工作台的默认阶段管道预览：仅在空态可见时拉一次（选中需求后由阶段总览接管）
  //
  // 依赖 authUser?.id：登录前页面也会挂载并发起这次请求，401 被下面的 catch 吞掉，
  // 登录后 effect 的其余依赖没变 → 不会重试，首页就永远缺「默认阶段管道」这一块
  // （用户表现：登录后首页底部没有默认阶段管道，刷新一下又有了）。
  // 把登录态纳入依赖，登录完成后会自动补拉一次。
  useEffect(() => {
    if (selectedId || defaultPipeline.length > 0) return;
    let cancelled = false;
    api.getPipeline()
      .then((sts) => { if (!cancelled) setDefaultPipeline(sts); })
      .catch(() => { /* 预览失败不影响首页其它内容 */ });
    return () => { cancelled = true; };
  }, [selectedId, defaultPipeline.length, authUser?.id]);

  // 单一数据加载链路：切需求 / 切系统作用域都走这里，统一拉取阶段总览、产出、评审范围
  // 与台账。loadRequirement 只做事务性的上下文切换，不再重复发同一批请求——旧实现
  // 两个写者同时 setStages/setContent，最后完成的赢，快速切需求会把 A 的产出配给 B。
  //
  // 三条链路的关系（2026-11-17 调整，解决"点卡片要等半秒"）：
  // - 主链路（阻塞 `loading`）：listStages → 各阶段正文。它决定主区卡片与右侧步骤条能否成形。
  // - 辅助 A（评审范围）：要跑 git 采集（本机实测 200~500ms），**不依赖**阶段总览，改并行发起，
  //   且不参与 `loading` —— 否则主区骨架要白等到 git 跑完。
  // - 辅助 B（跨系统台账）：与阶段总览无依赖，同样并行 + 不阻塞。
  // 旧实现把 A / B 串在主链路尾巴上，一次切需求的串行开销 ≈ 500~550ms（5 跳），
  // 现压到 ≈ max(阶段, 正文) ≈ 200ms 出头，且 A / B 的到达不再让界面再跳一次。
  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
    setLoading(true);
    setScopeLoading(true);
    // 先清上一需求的健康度：加载期间不残留旧横幅，失败路径也保持"无可判定结论"
    setPipelineHealth(null);
    // 辅助数据：与阶段总览并行，失败各自回落（评审范围失败 → 卡片按"未绑定代码库"引导）
    // 控制面实例读不了本机 git：评审范围为空，不发送注定 501 的请求。
    const auxScope = executionAvailable
      ? api.getReviewScope(selectedId, currentCodebaseId).catch(() => null)
      : Promise.resolve(null);
    const auxLedger = api.getInteractionLedger(selectedId, currentCodebaseId).catch(() => null);
    (async () => {
      try {
        const { stages: sts, codebaseStatuses: cbs, pipelineHealth: health } = await api.listStages(
          selectedId, currentCodebaseId);
        if (cancelled) return;
        setStages(sts);
        setCodebaseStatuses(cbs);
        setPipelineHealth(health);
        // 关键修复：切换系统作用域时必须同步重刷各阶段文档正文，否则看板主区仍显示
        // 上一个代码库的产出（阶段状态 / 胶囊进度会刷新，但 content 不刷新 → 表现为切不过去）。
        const outs = await Promise.all(
          sts.map((s) => api.getOutput(selectedId, s.id, "draft", currentCodebaseId)
            .then((o) => [s.id, o.content] as const)));
        if (cancelled) return;
        const map: Record<string, string | null> = {};
        outs.forEach(([sid, c]) => { map[sid] = c; });
        setContent(map);
      } catch (e) {
        if (cancelled) return;
        // 不再静默吞错：清空陈旧产出，避免「旧需求文档 + 新需求 id」被误确认。
        // 需求本身有效，不回滚选中态，用户可刷新重试。
        setStages([]);
        setContent({});
        setCodebaseStatuses({});
        setPipelineHealth(null);
        setReviewScope(null);
        push("加载阶段失败：" + (e as Error).message, "err");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    (async () => {
      const scope = await auxScope;
      if (!cancelled) { setReviewScope(scope); setScopeLoading(false); }
      // 跨系统交互契约台账：随「当前系统」切换刷新（投影按系统过滤，台账本体是共享的）
      const lg = await auxLedger;
      if (!cancelled) setLedger(lg);
      // 节点门禁结论（需求级）：失败独立回落为空（无结论=未验证），不影响主链路
      const gates = await api.getGateResults(selectedId).catch(() => null);
      if (!cancelled) setGateResults(gates?.results ?? {});
    })();
    return () => { cancelled = true; };
  }, [selectedId, currentCodebaseId]);

  // 侧栏「切换中」标记的收口：等本轮阶段总览真正加载完（loading: true → false）再清，
  // 不跟着 loadRequirement 的 resolve 清（它只等到代码库列表就返回，清早了卡片就没加载态）。
  // 失败路径（加载失败、selectedId 未变）也在 loading 落回 false 时一并清掉，不会卡住。
  useEffect(() => {
    if (!pendingSelectId) return;
    if (loading) { pendingEnteredLoadingRef.current = true; return; }
    if (pendingEnteredLoadingRef.current) {
      pendingEnteredLoadingRef.current = false;
      setPendingSelectId(null);
      // 首页「待我处理」带来的定位：总览就绪后落到卡点阶段（先清标记防重复定位）
      if (pendingFocusStage) {
        setViewingStage(pendingFocusStage);
        setPendingFocusStage(null);
      }
    }
  }, [pendingSelectId, loading, pendingFocusStage]);


  // 侧栏 / 首页 / 命令面板统一的「切换需求」入口：先落一个"切换中"标记再真正加载。
  // 点击立刻有反馈（卡片转圈 + 高亮），不用等下一条加载链路回来才知道点中了；
  // 重复点同一需求直接忽略——否则会白跑一次 git 采集（评审范围）。
  const handleSelectRequirement = useCallback((id: string, focusStage?: string | null) => {
    // 窄屏抽屉：选中即收起。否则点完需求抽屉还盖在主区上，用户必须再手动找一次「<」，
    // 「点了没反应」的观感就是这么来的（抽屉模式与桌面常驻侧栏是两种交互，不能共用收起逻辑）。
    if (isMobile) setSidebarCollapsed(true);
    if (focusStage) setPendingFocusStage(focusStage); else setPendingFocusStage(null);
    if (id === selectedId) {
      // 同一需求重复点「待我处理」：不重载，直接定位到卡点阶段
      if (focusStage) setViewingStage(focusStage);
      return;
    }
    pendingEnteredLoadingRef.current = false;
    setPendingSelectId(id);
    void loadRequirement(id);
  }, [selectedId, loadRequirement, isMobile]);

  // 回到工作台概览：清掉选中态回到首页看板。
  // 「选中需求」是单向的——点开需求后必须有显式入口才能回到概览页（顶栏 F / 侧栏看板图标）。
  // 首页现在是默认落点（登录/刷新都进首页），不再自动恢复到上次需求；
  // setSelectedId(null) 同时清掉落盘记录，首页「继续上次」卡片也不会再指向旧需求。
  const handleBackToOverview = useCallback(() => {
    if (!selectedId) return;
    pendingEnteredLoadingRef.current = false;
    setPendingSelectId(null);
    setSelectedId(null);
    setCurrentCodebaseId(null);
    // 回到首页看板时收起左侧需求列表，保持首页首屏与默认进入时一致（看板占满宽度）
    setSidebarCollapsed(true);
  }, [selectedId, setSelectedId, setCurrentCodebaseId]);

  // 跨系统交互契约台账（handle*Ledger* 及数据 / 弹窗态 / 刷新）
  // 已抽入 useLedger hook，按原名对外暴露，调用点零改动。
  const {
    ledger, setLedger,
    ledgerOpen, setLedgerOpen,
    ledgerBusy,
    refreshLedger,
    handleConfirmLedgerItem,
    handleReingestLedger,
    handleRebuildLedger,
    handleRejudgeLedger,
    handleClearLedger,
    handleDeleteLedgerEntry,
    handleConfirmLedgerEntry,
    handleResolveLedgerEntry,
    handleMergeLedgerEntry,
    handleEditLedgerEntry,
    handlePromoteCandidate,
    handleDismissCandidate,
    handleSetScope,
    handleScanUnregistered,
    handleDecideUnregistered,
  } = useLedger({ selectedId, currentCodebaseId, push, refreshStages });

  // 回收站：归档是软删，必须有 UI 入口把需求找回来，否则等于数据丢失
  const [recycleBinOpen, setRecycleBinOpen] = useState(false);

  // 归档当前需求后清掉看板选中态（轻量版 handleBackToOverview：不清侧栏折叠偏好）
  const clearSelectionForArchive = useCallback(() => {
    setPendingSelectId(null);
    setSelectedId(null);
    setCurrentCodebaseId(null);
  }, [setSelectedId, setCurrentCodebaseId]);

  // 需求域（新建 / 编辑正文 / 上传文档 / 重置产出）及其弹窗开关、目标 id
  // 已抽入 useRequirementActions hook，按原名对外暴露，调用点零改动。
  const {
    createOpen, setCreateOpen,
    editDialogId, setEditDialogId, editDialogReq,
    reqMgmtOpen, reqMgmtBusy, resetTargetId,
    handleEditRequirement,
    saveRequirementContent,
    saveRequirementConfig,
    applyDocUpload,
    handleCreated,
    handleResetClick,
    closeResetDialog,
    handleResetOutputs,
    closeRequirement,
    reopenRequirement,
    archiveRequirement,
  } = useRequirementActions({
    selectedId,
    clearSelection: clearSelectionForArchive,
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
    setContentEditId(null); // 配置弹窗与内容编辑视图互斥：开配置就退出主区编辑
    setEditDialogId(target);
    if (target !== selectedId) loadRequirement(target);
  }, [selectedId, setEditDialogId, loadRequirement]);

  // 内容编辑视图目标：非空即主区切为编辑器（侧栏列表与右侧节点保留）。
  // 与配置弹窗互斥——同一时刻只有一个编辑入口激活，避免两处表单互相覆盖。
  const [contentEditId, setContentEditId] = useState<string | null>(null);
  const contentEditReq = contentEditId ? requirements.find((r) => r.id === contentEditId) ?? null : null;

  // 侧栏「编辑内容」：先按 id 拉全量回填（列表不返回正文），再切主区进编辑视图。
  // 目标可来自任意卡片（与当前选中需求不同）——同时载入看板，避免编辑 A 却是 B 的上下文。
  const openContentEdit = useCallback((id: string) => {
    void api.getRequirement(id)
      .then((full) => setRequirements((prev) => prev.map((m) => (m.id === id ? { ...m, ...full } : m))))
      .catch(() => { /* 拉取失败仍进入编辑（列表记录兜底） */ });
    if (id !== selectedId) loadRequirement(id);
    setEditDialogId(null); // 退出配置弹窗
    setEditCodebasesExpanded(false);
    setContentEditId(id);
  }, [selectedId, loadRequirement, setRequirements, setEditDialogId]);

  // 侧栏「需求配置」：打开轻量配置弹窗（代码库区块默认收起）。
  const openConfig = useCallback((id: string) => {
    setEditCodebasesExpanded(false);
    setContentEditId(null);
    handleEditRequirement(id);
  }, [handleEditRequirement]);

  // 文档导入即时落盘（内容编辑视图与配置弹窗共用）：FormData 文件名必须是 .md
  // （原始 docx/pdf 早已在浏览器侧转换完毕）。按目标 id 上传，不依赖当前选中需求。
  const uploadDocFor = useCallback(async (id: string, markdown: string, sourceName: string, name: string) => {
    const res = await api.uploadRequirementDoc(
      id,
      new Blob([markdown], { type: "text/markdown" }),
      `${name || "需求文档"}.md`,
    );
    await applyDocUpload(id, res);
    push(`已从 ${sourceName} 导入需求文档，相关阶段已标记需重新运行`, "ok");
  }, [applyDocUpload, push]);
  // 侧栏「放大预览」入口：作用于该卡片对应的需求（保留 id 透传）
  const openCodebases = useCallback((id: string) => openCodebaseEdit(id), [openCodebaseEdit]);
  // 运行门禁引导（useStageRun）：无参即作用于当前选中需求
  const openCodebaseSettings = useCallback(() => openCodebaseEdit(), [openCodebaseEdit]);

  // 一键采纳「评审范围 4 要素」的建议值（review 卡片上的入口，多系统时 N×4 项）。
  // 确认后必须把**两份**状态一起刷新：阶段总览（待确认项 / 运行门禁）与 reviewScope
  // （运行前门禁的判据）。只刷一份会重新制造「卡片已清空、点运行仍说范围未确认」的死循环。
  // 编辑单个评审范围参数（时间窗 / 匹配关键字）：保存即确认该项并刷新两份状态
  // （阶段总览的确认门禁 + reviewScope 面板的生效值展示），与 handleConfirmReviewScope 同口径。
  const handleEditScopeItem = useCallback(async (scopeKey: string, value: string, itemText: string) => {
    if (!selectedId) return;
    try {
      await api.editReviewScopeItem(selectedId, scopeKey, value, itemText, currentCodebaseId);
      const scope = executionAvailable
        ? await api.getReviewScope(selectedId, currentCodebaseId).catch(() => null)
        : null;
      setReviewScope(scope);
      try { await refreshStages(selectedId, currentCodebaseId); } catch { /* 刷新失败不否认已保存 */ }
      push(value.trim()
        ? "评审范围参数已更新，并回到「待确认」：请在评审卡片顶部点「确认此范围」后才生效"
        : "已清除自定义值，回到自动建议值（需重新确认评审范围）", "ok");
    } catch (e) {
      push("保存评审范围失败：" + (e as Error).message, "err");
      throw e;   // 卡片据此保留编辑态，用户可直接改
    }
  }, [selectedId, currentCodebaseId, setReviewScope, refreshStages, push]);

  const handleConfirmReviewScope = useCallback(async () => {
    if (!selectedId) return;
    try {
      await api.confirmReviewScope(selectedId, currentCodebaseId);
      const scope = executionAvailable
        ? await api.getReviewScope(selectedId, currentCodebaseId).catch(() => null)
        : null;
      setReviewScope(scope);
      try { await refreshStages(selectedId, currentCodebaseId); } catch { /* 刷新失败不否认已确认 */ }
      push("评审范围已确认并锁定，现在可以运行评审了", "ok");
    } catch (e) {
      push("确认评审范围失败：" + (e as Error).message, "err");
    }
  }, [selectedId, currentCodebaseId, setReviewScope, refreshStages, push]);

  const closeEditDialog = () => {
    setEditDialogId(null);
    setEditCodebasesExpanded(false);
    // 关闭时重算评审范围：绑定增删改后签名变化 → 已过期确认由后端自动失效并回退为未确认。
    // 仅当编辑目标就是当前看板需求时回写，避免把别的需求的评审范围灌进当前看板。
    setCbBadgeKey((k) => k + 1);
    if (editDialogId && editDialogId === selectedId) {
      if (executionAvailable) {
        api.getReviewScope(editDialogId, currentCodebaseId).then(setReviewScope).catch(() => setReviewScope(null));
      }
    }
  };

  // 阶段运行 + SSE 编排（handleRun / followStage 及其运行态、门禁对话框）
  // 已抽入 useStageRun hook，按原名对外暴露，调用点零改动。
  const {
    runningStage, setRunningStage,
    runningStageIds,
    streamText,
    streamBanners,
    streamThought,
    thoughtStage,
    exemption, setExemption,
    sectionFill, setSectionFill,
    gateFix, setGateFix,
    // 需求占用：本次运行被锁拒绝的凭据（展示由下方 lockView 与轮询结果合并成一条）
    runBlock, setRunBlock,
    // 并行运行（跨系统扇出）：逐系统状态 + 一次启动全部系统 + 一次停止全部
    systemRuns,
    handleRun, handleRunAll, cancelRunAll, followStage, followManyStages,
  } = useStageRun({
    selectedId,
    currentCodebaseId,
    viewingStage,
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
    reReflecting,
    handleLLMChange,
    handleExecutionModeChange,
    handleReviewerChange,
    handleReviewerReset,
    handleShellModelChange,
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
    setGateFix,
    exemption,
    setExemption,
    push,
    refreshStages,
    refreshMeta,
    refreshLedger,
    gateGuide,
    openLedger: () => setLedgerOpen(true),
  });

  // 需求占用：选中需求期间低频轮询「谁在跑」（锁是别人在自己机器上抢的，本浏览器
  // 收不到任何事件；不轮询就只能等用户点运行撞 409 才知道）。
  const {
    lock: reqLock, loaded: lockLoaded, refresh: refreshLock, forceRelease, releasing: lockReleasing,
  } = useRequirementLock(selectedId);

  // 运行结束（runningStage 由「在跑」转「空闲」）时刷新一次占用：锁随结果提交释放，
  // 不刷新的话占用条要等到下一个轮询周期才消失。
  // 用「转移」而不是「当前值」判定：挂载时 runningStage 本就是 null，按当前值判会在
  // 打开页面时多打一次和轮询重复的请求；依赖也只跟 runningStage 走，避免 refreshLock
  // 换身份（切需求）时又重复采一次。
  const prevRunningRef = useRef<string | null>(null);
  const refreshLockRef = useRef(refreshLock);
  refreshLockRef.current = refreshLock;
  useEffect(() => {
    const was = prevRunningRef.current;
    prevRunningRef.current = runningStage;
    if (was && !runningStage) void refreshLockRef.current();
  }, [runningStage]);

  // 占用条里的「这次没启动」凭据（来自 409）在锁真的消失后自动作废：
  // 否则别人早就跑完了，界面还挂着一句「该需求正在执行」。
  // 必须等首轮采集回来（lockLoaded）再判，否则 409 刚写下就被「还没采到」清掉。
  useEffect(() => {
    if (lockLoaded && runBlock && !reqLock) setRunBlock(null);
  }, [lockLoaded, reqLock, runBlock, setRunBlock]);

  // 占用条的**唯一**判据：显式 409 优先，其次轮询结果；自己占着不提示自己。
  const lockInfo = useMemo(
    () => lockView({ block: runBlock, lock: reqLock, meId: authUser?.id ?? null }),
    [runBlock, reqLock, authUser?.id],
  );

  // 阶段定制弹窗（提示词 / 模型 / 验收标准）
  const [overrideStage, setOverrideStage] = useState<string | null>(null);

  // 阶段看板的派生视图（当前环节 / 看板展示环节 / 相邻环节 / 各系统进度 / 作用域错位）
  // 计算已抽到 lib/stageView.ts 的纯函数，组件体只做组合。
  const currentStage = pickCurrentStage(stages);
  const currentStageId = currentStage?.id ?? null;
  const activeStage = pickActiveStage(stages, viewingStage, currentStageId);
  // 顶栏 / 中间看板的状态徽标与右侧步骤条共用 8 态派生（含 SSE 运行态）
  const activeStageState = activeStage
    ? deriveStageState(activeStage, { runningStageId: runningStage, runningStageIds })
    : null;
  const { activeIdx, prevStage, nextStage } = stageNeighbors(stages, activeStage);
  // 流程编排不合法（空阶段 / 失效依赖 / 环）：主区只给一处提示卡片，界面上不重复出现。
  const pipelineInvalid = !!pipelineHealth && !pipelineHealth.ok;

  // 顶栏副标题：展示「选中需求」的有效管道链（已含自定义 / 停用 / 改序结果），
  // 让全局固定阶段的旧表述跟随需求级定制动态变化；无选中需求时回落「可定制」提示。
  const selectedSummary = summaries.find((s) => s.id === selectedId);
  const pipelineLabel = selectedSummary?.pipeline?.labels?.length
    ? selectedSummary.pipeline.labels.join(" → ")
    : null;
  const pipelineCustomized = !!selectedSummary?.pipeline
    && (selectedSummary.pipeline.custom_count > 0 || selectedSummary.pipeline.disabled_count > 0);
  const systemStatuses: Record<string, SystemStatus> = buildSystemStatuses({
    codebases, codebaseStatuses, stages, runningStage, runningStageIds, currentCodebaseId,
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
  // 需求级执行态与侧栏卡片、首页概览共用同一个分桶（lib/reqStats.ts）：
  // 进行中 + 异常（需重跑 / 已驳回）都算未收口。三处数字必须一致，否则同一屏自相矛盾。
  // 后端 summary 目前按「任一系统确认即确认」聚合，改为「最慢系统」属 P1，此处不动。
  const inProgressCount = useMemo(() => summarizeRequirements(summaries).doing, [summaries]);
  const pendingTotal = useMemo(
    () => summaries.reduce((n, s) => n + (s.pending_count ?? 0), 0),
    [summaries],
  );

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
        run: () => { handleSelectRequirement(s.id); },
      }));
    return [...ops, ...reqs];
  }, [
    focusMode, sidebarCollapsed, selectedId, dark, summaries, authUser,
    toggleFocusMode, openPipelineCustomize, openCodebaseEdit, handleSelectRequirement, logout, openTemplateAdmin,
    openLlmConfig,
  ]);

  // 后端运行态感知：打开某阶段时，若该阶段**还有 Agent 任务在跑**，自动订阅其事件流
  // （断线 / 刷新 / 关闭页面后重新打开均可续看；运行本身不依赖本连接，落库照常）。
  // 放在 activeStage 声明之后，避免反向引用导致的 TDZ。
  //
  // 三个必须守住的点（这里曾经自激成刷新环，真实现象是「整页持续闪烁 + 后端被
  // /stages、/stage/output/*、/stage/run/*/status、/agent/tasks/active 打成刷屏」）：
  //
  // 1. **问对通道**：前端订阅的是 Agent 任务通道，判据就必须是
  //    `GET /api/agent/tasks/active`。早先问的是本机 `run_manager` 的
  //    `/api/stage/run/{stage}/status`——它答的是「旧的本地执行通道有没有会话」，
  //    与前端能订阅的东西互不可见（后端 /status 现已改为只读 Agent 任务表，旧通道已下线）：
  //    要么永远判「没在跑」（该续看的续不上），
  //    要么判「在跑」却连不上（本地会话根本没有 Agent 任务）。后者的收尾刷新会改掉
  //    本 effect 的依赖（stages → followStage 身份），于是再次进入本 effect，成环。
  // 2. **不依赖 followStage 身份**：它依赖 stages，每次 refreshStages 都是新函数，
  //    把 effect 挂在它上面等价于「每次刷新都重跑一次」，环就闭合了。改由 ref 取最新值。
  // 3. **冷却**：同一 (阶段, 系统) 短时间内只探测一次，给「上游哪天又引入刷新」
  //    留一道硬上限，绝不可能退化成每帧一次。
  const followStageRef = useRef(followStage);
  useEffect(() => { followStageRef.current = followStage; }, [followStage]);
  const probeAtRef = useRef<Map<string, number>>(new Map());
  useEffect(() => {
    const sid = activeStage?.id;
    if (!sid || !selectedId) return;
    const key = `${sid}::${currentCodebaseId || ""}`;
    const now = Date.now();
    if (now - (probeAtRef.current.get(key) ?? 0) < 3000) return;
    probeAtRef.current.set(key, now);
    let cancelled = false;
    (async () => {
      try {
        const active = await api.getActiveTask(sid, selectedId, currentCodebaseId);
        if (cancelled) return;
        if (active) {
          await followStageRef.current(sid, true);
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
  }, [activeStage?.id, selectedId, currentCodebaseId, setRunningStage]);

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
        onOpenRoleAdmin={authUser?.role === "admin" ? openRoleAdmin : undefined}
        onLogout={logout}
        pipelineLabel={pipelineLabel}
        pipelineCustomized={pipelineCustomized}
        onOpenPalette={() => setPaletteOpen(true)}
        reqCount={summaries.length}
        inProgressCount={inProgressCount}
        pendingCount={pendingTotal}
        onBackToOverview={selectedId ? handleBackToOverview : undefined}
        // 窄屏抽屉的展开入口（桌面由顶栏 CSS 隐藏，常驻侧栏自带展开）。断点与 useIsMobile 同为 767px。
        onToggleSidebar={() => setSidebarCollapsed((c) => !c)}
      />

      {/* 控制面实例的能力提示：顶部一条，所有执行入口由此统一禁用 / 隐藏。
          服务端 501 是真正的边界，这里只让它更早可见（硬约束：同屏一条同类提示）。 */}
      {!executionAvailable && (
        <Callout tone="warn" className="mx-3 mt-2 shrink-0">
          当前为控制面实例（FORGE_ROLE=control）：本机执行类操作由执行节点完成，
          运行 / 评审采集 / 本机配置入口已停用。
        </Callout>
      )}

      {/* 主体：三栏（侧栏 | 主区：需求+单个环节 | 右侧 step 节点）
          专注模式下左侧收成细轨、右侧直接隐藏，主区让位给当前阶段产出 */}
      <div className="flex flex-1 min-h-0">
        <Sidebar
          overlay={isMobile}
          summaries={summaries}
          users={users}
          selectedId={selectedId}
          pendingId={pendingSelectId}
          onSelect={handleSelectRequirement}
          onNew={() => setCreateOpen(true)}
          onEdit={openContentEdit}
          onConfigure={openConfig}
          onReset={handleResetClick}
          onCustomizePipeline={openPipelineCustomize}
          onOpenCodebases={openCodebases}
          aiReadyIds={aiReadyIds}
          codebaseNamesById={codebaseNamesById}
          collapsed={sidebarCollapsed}
          onToggle={() => setSidebarCollapsed((c) => !c)}
          onBackToOverview={selectedId ? handleBackToOverview : undefined}
          onOpenRecycleBin={() => setRecycleBinOpen(true)}
        />

        {/* 窄屏抽屉遮罩：点击空白处收起需求列表（z 低于抽屉 z-50、高于主区） */}
        {isMobile && !sidebarCollapsed && (
          <button
            type="button"
            aria-label="关闭需求列表"
            className="fixed inset-0 z-40 bg-foreground/25"
            onClick={() => setSidebarCollapsed(true)}
          />
        )}

        {/* 主区是单一滚动容器：产出与卡片内容统一在这一层滚动，避免
            「外层 overflow-y-auto + 产出区 max-h-[560px] 内滚」的双层滚动打断阅读位置。
            执行日志面板已按用户要求移除（2026-11-18），命令输出/失败留痕仍在产出区展示。 */}
        <main className="flex-1 min-w-0 flex flex-col min-h-0 p-2 sm:p-4">
          <div className="flex-1 min-h-0 overflow-y-auto thin-scroll space-y-4">
          {/* 空态：直接给出「新建 / 浏览已有 / 继续上次」三个出口，而不是一句「请从左侧选择」——
              侧栏默认收成细轨，首屏必须自己给得出入口 */}
          {/* 需求列表首拉完成前不渲染空态：避免先闪一帧「从一个需求开始」 */}
          {!selectedId && (!reqLoaded || loading) && (
            <div className="h-full flex items-center justify-center gap-2 text-muted-foreground">
              <Spinner /> 加载中…
            </div>
          )}
          {!selectedId && reqLoaded && !loading && (
            <HomeWorkbench
              summaries={summaries}
              pipeline={defaultPipeline}
              lastReq={lastReq}
              onSelect={handleSelectRequirement}
              onNew={() => setCreateOpen(true)}
              onBrowse={() => setSidebarCollapsed(false)}
              onContinue={handleSelectRequirement}
              // 默认管道区块的一级入口：只有管理员能维护系统内置阶段的内容模板
              onOpenStageTemplates={authUser?.role === "admin" ? openTemplateAdmin : undefined}
              // 门禁有效性卡（2026-12-01 产品拍板的效果度量落点）：仅管理员，数据来自 /api/effect-metrics
              showGateMetrics={authUser?.role === "admin"}
            />
          )}

          {/* 内容编辑视图：占主区中间栏，侧栏列表与右侧节点保留。
              与看板互斥——编辑正文时不再渲染阶段看板，避免两块写作区同屏争抢注意力。 */}
          {contentEditReq && (
            <RequirementContentWorkspace
              requirement={contentEditReq}
              onBack={() => setContentEditId(null)}
              onSaveFields={saveRequirementContent}
              onUploadDoc={(id, markdown, sourceName) =>
                uploadDocFor(id, markdown, sourceName, contentEditReq.name)}
              onOpenConfig={() => openConfig(contentEditReq.id)}
            />
          )}

          {!contentEditReq && selectedId && selectedRequirement && (
            <>
              {/* 环节/系统工具条：压成**单行**，按语义分三段（环节 | 系统 | 视图）。
                  此前是 flex-wrap 单行塞不下就折成两行：上一环节在最左、下一环节在最右，
                  中间夹着一排彩色系统胶囊，主区开头先吃掉两行高度且视觉割裂。
                  现在上下环节合为一组图标按钮放在左侧（右侧步骤条已给出完整流程），
                  系统胶囊常驻但只占中间弹性区（可横向滚动，不再把整条撑折行）。
                  所有图标按钮都带 title，键盘与读屏仍能拿到被压缩掉的文字信息。 */}
              {stages.length > 0 && (
                <div className="flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card shadow-sm px-2.5 py-1.5 min-w-0 sm:flex-nowrap">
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
                          className="text-[11px] tabular-nums text-muted-foreground whitespace-nowrap"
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

                  <span className="hidden h-4 w-px bg-border shrink-0 sm:block" aria-hidden="true" />

                  {/* 段 2：系统上下文（常驻可见、宽度弹性、内部横向滚动）。
                      窄屏独占一行（basis-full）：与环节段挤在同一行时只剩 ~70px，胶囊会被截成「✓ fo」。 */}
                  <div className="order-2 min-w-0 flex-1 basis-full sm:order-none sm:basis-auto">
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
                      // 另：全部生效阶段都设为「不涉及」（active_stages=0）时隐藏——编排里
                      // 取消台账后入口应随之消失，判据见 lib/ledgerVisibility（与门禁同源）。
                      ledger={ledgerEntryVisible(ledger) && (codebases?.length ?? 0) >= 2
                        ? { total: ledger!.total, unclosed: ledger!.unclosed }
                        : null}
                      onLedger={() => {
                        setLedgerOpen(true);
                        if (selectedId) refreshLedger(selectedId, currentCodebaseId);
                      }}
                    />
                  </div>

                  {/* 段 3：视图开关（专注模式），与系统操作区分开。
                      刻意不提供「并行阶段切换器」：多阶段并行执行时工作台视图保持固定，
                      不随运行中的阶段来回跳。各阶段进度只在步骤条 / 卡片的状态徽标上呈现。
                      窄屏：order-1 提前到第一行右端（否则 basis-full 的胶囊会把按钮挤到第三行）。 */}
                  <div className="order-1 ml-auto shrink-0 sm:order-none sm:ml-0">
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
                </div>
              )}

              {loading ? (
                // 切需求 / 切系统时保持主区结构（导航条 + 产出卡），只把内容换成骨架，
                // 避免每次都"整块塌成一行加载文字"再重新长出来
                <StageSkeleton />
              ) : (
                <>
                  {/* 需求占用（别人正在这个需求上执行）—— 主区**唯一**一处占用提示。
                      两个来源（点了运行被拒 409 / 轮询发现）在此合并成一条：
                      同一屏出现两条说同一件事，正是项目里反复纠正过的形态。 */}
                  {lockInfo && (
                    <LockBanner
                      view={lockInfo}
                      stageName={runBlock?.stageName ?? null}
                      onRetry={activeStage ? () => { setRunBlock(null); handleRun(activeStage.id); } : undefined}
                      onDismiss={() => setRunBlock(null)}
                      canForceRelease={authUser?.role === "admin"}
                      releasing={lockReleasing}
                      onForceRelease={async () => {
                        const ok = await forceRelease("管理员在需求看板强制释放");
                        push(ok ? "已强制释放该需求占用，可重新运行" : "释放失败：占用可能已结束或已被释放",
                          ok ? "ok" : "err");
                        if (ok) setRunBlock(null);
                      }}
                    />
                  )}

                  {/* 流程编排不合法 → 主区**唯一**一处提示（不再另加顶部告警条，
                      避免「顶部黄条 + 空态文案」两处重复说同一件事）。 */}
                  {pipelineInvalid && (
                    <PipelineProblemCard
                      issues={pipelineHealth?.issues ?? []}
                      onOpenPipeline={() => openPipelineCustomize(selectedId)}
                    />
                  )}

                  {activeStage ? (
                    <>
                  {/* 当前阶段产出 —— 看板主体，置顶优先占据视口 */}
                  <StageCard
                    key={activeStage.id}
                    stage={activeStage}
                    content={content[activeStage.id] ?? null}
                    scopeMismatch={scopeMismatch}
                    running={runningStageIds.includes(activeStage.id)}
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
                    // 台账门禁 / 契约回归拦截时的可点出口：直接打开台账面板
                    onOpenLedger={() => setLedgerOpen(true)}
                    reReflecting={reReflecting === activeStage.id}
                    onSave={(c) => handleSave(activeStage.id, c)}
                    onFullscreen={handleViewDoc}
                    onConfirmPending={(t, inp) => handleConfirmPending(activeStage.id, t, inp)}
                    // 每阶段独立 LLM：生效值（需求覆盖 > 阶段静态默认 > 全局默认）
                    llm={{
                      provider: activeStage.provider ?? provider,
                      model: activeStage.model ?? model,
                    }}
                    providers={providers}
                    // 执行器清单（claude / codebuddy / trae / dsh，含本机安装探测）
                    executors={executors}
                    selfLabel={selfLabel}
                    executorModels={executorModels}
                    loadExecutorModels={loadExecutorModels}
                    onShellModelChange={(m) => handleShellModelChange(activeStage.id, m)}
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
                    reviewScopeLoading={scopeLoading}
                    onConfirmReviewScope={handleConfirmReviewScope}
                    onEditScopeItem={handleEditScopeItem}
                    onBindCodebase={() => openCodebaseEdit()}
                    requirementId={selectedId}
                    requirementName={selectedRequirement?.name}
                    currentSystemName={codebases.find((c) => c.id === currentCodebaseId)?.name ?? null}
                    gateResult={gateResults[`${activeStage.id}|${currentCodebaseId ?? ""}`]}
                    references={selectedRequirement?.references}
                    stages={stages}
                    // 并行运行：>=2 个已绑定系统时卡片底部出现「并行运行全部系统」
                    codebases={codebases}
                    systemRuns={systemRuns}
                    onRunAll={() => handleRunAll(activeStage.id)}
                    onCancelAll={() => cancelRunAll(activeStage.id)}
                    onDocAdopted={() => { void refreshStages(selectedId, currentCodebaseId); }}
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
                  ) : (
                    // 一个阶段都没有：编排合法（没有生效阶段）时给一句中性引导；
                    // 编排不合法时上方已给出问题卡片，这里不再重复说一遍。
                    !pipelineInvalid && (
                      <div className="rounded-xl border border-dashed border-border bg-card px-5 py-10 text-center">
                        <p className="text-[13px] font-bold text-foreground">该需求还没有可运行的环节</p>
                        <p className="mt-1.5 text-[12px] leading-6 text-muted-foreground">
                          在左侧需求卡片右上角的「流程编排」里启用需要的环节，或新建一个需求开始。
                        </p>
                      </div>
                    )
                  )}
                </>
              )}
            </>
          )}
          </div>
        </main>

        {/* 右侧：流程节点 step 面板（点击节点即联动中间看板；专注模式 / 窄屏下直接隐藏，不占版面）。
            加载期间渲染同宽骨架：`stages` 在切需求时会被清空，若这一栏直接不渲染，主区会先被
            撑宽、数据回来再被挤回去（一次点击抖两下），且用户完全看不到"进度正在来"。
            流程编排不合法时整栏收起（2026-11-18 用户要求）：此时"流程进度"要么没阶段可显示，
            要么显示的是被静默收敛过的残缺链路，两种都会误导用户——主区已有唯一的问题卡片。 */}
        {selectedId && !focusMode && isWide && !pipelineInvalid && (
          stages.length > 0 ? (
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
              runningStageIds={runningStageIds}
            />
          ) : loading ? (
            <StageStepperSkeleton />
          ) : (
            // 该需求一个阶段都没有（编排本身合法，只是没启用环节）：右栏同样给一条说明，
            // 而不是整栏消失
            <aside className="w-[212px] shrink-0 border-l border-border bg-card/50 flex flex-col">
              <div className="px-3 py-2 border-b border-border shrink-0 flex items-center gap-1.5">
                <Flag className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                <h3 className="text-[12px] font-bold truncate">流程进度</h3>
              </div>
              <p className="p-3 text-[12px] leading-5 text-muted-foreground">
                该需求暂无环节。在左侧卡片的「流程编排」里启用后，这里会显示逐步进度。
              </p>
            </aside>
          )
        )}
      </div>

      {/* 全屏阅读器（需求原文 / 阶段产出主动放大） */}
      <FullscreenReaderDialog
        doc={fullscreen}
        onClose={() => setFullscreen(null)}
        references={selectedRequirement?.references}
      />

      {/* 关联代码库并入「需求配置」弹窗（下方 RequirementConfigDialog），不再有独立弹窗 */}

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
          onRejudge: handleRejudgeLedger,
          onClear: handleClearLedger,
          onDeleteEntry: handleDeleteLedgerEntry,
          onConfirmEntry: handleConfirmLedgerEntry,
          onResolveEntry: handleResolveLedgerEntry,
          onMergeEntry: handleMergeLedgerEntry,
          onEditEntry: handleEditLedgerEntry,
          onPromoteCandidate: handlePromoteCandidate,
          onDismissCandidate: handleDismissCandidate,
          onSetScope: handleSetScope,
          onScanUnregistered: handleScanUnregistered,
          onDecideUnregistered: handleDecideUnregistered,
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
          onSaved={async (info) => {
            await refreshStages(selectedId);
            await refreshMeta();
            // 验收标准是反思的判定基准：变了就让既有反思过期（后端已标记），
            // 这里必须说出来——否则用户会以为「改了标准、点确定还是老样子」。
            if ((info?.reflection_invalidated ?? 0) > 0) {
              push("验收标准已变更：该阶段既有反思已标记过期，下次点「确定」会先按新标准自动重新反思并重新判定。", "info");
            }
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
        onRerunWithFeedback={(sid) => { setExemption(null); handleRun(sid, "gate_fix"); }}
      />

      {/* 缺章自愈环：确认被章节契约拦下、且失败项均为纯缺章时，提供一键自动补章入口 */}
      <SectionFillDialog
        sectionFill={sectionFill}
        onClose={() => setSectionFill(null)}
        onFill={(sid) => { setSectionFill(null); handleRun(sid, "section_fill"); }}
      />

      {/* 确认门驳回反馈闭环：确认被结构类门禁拦下时，展示驳回意见并提供「带反馈重跑」
          （意见 + 上一轮产出注入提示词定向修订；普通重跑同样会自动注入已落库的意见） */}
      <GateFixDialog
        gateFix={gateFix}
        onClose={() => setGateFix(null)}
        onRerun={(sid) => { setGateFix(null); handleRun(sid, "gate_fix"); }}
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

      {/* 角色人格管理（仅管理员）：维护内置角色的 system_prompt，写回 + 热重载 */}
      {authUser?.role === "admin" && (
        <RoleAdminDialog open={roleAdminOpen} onClose={() => setRoleAdminOpen(false)} />
      )}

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
          onGroupLaunched={(ids) => {
            // 只有当前看板需求的工作台能订阅：定制别的需求时不挂流，
            // 避免把 A 需求的事件写进 B 需求的实时视图。
            if (pipelineReqId === selectedId) followManyStages(ids);
          }}
          onChanged={async () => {
            // 定制的就是当前看板需求时，阶段总览 / 步骤条需跟着变；
            // 定制其它需求只需刷新需求摘要（进度 Badge 随有效阶段数变化）
            if (selectedId && pipelineReqId === selectedId) {
              await refreshStages(selectedId, currentCodebaseId);
              // 契约台账模式变更会改变 active_stages：重拉台账让系统条上的
              // 「跨系统契约」入口即时出现 / 消失（否则要等切需求才刷新）。
              await refreshLedger(selectedId, currentCodebaseId);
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

      {/* 回收站：恢复归档需求后刷新主列表与摘要，让需求重新出现在侧栏 */}
      <RecycleBinDialog
        open={recycleBinOpen}
        onClose={() => setRecycleBinOpen(false)}
        onRestored={async () => {
          await refreshRequirements();
          await refreshMeta();
        }}
      />

      <RequirementConfigDialog
        requirement={contentEditId ? null : editDialogReq}
        users={users}
        initialCodebasesExpanded={editCodebasesExpanded}
        onClose={closeEditDialog}
        onSaveFields={saveRequirementConfig}
        onCloseRequirement={closeRequirement}
        onReopenRequirement={reopenRequirement}
        onArchiveRequirement={archiveRequirement}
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
