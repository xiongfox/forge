import { useEffect, useState } from "react";
import { FlaskConical, Flag, ChevronLeft, ChevronRight, Focus } from "lucide-react";
import { AppHeader } from "./components/AppHeader";
import { Sidebar } from "./components/Sidebar";
import { RequirementPanel } from "./components/RequirementPanel";
import { StageCard } from "./components/StageCard";
import { StageStepper } from "./components/StageStepper";
import { StageOverrideDialog } from "./components/StageOverrideDialog";
import { SystemCapsuleBar, type SystemStatus } from "./components/SystemCapsuleBar";
import { CreateRequirementDialog } from "./components/CreateRequirementDialog";
import { RequirementEditDialog } from "./components/RequirementEditDialog";
import { UserManagementDialog } from "./components/UserManagementDialog";
import { Login } from "./components/Login";
import { CodebaseDialog } from "./components/dialogs/CodebaseDialog";
import { FullscreenReaderDialog } from "./components/dialogs/FullscreenReaderDialog";
import { InteractionLedgerDialog } from "./components/dialogs/InteractionLedgerDialog";
import { PromptMaintenanceDialog } from "./components/dialogs/PromptMaintenanceDialog";
import { ProviderConfigDialog } from "./components/dialogs/ProviderConfigDialog";
import { ReflectionExemptionDialog } from "./components/dialogs/ReflectionExemptionDialog";
import { ResetRequirementDialog } from "./components/dialogs/ResetRequirementDialog";
import { SectionFillDialog } from "./components/dialogs/SectionFillDialog";
import { Button, Badge, Spinner, useToast } from "./components/ui";
import { api } from "./lib/api";
import { useAuth } from "./hooks/useAuth";
import { useRequirements } from "./hooks/useRequirements";
import { useProviders } from "./hooks/useProviders";
import { useCodebases } from "./hooks/useCodebases";
import { useLedger } from "./hooks/useLedger";
import { usePromptMaintenance } from "./hooks/usePromptMaintenance";
import { useStageRun } from "./hooks/useStageRun";
import { useStageActions } from "./hooks/useStageActions";
import { useRequirementActions } from "./hooks/useRequirementActions";
import { useStages } from "./hooks/useStages";
import { connectStageRun } from "./lib/sse";
import { STATUS_META } from "./lib/utils";
import {
  pickCurrentStage, pickActiveStage, stageNeighbors, buildSystemStatuses, isScopeMismatch,
} from "./lib/stageView";

export default function App() {
  const { push, node: toast } = useToast();
  const {
    requirements, setRequirements,
    selectedId, setSelectedId,
    selectedRequirement, refreshRequirements,
  } = useRequirements();
  // ---- 供应商 / 模型 / 需求摘要（抽入 useProviders hook）----
  const {
    providers, setProviders,
    defaultProvider, setDefaultProvider,
    provider, setProvider,
    model, setModel,
    models, setModels,
    modelsByProvider, setModelsByProvider,
    summaries, setSummaries,
    refreshMeta, onProviderChange,
  } = useProviders({ push });
  // ---- 关联代码库 / 当前系统作用域（抽入 useCodebases hook）----
  const {
    codebases, setCodebases,
    currentCodebaseId, setCurrentCodebaseId,
    codebaseOpen, setCodebaseOpen,
    refreshCodebases,
  } = useCodebases();
  // ---- 提示词 / 供应商配置维护入口（抽入 usePromptMaintenance hook）----
  const {
    promptOpen, setPromptOpen,
    providerOpen, setProviderOpen,
    pipeline, setPipeline,
    promptStage, setPromptStage,
    openPrompts, promptStageName,
  } = usePromptMaintenance({ push });
  const [dark, setDark] = useState(false);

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


  // 左侧需求列表收起态：初始与「专注模式默认开」保持一致（收起为细轨），也可手动展开 / 收起
  const [sidebarCollapsed, setSidebarCollapsed] = useState(true);
  // 专注模式（默认开）：主区只保留「当前阶段产出」，需求原文 / 代码库 / 提示词收为一行入口；
  // 左侧需求列表收成细轨，右侧流程进度直接隐藏（不占版面）
  const [focusMode, setFocusMode] = useState(true);
  // 专注模式切换：进入时收起左侧需求列表（右侧流程进度直接隐藏），退出时恢复
  const toggleFocusMode = () => {
    const next = !focusMode;
    setFocusMode(next);
    setSidebarCollapsed(next);
  };
  const [fullscreen, setFullscreen] = useState<{ content: string; title: string; docLabel?: string; reqName?: string; version?: string; codebaseName?: string } | null>(null);

  // ---- 认证态（抽入 useAuth hook，见 ./hooks/useAuth）----
  const { authUser, authChecked, users, refreshUsers, logout, setAuthUser } = useAuth();
  const [userMgmtOpen, setUserMgmtOpen] = useState(false);


  // 主题
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
  }, [dark]);


  useEffect(() => { refreshMeta(); refreshRequirements(); }, [refreshMeta, refreshRequirements]);

  // 切换代码库胶囊 → 重新拉取阶段总览（含按所选库解析的评审范围待确认事项）与评审范围，
  // 使「评审范围确认」「看板 scopeMismatch 清空」等随所选系统即时联动。
  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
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
        if (!cancelled) {
          const map: Record<string, string | null> = {};
          outs.forEach(([sid, c]) => { map[sid] = c; });
          setContent(map);
        }
        const scope = await api.getReviewScope(selectedId, currentCodebaseId).catch(() => null);
        if (!cancelled) setReviewScope(scope);
        // 跨系统交互契约台账：随「当前系统」切换刷新（投影按系统过滤，台账本体是共享的）
        const lg = await api.getInteractionLedger(selectedId, currentCodebaseId).catch(() => null);
        if (!cancelled) setLedger(lg);
      } catch { /* ignore */ }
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
  } = useLedger({ selectedId, currentCodebaseId, push, refreshStages });

  // 需求域（新建 / 编辑正文 / 上传文档 / 重置产出）及其弹窗开关、目标 id
  // 已抽入 useRequirementActions hook，按原名对外暴露，调用点零改动。
  const {
    createOpen, setCreateOpen,
    editDialogId, setEditDialogId, editDialogReq,
    reqMgmtOpen, reqMgmtBusy, resetTargetId,
    handleEditRequirement,
    saveRequirementById,
    handleSaveRequirement,
    applyDocUpload,
    handleUploadDoc,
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
    handleRun, followStage,
  } = useStageRun({
    selectedId,
    currentCodebaseId,
    stages,
    provider,
    model,
    reviewScope,
    setReviewScope,
    setCodebaseOpen,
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
  const { activeIdx, prevStage, nextStage } = stageNeighbors(stages, activeStage);
  const systemStatuses: Record<string, SystemStatus> = buildSystemStatuses({
    codebases, codebaseStatuses, stages, runningStage, currentCodebaseId,
  });
  // 切换系统作用域后看板主体现状：当前展示阶段的产出明确归属另一个系统时，看板应清空
  // （显示空态 + 提示基于本系统运行），而非残留上一个系统的产出。
  const scopeMismatch = isScopeMismatch(currentCodebaseId, activeStage);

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
    const docLabel = st?.label || st?.name || id;
    const ver = `V1.${st?.minor_version ?? 0}`;
    setFullscreen({ content: c, title: `${docLabel} ${ver}`, docLabel, reqName: selectedRequirement?.name, version: ver, codebaseName: codebases.find((c) => c.id === currentCodebaseId)?.name ?? undefined });
  };

  // 会话未校验完成 → 先展示加载占位（避免未登录就闪一下主界面）
  if (!authChecked) {
    return (
      <div className="h-screen flex items-center justify-center bg-background text-muted-foreground">
        <Spinner />
      </div>
    );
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
        providers={providers}
        provider={provider}
        model={model}
        models={models}
        onProviderChange={onProviderChange}
        onModelChange={setModel}
        onOpenProviderConfig={() => setProviderOpen(true)}
        onOpenPrompts={openPrompts}
        dark={dark}
        onToggleDark={() => setDark((d) => !d)}
        authUser={authUser}
        onOpenUserManagement={() => setUserMgmtOpen(true)}
        onLogout={logout}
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
          onEdit={handleEditRequirement}
          onReset={handleResetClick}
          collapsed={sidebarCollapsed}
          onToggle={() => setSidebarCollapsed((c) => !c)}
        />

        <main className="flex-1 min-w-0 overflow-y-auto thin-scroll p-4 space-y-4">
          {!selectedId && (
            <div className="h-full flex flex-col items-center justify-center text-muted-foreground">
              <FlaskConical className="h-16 w-16 mb-4 opacity-20" />
              <p className="text-sm font-semibold text-foreground">从左侧选择一个需求，或新建需求</p>
              <p className="text-xs mt-1">六阶段管道将按确认门逐级解锁；看板聚焦当前环节产出，右侧步骤条可随时切换。</p>
              {sidebarCollapsed && (
                <Button size="sm" variant="outline" className="mt-3" onClick={() => setSidebarCollapsed(false)}>
                  <ChevronRight className="h-3.5 w-3.5" /> 展开需求列表
                </Button>
              )}
            </div>
          )}

          {selectedId && selectedRequirement && (
            <>
              {/* 环节导航条（单行 compact）：环节位置 + 当前状态 + 专注模式 + 上下环节切换
                  原「当前环节横幅」已并入此条，减少一块纵向占位，让产出卡片更靠上 */}
              {stages.length > 0 && (
                <div className="flex items-center gap-2 flex-wrap rounded-xl border border-border bg-card shadow-sm px-3 py-2">
                  <Button size="sm" variant="outline" disabled={!prevStage} onClick={() => prevStage && handleSwitch(prevStage.id)}>
                    <ChevronLeft className="h-3.5 w-3.5" /> {prevStage ? prevStage.name.split(" · ")[0] : "上一环节"}
                  </Button>
                  <span className="text-[11.5px] font-semibold text-muted-foreground">
                    环节 {activeIdx + 1} / {stages.length}
                  </span>
                  {activeStage && (
                    <>
                      <span className="text-[13px] font-bold text-foreground">{activeStage.name}</span>
                      <Badge className={STATUS_META[activeStage.status]?.cls}>
                        {STATUS_META[activeStage.status]?.label}
                      </Badge>
                    </>
                  )}
                  {currentStageId && activeStage && activeStage.id !== currentStageId && (
                    <Button size="sm" variant="ghost" onClick={() => handleSwitch(currentStageId)} title="回到流程当前所处环节">
                      <Flag className="h-3.5 w-3.5" /> 回到当前环节
                    </Button>
                  )}
                  <div className="ml-auto flex items-center gap-2">
                    <SystemCapsuleBar
                      codebases={codebases}
                      currentCodebaseId={currentCodebaseId}
                      onSelect={(id) => {
                        setCurrentCodebaseId(id);
                        // 切换系统作用域时退出编辑态，避免残留其它系统的草稿编辑态
                        setEditingStage(false);
                        setEditingDirty(false);
                      }}
                      onManage={() => setCodebaseOpen(true)}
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
                    <Button
                      size="sm"
                      variant={focusMode ? "primary" : "ghost"}
                      onClick={toggleFocusMode}
                      title="专注模式：主区只显示当前阶段产出，自动收起需求列表、隐藏流程进度"
                    >
                      <Focus className="h-3.5 w-3.5" /> 专注模式
                    </Button>
                    <Button size="sm" variant="outline" disabled={!nextStage} onClick={() => nextStage && handleSwitch(nextStage.id)}>
                      {nextStage ? nextStage.name.split(" · ")[0] : "下一环节"} <ChevronRight className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </div>
              )}

              {loading ? (
                <div className="flex items-center gap-2 text-muted-foreground p-8">
                  <Spinner /> 加载阶段…
                </div>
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
                    modelsByProvider={modelsByProvider}
                    onLLMChange={(p, m) => handleLLMChange(activeStage.id, p, m)}
                    // 生效执行模式（自研 self / 执行器 shell）与执行器 CLI：决定卡片徽章与下拉形态
                    executionMode={activeStage.execution_mode}
                    shellCli={activeStage.shell_cli}
                    onExecutionModeChange={(mode, cli, clear) => handleExecutionModeChange(activeStage.id, mode, cli, clear)}
                    onCustomize={() => setOverrideStage(activeStage.id)}
                    reviewScope={reviewScope}
                    onBindCodebase={() => setCodebaseOpen(true)}
                    requirementId={selectedId}
                    requirementName={selectedRequirement?.name}
                    currentSystemName={codebases.find((c) => c.id === currentCodebaseId)?.name ?? null}
                    references={selectedRequirement?.references}
                    stages={stages}
                  />

                  {/* 参考材料 —— 专注模式下收为一行入口，让位给阶段产出 */}
                  {focusMode ? (
                    <button
                      onClick={toggleFocusMode}
                      className="w-full rounded-xl border border-dashed border-border px-4 py-2.5 text-[12px] text-muted-foreground hover:border-brand hover:text-brand transition"
                    >
                      专注模式：主区仅显示当前阶段产出，需求列表已收起、流程进度已隐藏 · 点击退出并恢复
                      （关联代码库请走导航条「代码库」入口，提示词 / 模型改请走阶段卡片「定制」）
                    </button>
                  ) : (
                    <>
                      {/* 参考材料：仅保留需求原文。
                          提示词维护不再在此内联展示——阶段卡片上的「定制」按钮已覆盖
                          提示词 / 模型 / 验收标准的修改，避免同一功能在两处重复出现。 */}
                      <RequirementPanel
                        requirementId={selectedId}
                        title={selectedRequirement.name}
                        content={selectedRequirement.content ?? ""}
                        docName={selectedRequirement.doc_name ?? null}
                        references={selectedRequirement.references}
                        onFullscreen={() => setFullscreen({ content: selectedRequirement.content ?? "", title: selectedRequirement.name })}
                        onSave={handleSaveRequirement}
                        onUploadDoc={handleUploadDoc}
                        defaultOpen={false}
                      />
                    </>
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
          />
        )}
      </div>

      {/* 全屏阅读器（需求原文 / 阶段产出主动放大） */}
      <FullscreenReaderDialog
        doc={fullscreen}
        onClose={() => setFullscreen(null)}
        references={selectedRequirement?.references}
      />

      {/* 关联代码库（导航条「代码库」入口；弹窗维护，不占主区版面） */}
      <CodebaseDialog
        open={codebaseOpen}
        onClose={() => {
          // 关闭时重算评审范围：绑定增删改后签名变化 → 已过期确认由后端自动失效并回退为未确认
          setCodebaseOpen(false);
          if (selectedId) {
            api.getReviewScope(selectedId, currentCodebaseId).then(setReviewScope).catch(() => setReviewScope(null));
          }
        }}
        requirementId={selectedId}
        users={users}
        onChanged={async () => {
          if (!selectedId) return;
          await refreshStages(selectedId);
          await refreshMeta();
          await refreshCodebases(selectedId);
        }}
        onCodebasesChange={setCodebases}
      />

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
          stageName={stages.find((s) => s.id === overrideStage)?.name || overrideStage}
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

      {/* 全局提示词维护（顶栏入口；无需选中需求） */}
      <PromptMaintenanceDialog
        open={promptOpen}
        onClose={() => setPromptOpen(false)}
        pipeline={pipeline}
        stageId={promptStage}
        stageName={promptStageName}
        onSelectStage={setPromptStage}
      />

      {/* LLM 配置（所有大模型访问统一经 LiteLLM 代理转发到真实地址；本弹窗维护 providers.yaml） */}
      <ProviderConfigDialog
        open={providerOpen}
        onClose={() => setProviderOpen(false)}
        providers={providers}
        current={provider || defaultProvider}
        onChanged={async () => { await refreshMeta(); }}
        onSaved={async (name) => {
          setProviderOpen(false);
          push("供应商配置已保存并生效", "ok");
          // 配置保存后重建下拉：直接取「供应商 → 模型清单」配置关系（不再查全局 /v1/models）
          const msMap = await refreshMeta();
          if (name === provider) {
            setModels(msMap[name] || []);
          }
        }}
      />

      <CreateRequirementDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        users={users}
        onCreate={api.createRequirement}
        onCreated={handleCreated}
        onUploadDoc={async (id, markdown, originalName) => {
          const res = await api.uploadRequirementDoc(id, new Blob([markdown], { type: "text/markdown" }), originalName);
          await applyDocUpload(id, res);
        }}
      />

      <RequirementEditDialog
        requirement={editDialogReq}
        users={users}
        onClose={() => setEditDialogId(null)}
        onSave={saveRequirementById}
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

      {toast}
    </div>
  );
}
