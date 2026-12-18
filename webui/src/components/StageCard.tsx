import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { Play, Check, RotateCcw, Pencil, Maximize2, Lock, Loader2, AlertTriangle, Cpu, Settings2, ArrowDown, Sparkles, Download, FolderGit2, Boxes, BookMarked, Wand2, Scale } from "lucide-react";
import { cn, fmtDate, downloadMarkdown, buildStageDocName } from "../lib/utils";
import { replaceMermaidBlock } from "../lib/mermaidDoc";
import { stageLabel, parallelSystemChips } from "../lib/stageView";
import { deriveStageState } from "../lib/stageState";
import { runNotice } from "../lib/runStatus";
import { Button, Badge } from "./ui";
import { MarkdownView } from "./MarkdownView";
import { ThoughtPanel } from "./ThoughtPanel";
import { ReviewFindingsPanel } from "./ReviewFindingsPanel";
import { ConvergenceBar } from "./ConvergenceBar";
import { BuildChangesPanel } from "./BuildChangesPanel";
import { BuildVerifyPanel, TestVerifyPanel } from "./BuildVerifyPanel";
import type { ObjectiveCheck } from "./ReflectionPanel";
import { ReflectionPanel } from "./ReflectionPanel";
import { ModelPlanSummary } from "./modelPlan/ModelPlanSummary";
import { DocMetaBar } from "./DocMetaBar";
import { RevisionPanel } from "./RevisionPanel";
import {
  StageFullscreenEditDialog,
  StagePendingBlockedDialog,
  StageExtConfirmDialog,
  StageAdoptConfirmDialog,
} from "./dialogs/StageCardDialogs";
import { CliModelSelect } from "./modelPlan/CliModelSelect";
import { ModelPlanRow } from "./modelPlan/ModelPlanRow";
import { PLAN_SELECT_CLASS, type PlanWriteResult } from "./modelPlan/modelPlanSelect";
import { modelPlanKey, useModelPlanDisclosure } from "./modelPlan/useModelPlanDisclosure";
import { api, type ReviewFinding, type AdoptEvent, type StageInfo, type ReviewScope, type RequirementReference, type CodebaseBinding, type SystemRunState, type ExecutorInfo, type ExecutorModels, type GateResult } from "../lib/api";
import { usePlane } from "../lib/plane";

// token 数格式化：>=10000 用 k 缩写，否则加千分位
function fmtTokens(n?: number): string {
  const v = Math.max(0, Math.round(n ?? 0));
  if (v >= 10000) return `${(v / 1000).toFixed(1)}k`;
  return v.toLocaleString("en-US");
}

// 门禁阻塞项 → 可执行动作文案：把「拦了什么」补成「第一步做什么」。
// 与 useStageActions.ts 的 409 弹窗文案同源（同一批 blocked_by），保证看板常驻徽章
// 与点击确认后的弹窗说同一句话，不让用户先看到「N 项阻塞」再看到另一套说法。
const GATE_ACTION_HINTS: Record<string, string> = {
  interaction_ledger: "去「跨系统交互契约台账」面板逐条确认未闭环条目",
  ledger_provisional: "先跑完尚未调研的绑定系统，台账定稿后自动放行",
  research_interaction_format: "回到 Research 补齐跨代码库交互专章与表格后重新确认",
  research_sections: "按章节契约补齐缺失章节后重新确认",
  stage_verdict: "修复不达标的产出后重跑，或带责放行（留痕）",
  contract_regression: "把实现补回去，或在台账里把契约修订成代码里真实的接口",
  build_change: "重跑构建阶段（git 工作区零变更不可豁免）",
  code_fact_alignment: "重跑本阶段：驳回意见已带真实行号定位表，引用照代码事实清单抄；确需保留则带责放行",
  reflection_stale: "重新反思一次以基于当前产出重判",
  reflection_unmet: "修复未达标项后重跑，或带责豁免",
};

function gateActionHint(blockers: GateResult["blockers"]): string {
  const hints: string[] = [];
  for (const b of blockers ?? []) {
    const key = b?.blocked_by;
    if (key && GATE_ACTION_HINTS[key]) hints.push(GATE_ACTION_HINTS[key]);
  }
  // 去重保序，最多列 3 条动作，避免悬停提示变长文
  const uniq = [...new Set(hints)].slice(0, 3);
  return uniq.join("；") || "详见门禁结论";
}


// 控制台展示「实时产出」+「思考过程」（可折叠）。思考过程由后端以独立 thought 事件透传，
// 不计入草稿正文。兼容兜底：剥离流中可能残留的 «THINK» / «OUT» 分隔标记（旧后端注入）。
function stripStreamMarkers(s: string): string {
  return s.replace(/«(?:THINK|OUT)»/g, "");
}

// 思考过程折叠面板（ThoughtPanel）已抽至 ./ThoughtPanel.tsx，按原名引用。

// 状态播报条：阶段入口 / 执行模式 / 评审范围 / 保存结果等属于「运行状态」而非文档正文。
// 后端以独立 banner 事件透传，前端在此单独渲染，绝不并入 streamText（实时产出）——
// 否则阶段刚启动就有一行内容，会把思考过程（S0）提前收起，与「先思考、后产出」的
// 展示顺序相悖。运行结束后仅保留最后一条作收尾提示，避免长播报刷屏。
function BannerStrip({ banners, collapsed = false }: { banners: string[]; collapsed?: boolean }) {
  if (!banners.length) return null;
  const list = collapsed ? banners.slice(-1) : banners;
  return (
    <div className={cn(
      "rounded-lg border border-brand/25 bg-brand/5 px-3 py-2 space-y-1 text-[12px] leading-5 text-foreground/80",
      !collapsed && "max-h-28 overflow-auto thin-scroll"
    )}>
      {list.map((b, i) => (
        <div key={i} className="whitespace-pre-wrap break-words">{b}</div>
      ))}
    </div>
  );
}

export function StageCard({
  stage, content, running, streamText, streamBanners, streamThought,
  editing, onEditingChange, onDirtyChange,
  onRun, onConfirm, onReject, onSave, onFullscreen,
  // 反思闭环：改进重跑（F2/F7，依据上一轮反思差分反馈重跑）/ 重新反思（F5，仅重跑反思不清迭代）
  onReRunFix, onReReflect, reReflecting,
  // 打开「跨系统交互契约台账」面板：门禁拦截（台账未闭环 / 契约回归失败）时的一键跳转出口
  onOpenLedger,
  // 待确认项确认入口：逐项确认（可附带用户填写的决策意见 / 需输入类事项的确认信息）
  onConfirmPending,
  // 每阶段独立 LLM：当前生效的 provider/model + 可选项 + 变更回调
  llm, providers, modelsByProvider, onLLMChange,
  // 执行模式（自研 self / 执行器 shell）与执行器 CLI（claude）：决定下拉是模型还是执行器芯片
  executionMode, shellCli, executors, selfLabel,
  executorModels, loadExecutorModels, onShellModelChange,
  // 验收方案（谁判产出是否达标）：与执行方案独立，可各自选执行器 / 供应商 / 模型。
  // 生效值来自后端 stages 响应里的 stage.reviewer（已按四层优先级解析好），
  // 组件内不再单独接一份 props，避免「两处来源不一致」。
  onReviewerChange, onReviewerReset,
  // 卡片内直接切换执行方式（自研 / 执行器 Claude），无需进「定制」弹窗
  onExecutionModeChange,
  onCustomize,
  // 评审范围（仅 review 阶段使用）：从需求绑定代码库解析出的范围 + 打开代码库绑定入口
  // + 一键采纳范围建议值（逐项确认仍保留，要改时间窗 / 关键字的人走那条路）
  reviewScope, reviewScopeLoading, onConfirmReviewScope, onBindCodebase,
  // 需求 id（评审发现抽取 / 采纳修复需要）
  requirementId,
  // 需求标题（作为阶段文档下载文件名前缀）
  requirementName,
  // 当前选中的「系统」（代码库）名称：胶囊系统条切换后传入，标注本卡片运行/查看的作用域
  currentSystemName,
  // 节点上报的门禁结论（本阶段·本系统）：只做可见性提示，不改变确认按钮的禁用逻辑
  gateResult,
  scopeMismatch,
  references,
  stages,
  // 并行运行（跨系统扇出）：已绑定系统清单 + 逐系统运行状态 + 并行入口 / 全部停止
  codebases, systemRuns, onRunAll, onCancelAll,
  // 采用历史版本后回调：正文换了、阶段回到 draft，必须重新拉阶段数据
  onDocAdopted,
}: {
  stage: StageInfo;
  content: string | null;
  running: boolean;
  streamText: string;
  // 状态播报（阶段入口 / 执行模式 / 评审范围 / 保存结果），独立展示、不算实时产出
  streamBanners?: string[];
  streamThought: string;
  editing: boolean;                      // 编辑态由 App 受控（右侧 step「修改」可直接进入）
  onEditingChange: (v: boolean) => void;
  onDirtyChange?: (dirty: boolean) => void;  // 草稿相对已保存内容是否改动：供 App 离开编辑态前防丢失守卫
  onRun: () => void;
  onConfirm: () => void;
  onReject: () => void;
  onSave: (c: string) => void;
  onFullscreen: (stageId: string) => void;
  // 反思闭环：改进重跑（依据上一轮反思差分反馈重跑）/ 重新反思（仅重跑反思、不进迭代）
  onReRunFix?: () => void;
  onReReflect?: () => void;
  /** 打开台账面板（台账门禁 / 契约回归拦截时的可点出口；App 持有 ledgerOpen 状态） */
  onOpenLedger?: () => void;
  /** 重新反思进行中（后端等 LLM 冷加载 + 长提示词预填充，可达数分钟）：按钮转 spinner + 禁用 */
  reReflecting?: boolean;
  onConfirmPending?: (text: string, input?: string) => void;
  llm: { provider: string; model: string };
  providers: { name: string; label: string; type?: string; default_model?: string }[];
  modelsByProvider: Record<string, string[]>;
  onLLMChange: (provider: string, model: string) => PlanWriteResult;
  executionMode?: string;   // self（自研）/ shell（执行器）
  shellCli?: string;         // 执行器时借用的外部 CLI（claude / codebuddy / trae / dsh）
  onExecutionModeChange?: (mode: string, cli?: string, clear?: boolean) => PlanWriteResult;
  /** 外部 CLI 执行器清单（含本机安装探测），由 /api/executors 下发 */
  executors?: ExecutorInfo[];
  /** 各执行器的**内建模型**清单（懒加载结果，key = executor id） */
  executorModels?: Record<string, ExecutorModels>;
  /** 懒加载某执行器的内建模型清单（按 id 去重，可重复调用） */
  loadExecutorModels?: (cli: string, refresh?: boolean) => void;
  /** 保存执行器内建模型（native 且未开启网关时使用；空串 = 用 CLI 默认模型） */
  onShellModelChange?: (model: string) => PlanWriteResult;
  /** 「自研」项展示名（后端下发，避免前端重复硬编码文案） */
  selfLabel?: string;
  /** 局部修改验收方案（只传需要改的维度，其余继续向外回落） */
  onReviewerChange?: (patch: {
    execution_mode?: string; shell_cli?: string; provider?: string;
    model?: string; shell_model?: string;
  }) => PlanWriteResult;
  /** 清除本阶段验收方案的全部覆盖，恢复「跟随执行方案」 */
  onReviewerReset?: () => PlanWriteResult;
  onCustomize?: () => void;
  reviewScope?: ReviewScope | null;
  /** 评审范围正在采集（git 采集慢，已拆出主加载链路）：为真时 review 卡片显示"正在采集"而非错误引导 */
  reviewScopeLoading?: boolean;
  /**
   * 一键采纳「评审范围 4 要素」的建议值（代码分支 / 本地代码库地址 / 代码时间范围 /
   * 提交记录匹配关键字）。多系统时每库 4 项，逐项点一遍既慢又容易漏一项就运行不了；
   * 建议值本来就是从绑定与需求名自动解析出来的，采纳即「按解析结果评审」。
   * 要改范围的人仍走逐项确认（时间窗 / 关键字可填自定义值）。
   */
  onConfirmReviewScope?: () => Promise<unknown> | unknown;
  onBindCodebase?: () => void;
  requirementId?: string;
  requirementName?: string;
  currentSystemName?: string | null;
  // 作用域不匹配：当前选中系统下，本阶段产出不归属当前展示阶段（该产出基于其它系统 / 旧数据无归属）→
  // 看板主体清空并提示「基于本系统运行」，而非残留其它系统产出
  scopeMismatch?: boolean;
  gateResult?: GateResult;
  // 需求级文件引用（全阶段共享）与阶段定义列表（用于把上游 stage id 映射为中文名）
  references?: RequirementReference[];
  stages?: StageInfo[];
  /** 已绑定系统清单：>=2 时才提供「并行运行全部系统」（单系统并行没有意义） */
  codebases?: CodebaseBinding[];
  /** 逐系统运行状态（key = codebase_id，空串=无系统），由并行运行的状态轮询填充 */
  systemRuns?: Record<string, SystemRunState>;
  /** 并行运行全部系统（跨系统扇出） */
  onRunAll?: () => void;
  /** 停止全部系统正在运行的执行器（自研路径无长驻子进程，后端会如实返回 0） */
  onCancelAll?: () => void;
  /** 采用了某个历史版本之后（阶段回到 draft）：由 App 重新拉取阶段数据 */
  onDocAdopted?: () => void;
}) {
  // 控制面实例：本机执行入口统一停用（顶部有唯一一条能力提示，这里只做按钮态）。
  const { executionAvailable } = usePlane();
  // 作用域匹配后的实际展示内容：选中具体系统但本阶段产出不归属该系统时，强制视为无内容（清空看板）
  const shownContent = scopeMismatch ? null : content;
  const [val, setVal] = useState(shownContent || "");
  const [fsEdit, setFsEdit] = useState(false);   // 全屏编辑态（建议模式）
  // 「未运行直接确认」二次弹窗（confirm_without_run 阶段，如 build）
  const [extConfirmOpen, setExtConfirmOpen] = useState(false);
  // 「待确认事项未处理完」拦截说明弹窗：按钮不再 disabled（点了毫无反应），
  // 改为可点击 → 说明缺什么、并一键滚到正文「待确认事项」章节定位。
  const [blockedOpen, setBlockedOpen] = useState(false);
  // 卡片根节点：限定 querySelector 在「本卡片」内找待确认章节，避免多阶段同屏时锚错。
  const cardRef = useRef<HTMLDivElement | null>(null);
  // 构建阶段（有变更文件清单时）内容视图切换：默认「变更文件」清单，可切到「构建文档」回看全量产出
  const [buildView, setBuildView] = useState<"changes" | "doc">("changes");
  // 产出历史（版本链）面板：只在用户点「历史版本」时才拉取，不随卡片渲染预取
  const [revisionOpen, setRevisionOpen] = useState(false);

  // 评审发现（静态审查问题清单）：仅在 review 阶段、有产出时加载；逐条采纳修复状态内嵌 items
  const [findings, setFindings] = useState<ReviewFinding[]>([]);
  const [findingsLoading, setFindingsLoading] = useState(false);
  const [findingsMsg, setFindingsMsg] = useState<string>("");
  // 逐条采纳：同一时刻只允许一条发现在修复（fixingId 非空即禁用其它采纳按钮）
  const [fixingId, setFixingId] = useState<string | null>(null);
  // 当前正在修复的发现：流式进度文本 + 是否展开过程 / 结果
  const [fixLog, setFixLog] = useState<string>("");
  const [fixOpen, setFixOpen] = useState(false);
  const [adoptTarget, setAdoptTarget] = useState<ReviewFinding | null>(null);  // 待确认采纳弹窗
  const [adoptBusy, setAdoptBusy] = useState(false);
  // 逐条「保持现状」：标记某发现不改代码（与修复互不冲突，但修复进行中统一禁用）
  const [keepId, setKeepId] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    if (stage.id !== "review" || !shownContent || !requirementId) {
      setFindings([]);
      return;
    }
    (async () => {
      setFindingsLoading(true);
      setFindingsMsg("");
      try {
        const res = await api.getReviewFindings(requirementId);
        if (cancelled) return;
        if (!res.ok) {
          setFindings([]);
          setFindingsMsg(res.message || "暂无评审发现");
        } else {
          setFindings(res.findings);
        }
      } catch (e: any) {
        if (!cancelled) setFindingsMsg(e?.message || "加载评审发现失败");
      } finally {
        if (!cancelled) setFindingsLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [stage.id, content, requirementId]);

  const startAdopt = async (f: ReviewFinding) => {
    if (!requirementId || fixingId) return;
    setAdoptTarget(f);
  };

  const confirmAdopt = async () => {
    const f = adoptTarget;
    if (!f || !requirementId) return;
    setAdoptTarget(null);
    setAdoptBusy(true);
    setFixingId(f.id);
    setFixLog("");
    setFixOpen(true);
    try {
      await api.adoptFinding(requirementId, f.id, (ev: AdoptEvent) => {
        // 终态失败：type=error 或 error 字段任一存在即视为失败（与后端 SSE 契约一致）。
        // 后端错误事件同时带 error（前端主判定）与 text（日志展示），二者取一即可展示。
        if (ev.type === "error" || ev.error) {
          const errMsg = ev.error || ev.text || "采纳修复失败";
          setFixLog((p) => p + `\n❌ ${errMsg}\n`);
          return;
        }
        if (ev.type === "diff" || ev.type === "done" || ev.done) {
          // diff / done 单独落库，不追加到过程日志
          return;
        }
        const t = ev.text ?? ev.content ?? "";
        if (t) setFixLog((p) => p + t);
      });
      // 修复完成：回读最新发现状态（含 diff / scope_ok）
      const res = await api.getReviewFindings(requirementId);
      if (res.ok) setFindings(res.findings);
    } catch (e: any) {
      setFixLog((p) => p + `\n❌ ${e?.message || "采纳修复失败"}\n`);
    } finally {
      setAdoptBusy(false);
      setFixingId(null);
    }
  };

  // 标记单条发现「保持现状」：仅翻转本地状态并落库，不触碰代码库；revert 撤销回待处理
  const startKeep = async (f: ReviewFinding, revert = false) => {
    if (!requirementId || !f.id || keepId) return;
    setKeepId(f.id);
    try {
      const r = await api.keepFinding(requirementId, f.id, revert);
      if (r.ok) {
        setFindings((prev) =>
          prev.map((x) =>
            x.id === f.id
              ? {
                  ...x,
                  fix_status: r.fix_status,
                  fix_at: r.fix_status === "kept" ? new Date().toISOString() : "",
                }
              : x
          )
        );
      }
    } catch (e: any) {
      console.warn("保持现状操作失败:", e?.message || e);
    } finally {
      setKeepId(null);
    }
  };

  // 运行流剥离残留标记后即为「实时产出」文本（思考过程单独折叠展示，见 ThoughtPanel）
  const out = useMemo(() => stripStreamMarkers(streamText), [streamText]);
  // 思考过程：仅本次运行产生（App 按阶段隔离）；有内容时才渲染折叠块
  const thought = streamThought;
  // 实时产出是否已经开始生成：作为运行期「思考中(S0) / 产出中(S1)」状态切换点
  const liveOutputStarted = out.length > 0;

  // 运行控制台自动滚动：默认跟随最新输出；用户上滑查看历史时暂停，回到底部恢复
  const outRef = useRef<HTMLPreElement>(null);
  const [follow, setFollow] = useState(true);
  useEffect(() => { setFollow(true); }, [running, stage.id]);
  useEffect(() => {
    if (!running) return;
    // 产出面板按 follow 跟随（用户上滑查看历史时暂停）
    if (follow && outRef.current) outRef.current.scrollTop = outRef.current.scrollHeight;
  }, [streamText, running, follow]);
  const onConsoleScroll = () => {
    const el = outRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    setFollow(dist < 48);
  };
  const jumpToBottom = () => {
    const el = outRef.current;
    if (el) el.scrollTop = el.scrollHeight;
    setFollow(true);
  };

  // 切换阶段 / 进入编辑时同步当前产出
  useEffect(() => { setVal(shownContent || ""); }, [stage.id, editing, shownContent]);

  // 草稿相对已保存内容是否改动：进入编辑态时 val 被重置为 content（dirty=false），
  // 用户改动后变 true；保存（onSave 会刷新 content 使 val===content）或离开后变回 false。
  // 上报 App 用于「离开编辑态前防丢失守卫」，避免静默丢弃未保存草稿。
  useEffect(() => {
    onDirtyChange?.(val !== (content || ""));
  }, [val, content, onDirtyChange]);

  // 主状态统一走 8 态派生（运行态作为上下文传入），本卡片不再自定义状态文案 / 色档。
  // 下方的 canConfirm / canReject / 门禁判断属于「操作权限」，仍按后端同源的 status + runnable 判定。
  const state = deriveStageState(stage, { runningStageId: running ? stage.id : null });
  // 最近一次运行的留痕（失败 / 中断 / 被拦截 / 降级）：与 8 态主状态**正交**——
  // 失败不改写「未运行 / 草稿待确认 / 已确认」这些产出状态，只叠加一条说明。
  // 没有它，失败只剩 3 秒 toast，事后无从追问「为什么失败 / 试了几次 / 是不是被打断」。
  const runInfo = runNotice(stage.last_run);
  const locked = !stage.runnable && stage.status === "pending";
  // 写码阶段（sdlc.yaml: writes_code）允许「未运行直接确认」（confirm_without_run）：
  // 代码修改可能通过外部工具（自有 Claude Code 会话 / IDE）完成，使用者确认后即解锁下游。
  // 判据用后端下发的 writes_code（stage_writes_code 同口径），不硬编码 stage_id——
  // 自定义写码阶段同样具备变更面板 / 客观验证 / 上游门禁这套能力（红线 3 单一判据源）。
  const writesCode = stage.writes_code === true;
  const isTest = stage.id === "test";
  // 构建阶段：把后端实跑得到的「本地构建/编译验证」整理为客观验证清单，
  // 与 LLM 反思并列展示（让编译不通过这类事实无法被文字描述掩盖）。
  // inconclusive（副本缺依赖「验不了」）不进反思清单——它不是结论，混进去会让
  // 反思把「验不了」当「未通过」处理（红线 6：不编数）。
  const buildObjectiveChecks: ObjectiveCheck[] | undefined =
    writesCode && stage.build_check
      ? stage.build_check.per_repo
          .filter((r) => !r.skipped && !r.inconclusive)
          .map((r) => ({
            label: `本地构建/编译（${r.repo}）`,
            passed: !!r.passed,
            command: r.command,
            detail: r.output_tail || r.error,
          }))
      : undefined;
  // 测试阶段：把后端实跑得到的「自动化测试验证」整理为客观验证清单（与构建同构），
  // 让「测试未通过」这类事实无法被文字描述掩盖；随反思并列展示。
  const testObjectiveChecks: ObjectiveCheck[] | undefined =
    isTest && stage.test_check
      ? stage.test_check.per_repo
          .filter((r) => !r.skipped)
          .map((r) => ({
            label: `自动化测试（${r.repo}）`,
            passed: !!r.passed,
            command: r.command,
            detail: r.output_tail || r.error,
          }))
      : undefined;
  // 当前阶段要喂给反思面板的客观验证清单（build→构建、test→测试；其余阶段无）。
  const objectiveChecks: ObjectiveCheck[] | undefined =
    buildObjectiveChecks || testObjectiveChecks;
  // 非写码阶段的「确认 / 重新确认」必须先「运行 / 重新运行」产生产出后才能用
  // （与后端 confirm_stage 同款门禁：无 draft_content 会抛「尚无 draft 产出，无法确认」）。
  const confirmRequiresRun = !writesCode;
  // 直接确认（不运行）仅 confirm_without_run 的阶段适用（后端 allows_confirm_without_run 同口径）；
  // 其余阶段必须经执行产出 draft 后才能确认 / 重新确认。
  const showDirectConfirm =
    !!stage.confirm_without_run &&
    (stage.status === "pending" || stage.status === "draft");
  // 可确认：本阶段有草稿（draft，普通阶段运行后即可确认）或允许「未运行/已运行直接确认」
  // （confirm_without_run 的 build，pending 未运行或 draft 无需重跑）；运行中不可确认。
  const canConfirm = (stage.status === "draft" || showDirectConfirm) && !running;
  const canReject = (stage.status === "confirmed" || stage.status === "draft") && !running;
  // 确认门单一事实源：三条警告、按钮 title 与主 CTA 权重都从这里派生。
  // 旧实现警告写「请先重新反思再确认」，确认按钮却仍是绿色主按钮且 title 只说
  // 「确认并解锁」，点击后才被后端 409 拦并弹出带责豁免——提示与可行动作互相矛盾。
  // 不禁用按钮：后端才是门禁裁决者，且反思过期存在合法的「带责豁免」路径，
  // 直接禁用会把这条路径堵死；改为降级 CTA 权重 + 明确告知下一步。
  const confirmGate = [
    state.key === "stale" && "产出已标为需重做：建议重新运行并再次确认",
    // 「反思过期」不在此列：卡片上方已有专属黄条 + 重判按钮（同屏只留一条同类提示），
    // 且确认动作本身会先自动重判再裁决，不再是「点下去必被 409 拦」，不该降权主按钮。
    stage.reflection_stalled && "多轮反思未收敛：建议人工核查验收标准或产出",
  ].filter(Boolean) as string[];
  const confirmDegraded = confirmGate.length > 0;
  // 节点门禁结论三态（可见性，不改变按钮禁用）：后端 gate-results 端点已按指纹标 fresh。
  // 只在 scope=confirm 时展示；fresh&&passed 才是「通过」，失配一律「已过期」，无结论不显示。
  // 这样避免「绿灯但点下去被 409 拦」——前端不自行判定可确认性，后端才是裁决者。
  const gateTone: { text: string; tone: "ok" | "warn" | "neutral"; title: string; firstAction?: string } | null = (() => {
    if (!gateResult || gateResult.scope !== "confirm") return null;
    const blockers = gateResult.blockers ?? [];
    if (!gateResult.fresh) {
      return { text: "门禁结论已过期", tone: "neutral",
        title: "节点跑完后产出或台账又变了，请重新运行以刷新门禁结论；确认时服务端会现算判据" };
    }
    if (gateResult.passed) {
      return { text: "节点门禁·通过", tone: "ok",
        title: `执行节点于 ${gateResult.evaluated_at ?? "—"} 判定本阶段门禁全部通过` };
    }
    const names = blockers.map((b) => b.detail || b.code || b.blocked_by || "阻塞").slice(0, 3);
    const action = gateActionHint(blockers);
    // 第一条动作同时落在可见文案上——只放 title 等于「悬停才看得到」，用户常驻看到
    // 「3 项阻塞」却不知道该干什么，正是拦截命中率长期偏低的交互成因。
    return { text: `节点门禁·${blockers.length} 项阻塞`, tone: "warn",
      title: `执行节点判定尚有阻塞：${names.join("、") || "详见门禁结论"}。下一步：${action}`,
      firstAction: action === "详见门禁结论" ? undefined : action.split("；")[0] };
  })();
  // 门禁拦截的「下一步」必须可点：blocked_by → 站内已有出口的路由表。
  // 只有文案没有按钮时，用户看到「去台账面板逐条确认」还得自己找入口——这正是
  // 评审点名的采纳断点（拦截→建议→重跑闭环断在最后一厘米）。出口全部复用既有
  // 状态（台账面板 / 重新反思），不新增第二个事实源。
  const gateActions: { key: string; label: string; run: () => void }[] = (() => {
    if (!gateResult || gateResult.scope !== "confirm" || !gateResult.fresh || gateResult.passed) return [];
    const seen = new Set<string>();
    const out: { key: string; label: string; run: () => void }[] = [];
    for (const b of gateResult.blockers ?? []) {
      const key = b?.blocked_by;
      if (!key || seen.has(key)) continue;
      if ((key === "interaction_ledger" || key === "ledger_provisional"
           || key === "contract_regression") && onOpenLedger) {
        seen.add(key);
        out.push({ key, label: "打开台账面板", run: onOpenLedger });
      } else if (key === "reflection_stale" && onReReflect) {
        seen.add(key);
        out.push({ key, label: "重新反思", run: onReReflect });
      }
    }
    return out;
  })();
  // 上一阶段（上游）仍未确认的待确认事项计数：确认本阶段前的门禁（后端 confirm_stage
  // 同款校验，409 兜底）。按「每阶段只展示自己的待确认 / 已确认事项」原则，这里只把计数
  // 放在「确认」按钮的提示上，不在本阶段卡片罗列他阶段事项——点击「确认」会由 App 指引
  // 并跳转到对应阶段卡片，用户在其自己的事项卡片上逐项确认。
  const upstreamPending = stage.upstream_pending;
  const upstreamPendingTotal = upstreamPending
    ? Object.values(upstreamPending).reduce((n, g) => n + g.items.length, 0)
    : 0;
  // 计数提示只对尚未确认的阶段有意义：已确认阶段「确认」按钮不可用、门禁无从触发。
  const showUpstreamGate = upstreamPendingTotal > 0 && stage.status !== "confirmed";
  // 构建阶段专属门禁：build 的运行 / 重新运行 / 确认 / 重新确认（含「直接确认（不运行）」）
  // 一律依赖上游（设计阶段）已确认——设计确定或重新确定后，构建的四个操作才解锁。
  // gate_missing 即 check_gate 算出的「未确认上游」清单（build 的上游 = design）。
  // 运行 / 重新运行已经 !stage.runnable 覆盖；这里补齐确认 / 重新确认两侧，
  // 且 confirm_without_run 的外部直接确认同样不豁免（未确认设计就确认构建属状态倒挂）。
  const buildUpstreamGate = writesCode && (stage.gate_missing || []).length > 0;
  // review 阶段：「评审范围 4 要素」（代码分支 / 本地代码库地址 / 代码时间范围 /
  // 提交记录匹配关键字，scope_key 非空）虽由代码库绑定自动解析（上游确认后才注入），但其
  // 「确认动作」发生在评审阶段，是评审阶段自己的待确认事项——在标准「待确认 / 已确认
  // 事项」区与其它阶段事项同构展示（建议值可直接采纳、需输入项支持自定义），不单独
  // 用状态卡片呈现。这里仅保留「未全部确认 → 禁止运行」的门禁判定（后端 run_stage
  // 同款门禁，review_scope_unconfirmed 事件兜底）。
  // 有产出即可编辑（草稿 / 已驳回 / 已确认）；已确认阶段编辑保存后会降回草稿并标记下游 stale
  const canEdit = !!shownContent && !running;
  // 所有阶段统一的「待确认门禁」（与后端 get_own_pending / run_stage 同款判定）：
  // 本阶段产出里若存在未确认的待确认事项（- [ ] 决策项），则 运行 / 重新运行 / 确认 /
  // 重新确认 四种操作统一禁用，须先在上方「待确认事项」区逐项确认 / 勾除后才能继续。
  // 首次运行无产出 → 无待确认项 → 自然放行；重新运行 / 确认 / 重新确认在有未确认项时被禁用。
  const ownPendingCount = (stage.pending_items || []).length;
  const ownAllConfirmed = ownPendingCount === 0;
  const opBlocked = !ownAllConfirmed;
  // 评审范围 4 要素（`scope_key` 非空）中尚未确认的项：review 阶段专用的**独立事实源**
  // （由代码库绑定自动解析，不写在阶段产出文档里）。多系统时每库 4 项，逐项点一遍很啰嗦，
  // 漏一项就运行不了——故在门禁提示区旁边给「全部采纳建议值」入口。
  const scopePending = stage.id === "review"
    ? (stage.pending_items || []).filter((it) => !!it.scope_key)
    : [];
  // 一键采纳进行中（避免重复点击发出多个确认请求）
  const [confirmingScope, setConfirmingScope] = useState(false);
  // 是否已有产出（草稿 / 已确认 / 已驳回）：决定显示「运行」还是「重新运行」
  const hasOutput = !!shownContent || (scopeMismatch ? false : (stage.has_draft || stage.status !== "pending"));

  // 并行运行（跨系统扇出）：>=2 个绑定系统才提供入口。逐系统进度由 stageView 统一判定
  //（单系统 / 全部 idle 时不展示那排状态，避免日常运行平白多出一排灰点）。
  const parallelAvailable = (codebases?.length ?? 0) >= 2;
  const parallelChips = useMemo(
    () => parallelSystemChips(codebases, systemRuns),
    [codebases, systemRuns]
  );

  // 徽章展示的模型：优先阶段定制 / 静态默认模型，缺失时回退到当前生效模型（全局默认），
  // 保证每个阶段卡片都看得到「将用哪个模型跑」。
  const shownModel = stage.model || llm.model;
  // 生效执行模式：后端已按 覆盖 > sdlc.yaml > 默认 解析并随 stages 返回；缺失时按 kind 兜底
  const effMode = executionMode || (stage.kind === "claude_code" ? "shell" : "self");
  const effShell = effMode === "shell";
  // 执行器展示名：跟着实际执行器走（原来写死 "Claude CLI"，换成别的执行器后徽标仍显示 Claude）
  const cliLabel =
    (executors || []).find((e) => e.id === (shellCli || "claude"))?.label || "Claude CLI";
  // 执行器后端（claude_cli）的模型清单：执行器模式下模型由其经 LiteLLM 决定，但仍可在卡片选择
  const cliProvider = (providers || []).find((p) => p.type === "claude_cli");
  const cliDefaultModel = cliProvider?.default_model;
  // 执行器(shell)态供应商下拉：仅作「模型筛选器」——执行器实际由 LiteLLM 代理按模型别名路由，
  // 不持久化 provider（模型本身经 onLLMChange("", model) 写入覆盖）。execProvider 为本地态，
  // 初始由当前生效模型反查其所属供应商，找不到则回落到首个非执行器供应商。
  // 反查「模型所属供应商」时必须排除执行器后端(claude_cli)：它只是代理出口，不是「模型供应商」，
  // 且下方下拉选项已过滤掉该类型。若反查到它，select 的 value 会不在任何选项内——
  // 界面显示首个可见项（如 ollama）、实际取值却是 claude_litellm，模型清单也随之错位。
  // （典型触发：执行器模型取别名 chat 时，chat 只登记在 claude_litellm / vllm 下。）
  const initExecProvider = (): string => {
    const m = stage.model || cliDefaultModel;
    if (m) {
      const hit = (providers || []).find(
        (p) => p.type !== "claude_cli" && (modelsByProvider[p.name] || []).includes(m));
      if (hit) return hit.name;
    }
    const first = (providers || []).find((p) => p.type !== "claude_cli");
    return first?.name || "";
  };
  const [execProvider, setExecProvider] = useState<string>(initExecProvider);
  // 供应商目录指纹（异步加载完成后也要重新对齐一次）
  const catalogKey = useMemo(
    () => (providers || []).map((p) => p.name).join(",") + "|" + Object.keys(modelsByProvider || {}).length,
    [providers, modelsByProvider]
  );
  // 只在「后端生效模型 / 供应商目录」变化时对齐下拉。
  // 原实现把 execProvider 放进依赖却在用户本地切换时重跑：本地 setExecProvider 立即
  // 触发 render，此时 stage.model 还是旧值，反查会把下拉拉回旧供应商——请求往返期间
  // 出现「显示 A、生效 B」，甚至先把用户的选择冲掉。用 sync key 把「外部刷新」与
  // 「本地操作」区分开，写入失败时再由 commitPlan 显式回滚本地态。
  const execSyncKeyRef = useRef<string>("");
  useEffect(() => {
    const m = stage.model || cliDefaultModel;
    const key = `${m ?? ""}@@${catalogKey}`;
    if (execSyncKeyRef.current === key) return;
    execSyncKeyRef.current = key;
    if (!m) return;
    if ((modelsByProvider[execProvider] || []).includes(m)) return;
    const hit = (providers || []).find(
      (p) => p.type !== "claude_cli" && (modelsByProvider[p.name] || []).includes(m));
    if (hit) {
      setExecProvider(hit.name);
      return;
    }
    // 反查未命中、且当前 execProvider 指向执行器后端（不可能是下拉可见项）：回落到首个非执行器供应商，
    // 否则 select 会停在「显示 A、取值 B」的错位态。
    const usable = (providers || []).filter((p) => p.type !== "claude_cli");
    if (usable.length && !usable.some((p) => p.name === execProvider)) {
      setExecProvider(usable[0].name);
    }
  }, [stage.model, cliDefaultModel, execProvider, providers, modelsByProvider, catalogKey]);
  // ---- 执行器清单（后端下发，含本机安装探测）----
  // 兜底：接口未返回时至少保留 claude，避免下拉空掉导致无法切换执行方式。
  const cliList: ExecutorInfo[] = (executors && executors.length)
    ? executors
    : [{
        id: "claude", label: "Claude CLI", bins: ["claude"], installed: true,
        install_hint: "", output_mode: "stream-json", supports_tools: true,
        routes_via_proxy: true, env_kind: "anthropic",
      }];
  const execMeta = cliList.find((e) => e.id === (shellCli || "claude"));
  // 走网关时（claude 恒走 / codebuddy·trae·dsh 默认走，仅显式 use_gateway:false 关闭）
  // 模型回到 providers.yaml 那套，与「自研」完全一致 —— 这正是「执行器兼容 forge LLM
  // 配置」的落点。
  // 仅对显式退出网关的 native 执行器才展示 CLI 内建模型下拉：forge 不注入代理、模型在
  // CLI 自身配置里；此时展示 LiteLLM 供应商下拉会误导（CLI 会当未知模型拒绝）。
  const execNative = !!execMeta && !execMeta.routes_via_proxy && !execMeta.gateway_enabled;

  // ---- 验收方案（谁判产出是否达标）：与执行方案完全独立 ----
  const reviewer = stage.reviewer;
  const reviewerOverridden = stage.reviewer_overridden;
  const rvMode = reviewer?.execution_mode || effMode;
  const rvShell = rvMode === "shell";
  const rvMeta = cliList.find((e) => e.id === (reviewer?.shell_cli || "claude"));
  const rvNative = !!rvMeta && !rvMeta.routes_via_proxy && !rvMeta.gateway_enabled;
  const rvModel = reviewer?.model || "";
  // 验收侧供应商下拉为本地态：执行器态下 provider 仅作「模型筛选器」不持久化，
  // 自研态下才会写 reviewer_provider 覆盖。初始值由生效供应商 / 生效模型反查。
  const initRvProvider = (): string => {
    const p = reviewer?.provider;
    if (p && (providers || []).some((x) => x.name === p && x.type !== "claude_cli")) return p;
    if (rvModel) {
      const hit = (providers || []).find(
        (x) => x.type !== "claude_cli" && (modelsByProvider[x.name] || []).includes(rvModel));
      if (hit) return hit.name;
    }
    const first = (providers || []).find((x) => x.type !== "claude_cli");
    return first?.name || "";
  };
  const [rvProvider, setRvProvider] = useState<string>(initRvProvider);
  // 与执行侧同款：只在后端生效验收方案 / 目录变化时对齐，别在用户本地切换时抢跑。
  // 旧 effect 还漏了 rvProvider 依赖：写入失败后本地值停在 B、后端仍是 A，
  // 却没有依赖变化能触发重新对齐，「显示 B、生效 A」就固化了。改为显式 key +
  // 失败回滚双保险，不再依赖依赖数组碰巧变化。
  const rvSyncKeyRef = useRef<string>("");
  useEffect(() => {
    const key = `${reviewer?.provider ?? ""}|${rvModel}@@${catalogKey}`;
    if (rvSyncKeyRef.current === key) return;
    rvSyncKeyRef.current = key;
    const p = reviewer?.provider;
    if (p && (providers || []).some((x) => x.name === p && x.type !== "claude_cli")) {
      if (rvProvider !== p) setRvProvider(p);
      return;
    }
    if (!rvModel) return;
    if ((modelsByProvider[rvProvider] || []).includes(rvModel)) return;
    const hit = (providers || []).find(
      (x) => x.type !== "claude_cli" && (modelsByProvider[x.name] || []).includes(rvModel));
    if (hit) setRvProvider(hit.name);
  }, [reviewer?.provider, rvModel, rvProvider, providers, modelsByProvider, catalogKey]);

  // 该阶段累计 token 消耗（后端按阶段累加；供应商未返回 usage 时为全 0）
  const tokens = stage.token_usage;

  // ---- 模型方案：默认只读摘要 + 同容器向下展开配置 ----
  const planDomId = useId().replace(/:/g, "");
  const planAnchorId = `model-plan-${planDomId}`;
  const planConfigId = `model-plan-config-${planDomId}`;
  const { open: planOpen, setOpen: setPlanOpen, toggle: togglePlan } =
    useModelPlanDisclosure(modelPlanKey(requirementId, stage.id));
  const [planBusy, setPlanBusy] = useState(false);
  const planBusyRef = useRef(false);

  /**
   * 所有 select 的写入都走这里：串行化（in-flight 锁）+ 失败回滚本地筛选态。
   * 返回值 void 表示调用方未接真实后端（只读卡片 / 测试替身），不触发回滚。
   */
  const commitPlan = async (write: (() => PlanWriteResult) | undefined, onFail?: () => void) => {
    if (!write || planBusyRef.current) return;
    planBusyRef.current = true;
    setPlanBusy(true);
    try {
      const ok = await Promise.resolve(write());
      if (ok === false) onFail?.();
    } catch {
      onFail?.();
    } finally {
      planBusyRef.current = false;
      setPlanBusy(false);
    }
  };

  /** 页脚「去修改 ↗」：展开配置区并把它滚进视野 */
  const openModelPlan = () => {
    setPlanOpen(true);
    window.setTimeout(() => {
      document.getElementById(planAnchorId)?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
    }, 0);
  };

  const execModeText = effShell ? cliLabel : "自研";
  const execModelText = effShell
    ? (execNative
        ? (stage.shell_model || execMeta?.default_model || "CLI 默认模型")
        : (stage.model || cliDefaultModel || "—"))
    : (llm.model || stage.model || "—");
  const reviewModeText = rvShell ? (rvMeta?.label || "执行器") : "自研";
  const reviewModelText = rvNative
    ? (reviewer?.shell_model || rvMeta?.default_model || "CLI 默认模型")
    : (rvModel || "跟随执行方案");
  const planExecText = `${execModeText} · ${execModelText}`;
  const planReviewText = `${reviewModeText} · ${reviewModelText}`;

  const doSave = () => { onSave(val); onEditingChange(false); };

  // 主次权重规则（同一时刻只留一个强按钮，避免多个实心按钮抢焦点）：
  //   无产出                  → 「运行」是唯一能推进的动作 → 主按钮
  //   有产出、门禁未降级        → 「确认」是唯一出口（绿色实心）→ 重跑 / 改进重跑退为描边
  //   有产出、门禁已降级        → 该做的是重跑；此时若有「改进重跑」（带反思反馈的定向重跑），
  //                              它比通用重跑更该被优先点 → 它升主按钮，通用重跑退描边
  //   待确认事项未处理          → 谁都推不动 → 全部描边（可点击，点了说明原因）
  const needsRerun = !hasOutput || confirmDegraded;
  const fixVisible = !!onReRunFix && (stage.iteration ?? 0) > 0 && hasOutput && !running && !opBlocked;
  const runVariant: "primary" | "outline" =
    !opBlocked && needsRerun && !fixVisible ? "primary" : "outline";
  const fixVariant: "primary" | "outline" =
    !opBlocked && needsRerun && fixVisible ? "primary" : "outline";

  // 门禁拦截 → 可操作闭环：滚动到本卡片正文的「待确认事项」章节并短暂描边高亮。
  // 待确认项由 PendingItemCard 内联在文档正文里，不是独立面板，所以只能用锚点定位。
  // 高亮用 WAAPI 而不是 classList：这套界面状态更新频繁，React 重渲染会把直接写上的
  // className 覆盖掉，导致「点了但看不出跳哪了」；动画挂在元素自身样式上，不受影响。
  const goToPending = () => {
    setBlockedOpen(false);
    window.setTimeout(() => {
      const host = cardRef.current?.querySelector<HTMLElement>("[data-pending-section]");
      if (!host) return;
      host.scrollIntoView({ behavior: "smooth", block: "center" });
      host.animate(
        [
          // 用主色蓝而不是琥珀：待确认卡片本身已是琥珀边框，同色高亮等于「整块都黄」，
          // 看不出哪里是刚跳过去的。蓝色描边 + 极淡底色与警示层级拉开，1.8s 后自动淡出。
          { outline: "2px solid rgba(37,99,235,0.90)", outlineOffset: "4px", backgroundColor: "rgba(37,99,235,0.06)" },
          { outline: "2px solid rgba(37,99,235,0.90)", outlineOffset: "4px", backgroundColor: "rgba(37,99,235,0.06)", offset: 0.65 },
          { outline: "2px solid rgba(37,99,235,0.00)", outlineOffset: "4px", backgroundColor: "rgba(37,99,235,0.00)" },
        ],
        { duration: 1800, easing: "ease-out" },
      );
    }, 60);
  };

  return (
    // 注意：这里不能用 overflow-hidden。底部操作条要 sticky bottom-0 跟随长文档滚动，
    // 而 overflow:hidden 的祖先会成为 sticky 的包含块（该容器自身不滚动 → sticky 完全失效）。
    // 头部的引用条自带 rounded-t-xl，圆角不会露白。
    <div ref={cardRef} className={cn("rounded-xl border bg-card shadow-card", locked ? "opacity-70 border-border" : "border-border")}>
      {/* 本阶段引用的文档（需求点 2）：调研/各阶段引用需求文档；其余阶段额外引用上游已确认产出；
          需求级文件引用（外部接口 / 三方平台地址 / 参考文件）作为全阶段可引用的资料列出。 */}
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-4 py-1.5 border-b border-border bg-muted/40 text-[11px] rounded-t-xl">
        <span className="font-semibold text-foreground/80 flex items-center gap-1">
          <BookMarked className="h-3.5 w-3.5 text-brand" /> 引用
        </span>
        <span className="text-muted-foreground">需求文档《{requirementName || "—"}》</span>
        {(stage.input_doc_types || []).length > 0 && (
          <span className="text-muted-foreground">
            · 上游：{(stage.input_doc_types || []).map((up) => stageLabel(stages?.find((s) => s.id === up)) || up).join("、")}
          </span>
        )}
        {references && references.length > 0 && (
          <span className="text-muted-foreground" title={references.map((r) => r.name).join("、")}>
            · 参考 {references.length} 项
          </span>
        )}
      </div>
      {/* 卡片头：桌面一行（序号 + 标题 + 右侧徽标），窄屏允许换行。
          窄屏必须换行的原因：右侧徽标（模型 / 状态 / 运行留痕）合计超过 200px，
          单行时把中间的标题列压到 13px 宽，「设计」两个字只能逐字竖排。 */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-4 py-3 border-b border-border">
        <div className="w-7 h-7 shrink-0 rounded-full bg-brand/10 text-brand flex items-center justify-center font-bold text-[13px]">
          {stage.order}
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="font-bold text-[17px] leading-tight tracking-tight text-foreground whitespace-nowrap">{stageLabel(stage)}</div>
            {currentSystemName ? (
              <span
                className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold text-brand bg-brand/10 border border-brand/30 whitespace-nowrap shrink-0"
                title="当前系统：本阶段将仅基于该代码库运行 / 查看，而非跨库合一"
              >
                <FolderGit2 className="h-3 w-3" /> {currentSystemName}
              </span>
            ) : null}
          </div>
          <div className="text-[12px] text-fg-2 truncate">
            执行：{stage.roles.join(" → ")} ｜ 验收：{stage.accept_role}
          </div>
        </div>
        {/* 右侧徽标组：窄屏独占一行（basis-full）并允许自身换行，不再跟标题抢宽度；
            桌面恢复右对齐、单行。 */}
        <div className="flex basis-full flex-wrap items-center gap-2 sm:ml-auto sm:basis-auto">
          {/* 定制 / 默认模型徽章：从右侧「流程进度」移到这里（看板区横向空间充足，
              可完整展示模型名，不再需要截断）。点击「定制」按钮可改提示词 / 模型 / 验收标准。
              执行器(shell) 模式下模型由 CLI 后端决定，徽章改展示「执行器 · CLI 名」。 */}
          {effShell ? (
            <span
              className={cn(
                "inline-flex items-center gap-1 shrink-0 rounded-full px-2 py-0.5 text-[11px] font-bold text-brand bg-brand/10 max-w-[300px] truncate",
                stage.customized && "ring-1 ring-brand/30"
              )}
              title={[
                stage.customized ? "该阶段已定制（执行模式 / 提示词 / 验收标准）" : "该阶段使用默认配置",
                `执行方式：执行器 · ${cliLabel}（模型由 CLI 自身/代理决定）`,
                tokens?.total_tokens
                  ? `累计消耗：${fmtTokens(tokens?.prompt_tokens)} 输入 + ${fmtTokens(tokens?.completion_tokens)} 输出 = ${fmtTokens(tokens?.total_tokens)} tokens`
                  : "累计消耗：暂未统计",
                tokens?.cache_hit_rate
                  ? `prompt cache 命中率：${Math.round(tokens.cache_hit_rate * 100)}%（命中读 ${fmtTokens(tokens.cache_read_tokens)} / 输入 ${fmtTokens(tokens.prompt_tokens)}）`
                  : "prompt cache：供应商未返回缓存字段",
              ].join("\n")}
            >
              <Boxes className="h-3 w-3 shrink-0" />
              <span className="truncate">执行器 · {cliLabel}</span>
            </span>
          ) : shownModel && (
            <span
              className={cn(
                // 已定制仍以 brand 蓝底区分（不再写「已定制」文字），未定制为中性灰
                "inline-flex items-center gap-1 shrink-0 rounded-full px-2 py-0.5 text-[11px] font-bold max-w-[300px] truncate",
                stage.customized ? "text-brand bg-brand/10" : "text-muted-foreground bg-muted"
              )}
              title={[
                stage.customized ? "该阶段已定制（提示词 / 模型 / 验收标准）" : "该阶段使用默认配置",
                `模型：${shownModel}`,
                tokens?.total_tokens
                  ? `累计消耗：${fmtTokens(tokens?.prompt_tokens)} 输入 + ${fmtTokens(tokens?.completion_tokens)} 输出 = ${fmtTokens(tokens?.total_tokens)} tokens`
                  : "累计消耗：供应商未返回 usage，暂未统计",
                tokens?.cache_hit_rate
                  ? `prompt cache 命中率：${Math.round(tokens.cache_hit_rate * 100)}%（命中读 ${fmtTokens(tokens.cache_read_tokens)} / 输入 ${fmtTokens(tokens.prompt_tokens)}）`
                  : "prompt cache：供应商未返回缓存字段",
              ].join("\n")}
            >
              {stage.customized ? <Sparkles className="h-3 w-3 shrink-0" /> : <Cpu className="h-3 w-3 shrink-0" />}
              <span className="truncate">
                {shownModel} · {tokens?.total_tokens ? `${fmtTokens(tokens?.total_tokens)} tokens` : "tokens 未统计"}
                {tokens?.cache_hit_rate ? ` · 缓存命中 ${Math.round(tokens.cache_hit_rate * 100)}%` : ""}
              </span>
            </span>
          )}
          {locked && <Lock className="h-3.5 w-3.5 text-warn" />}
          {/* 状态徽标：8 态主状态唯一来源（含运行态），不再用「进行中」覆盖状态色 */}
          <Badge className={state.badgeCls}>{state.label}</Badge>
          {/* 最近一次运行的失败留痕：与主状态正交（不改写产出状态），常驻到下一次成功运行为止 */}
          {runInfo && (
            <Badge
              className={cn(
                "gap-1",
                runInfo.tone === "bad"
                  ? "bg-bad-soft text-bad-text border border-bad-line/60"
                  : "bg-warn-soft text-warn-text border border-warn-line/60"
              )}
              title={runInfo.tooltip}
            >
              <AlertTriangle className="h-3 w-3" /> {runInfo.label}
            </Badge>
          )}
          {/* 缺章自愈环标记：本阶段已执行过一次自动补章（最多 1 次），确认被拦时不再提示自动补章 */}
          {stage.section_fill_applied && (
            <Badge className="bg-sky-100 text-sky-700 border border-sky-300/60">
              <Wand2 className="h-3 w-3 mr-0.5" /> 已自动补章 1 次
            </Badge>
          )}
        </div>
      </div>

      {/* 产出区（全宽，中间看板直接查看 / 修改，无弹窗）
          验收标准 / 门禁提示已移至右侧「流程进度」面板底部，此处只聚焦产出 */}
      <div className="px-4 py-3 flex flex-col gap-2">
          {/* ---- 拦截摘要区：所有 warn 类提示收敛为**一个**区块，逐条列原因 + 内联动作 ----
              此前留痕条 / stale 条 / 反思过期条 / 反思停滞条 / 待确认条 / 评审范围条各自
              独立成条、视觉权重相同，一次「需重跑」同屏可叠 4-5 条黄条，主次不清。
              现在统一进一个容器（rows 数组驱动），行内保留各自的动作按钮；
              runInfo 的 bad 色在行内保留（严重度仍可见，但不各开一个框）。 */}
          {(() => {
            const rows: { key: string; tone: "bad" | "warn"; node: ReactNode }[] = [];
            // 最近一次运行的留痕（失败 / 中断 / 被拦截 / 降级）：常驻不随 toast 消失。
            if (runInfo) {
              rows.push({ key: "run", tone: runInfo.tone === "bad" ? "bad" : "warn", node: (
                <>
                  <AlertTriangle className={cn("h-4 w-4 shrink-0 mt-0.5", runInfo.tone === "bad" ? "text-bad" : "text-warn")} />
                  <div className="text-[12px] leading-6 text-foreground/90">
                    <span className={cn("font-bold", runInfo.tone === "bad" ? "text-bad-text" : "text-warn-text")}>
                      {runInfo.title}
                    </span>
                    <span className="ml-2 text-muted-foreground">{runInfo.detail}</span>
                  </div>
                  {/* 「产出未生效」必须自带出口：提示指向的问题就在这里解决 */}
                  {runInfo.kind === "conflict" && requirementId && (
                    <Button variant="outline" size="xs" className="ml-auto shrink-0"
                      onClick={() => setRevisionOpen(true)}>
                      查看待决版本
                    </Button>
                  )}
                </>
              )});
            }
            // 需重跑的详细原因（上游 / 需求变更来源）：修饰信息，不改写主状态名。
            if (state.key === "stale") {
              rows.push({ key: "stale", tone: "warn", node: (
                <>
                  <AlertTriangle className="h-4 w-4 text-warn shrink-0 mt-0.5" />
                  <div className="text-[12px] text-foreground/90">
                    {stage.stale_reason ? (
                      <>
                        <span className="font-bold text-warn">产出需重做</span>
                        {stage.stale_reason}
                        {stage.stale_at ? `（变更于 ${fmtDate(stage.stale_at)}）` : ""}
                      </>
                    ) : (
                      <>
                        <span className="font-bold text-warn">上游产出已变更</span>
                        （{stage.stale_from} 于 {fmtDate(stage.stale_at)} 修改）。
                        本阶段产出基于旧输入生成，<span className="font-bold">建议重新运行并再次确认</span>。
                      </>
                    )}
                  </div>
                </>
              )});
            }
            // 反思闭环（F5）：过期 → 带「重新反思」动作；停滞（F6）→ 提示人工介入。
            if (stage.reflection_stale) {
              rows.push({ key: "reflection_stale", tone: "warn", node: (
                <>
                  <AlertTriangle className="h-4 w-4 text-warn shrink-0 mt-0.5" />
                  <div className="flex-1 text-[12px] text-foreground/90">
                    <span className="font-bold text-warn">反思已过期</span>
                    <span className="ml-1">产出或验收标准已变更，既有反思结论不再代表当前判定。点「确定」会先自动重新反思再判定；也可现在重判。</span>
                  </div>
                  {onReReflect && !running && (
                    <Button size="sm" variant="ok" loading={reReflecting}
                      onClick={onReReflect}
                      title={reReflecting
                        ? "反思进行中：本地模型冷加载 + 长提示词预填充，可能耗时数分钟，请稍候"
                        : "仅基于当前产出重新跑一遍验收反思，不重写产出、不进迭代"}>
                      {reReflecting ? "反思中…" : (<><RotateCcw className="h-3.5 w-3.5" /> 重新反思</>)}
                    </Button>
                  )}
                </>
              )});
            }
            if (stage.reflection_stalled) {
              rows.push({ key: "reflection_stalled", tone: "warn", node: (
                <>
                  <AlertTriangle className="h-4 w-4 text-warn shrink-0 mt-0.5" />
                  <div className="text-[12px] text-foreground/90">
                    <span className="font-bold text-warn">多轮未收敛</span>
                    <span className="ml-1">已连续多轮反思仍有未达标项且未下降，建议人工介入核查验收标准或产出，而非继续自动重跑。</span>
                  </div>
                </>
              )});
            }
            // 评审范围不可用（review 阶段）：采集失败 / 未绑定代码库。
            if (stage.id === "review" && !reviewScopeLoading && !(reviewScope && reviewScope.ok)) {
              rows.push({ key: "review_scope", tone: "warn", node: (
                <>
                  <AlertTriangle className="h-4 w-4 text-warn shrink-0 mt-0.5" />
                  <div className="text-[12px] leading-6 text-foreground/90">
                    <span className="font-bold text-warn">
                      {reviewScope ? "评审代码采集失败" : "评审需要先绑定代码库"}
                    </span>
                    {reviewScope?.message
                      ? `：${reviewScope.message}`
                      : "（在「代码库」中绑定本需求的 git 仓库，填写本地路径与分支；评审将自动按整条分支 + 需求名称关键词确定范围）——点「绑定代码库」前往。"}
                  </div>
                </>
              )});
            }
            // 待确认门禁：本阶段尚有未确认事项，四类操作暂不可用。
            if (opBlocked) {
              rows.push({ key: "op_blocked", tone: "warn", node: (
                <>
                  <AlertTriangle className="h-4 w-4 text-warn shrink-0 mt-0.5" />
                  <div className="text-[12px] leading-6 text-foreground/90">
                    <span className="font-bold text-warn">待确认事项未全部确认</span>
                    （尚有 {ownPendingCount} 项）。运行 / 重新运行 / 确认 / 重新确认 暂不可用，
                    请先在下方「待确认事项」区逐项确认 / 勾除后再继续。
                  </div>
                </>
              )});
            }
            if (!rows.length) return null;
            return (
              <div data-testid="gate-summary-block"
                className="rounded-xl border border-warn/40 bg-warn-soft px-3 py-2.5 space-y-2">
                <div className="text-[11px] font-semibold text-warn-text">
                  本阶段需要注意（{rows.length}）
                </div>
                {rows.map((r) => (
                  <div key={r.key} className={cn(
                    "flex items-start gap-2 rounded-lg px-1 py-0.5",
                    r.tone === "bad" && "border-l-2 border-bad pl-2")}>
                    {r.node}
                  </div>
                ))}
              </div>
            );
          })()}


          {/* 运行结束后保留最后一条状态播报作收尾提示（如「已保存为草稿」/ 执行失败），
              避免整段播报刷屏；运行期则在上方展示完整状态条。 */}
          {!running && (streamBanners?.length ?? 0) > 0 && (
            <BannerStrip banners={streamBanners || []} collapsed />
          )}

          {running ? (
            <div className="space-y-2">
              {/* 状态播报：阶段入口 / 执行模式等，独立成条，不占「实时产出」也不触发 S1 切换 */}
              <BannerStrip banners={streamBanners || []} />
              {/* 思考过程（可折叠，实时）：运行期按进度自动让位——
                  S0 实时产出尚未生成（out 为空）时默认展开，把视线引到思考过程；
                  S1 产出开始流式生成后自动收起（仍可点开回看），让实时产出独占主区。
                  仅在确有思考内容时展示，避免无思考模型（如 qwen-plus）空块。 */}
              {thought && <ThoughtPanel thought={thought} running autoOpen={!liveOutputStarted} />}
              {/* 实时产出面板：阶段文档（Markdown 源码）随生成逐步呈现 */}
              <div className="relative">
                <div className="flex items-center gap-1.5 px-3 py-1.5 bg-slate-950 text-[11px] font-semibold text-slate-300 border border-border border-b-0 rounded-t-lg">
                  <Sparkles className="h-3.5 w-3.5 text-brand" /> 实时产出
                  <span className="ml-auto text-[11px] font-normal text-muted-foreground">
                    {liveOutputStarted ? "正在生成文档…" : "等待输出…"}
                  </span>
                </div>
                {liveOutputStarted ? (
                  <pre
                    ref={outRef}
                    onScroll={onConsoleScroll}
                    className="text-[13px] leading-6 font-mono whitespace-pre-wrap text-slate-100 min-h-[240px] max-h-[360px] overflow-auto thin-scroll bg-slate-950 rounded-b-lg p-4 border border-t-0 border-border"
                  >
                    {out}
                    <span className="inline-block w-2 h-4 bg-brand/70 animate-pulse align-middle" />
                  </pre>
                ) : (
                  // S0：实时产出尚未生成，实时面板压缩为单行占位（不占大块黑框），视线落在思考过程上
                  <div className="flex items-center gap-2 text-[12px] text-slate-400 min-h-[44px] bg-slate-950 rounded-b-lg px-4 py-3 border border-t-0 border-border">
                    <span className="inline-block w-2 h-2 rounded-full bg-brand/70 animate-pulse" />
                    {thought ? "模型思考中，产出将在思考完成后开始生成…" : "模型准备中，等待输出…"}
                  </div>
                )}
                {liveOutputStarted && !follow && (
                  <button
                    onClick={jumpToBottom}
                    title="回到最新输出"
                    className="absolute bottom-3 right-3 z-10 flex items-center gap-1 rounded-full bg-brand px-3 py-1 text-[11px] font-medium text-white shadow-lg hover:bg-brand/90"
                  >
                    <ArrowDown className="h-3.5 w-3.5" /> 回到底部
                  </button>
                )}
              </div>
            </div>
          ) : shownContent ? (
            <>
              {/* AI 生成内容标识：强化「AI 原生」心智，统一置于产出区顶部 */}
              <div className="flex items-center gap-1.5 text-[11px] font-semibold text-brand">
                <Sparkles className="h-3.5 w-3.5" /> AI 生成内容
              </div>
              {/* 思考过程回看（本次运行）：阶段结束后保留为折叠块，供对照「文档为何如此写」；
                  区别于运行期随进度自动展开/收起。无思考内容（无 thinking 的模型 / 未跑过）时不渲染。 */}
              {thought && <ThoughtPanel thought={thought} running={false} />}
              {/* 产出署名与版本入口：谁 / 哪台机器 / 哪个模型 / 第几版。
                  元信息不进正文——拼进去会污染 content_hash 与下一次提示词。 */}
              <DocMetaBar
                meta={stage.doc_meta}
                onOpenHistory={requirementId ? () => setRevisionOpen(true) : undefined}
              />
              {writesCode && stage.changed_files ? (
                // 构建阶段（执行器直接改码）有变更文件清单时：默认以「变更文件」清单呈现产出，
                // 与文档类阶段（调研/设计/评审）明显区分；可切到「构建文档」回看全量产出。
                <div className="space-y-2">
                  <div className="inline-flex rounded-lg border border-border bg-muted p-0.5 text-[12px]">
                    <button
                      onClick={() => setBuildView("changes")}
                      className={cn(
                        "px-3 py-1 rounded-md font-medium transition",
                        buildView === "changes" ? "bg-card text-foreground shadow-sm" : "text-muted-foreground hover:text-muted-foreground",
                      )}
                    >变更文件</button>
                    <button
                      onClick={() => setBuildView("doc")}
                      className={cn(
                        "px-3 py-1 rounded-md font-medium transition",
                        buildView === "doc" ? "bg-card text-foreground shadow-sm" : "text-muted-foreground hover:text-muted-foreground",
                      )}
                    >构建文档</button>
                  </div>
                  {buildView === "changes" ? (
                    <div className="rounded-lg p-4 border border-border bg-muted/40">
                      <BuildChangesPanel changedFiles={stage.changed_files} />
                    </div>
                  ) : (
                    <div className="bg-muted/40 rounded-lg p-4 border border-border">
                      <MarkdownView
                        content={shownContent}
                        pendingItems={stage.pending_items}
                        confirmedItems={stage.confirmed_items}
                        onAdoptPending={(t, inp) => onConfirmPending?.(t, inp)}
                        onMermaidSave={(oldBlock, nextChart) => {
                          // 在当前产出里定位替换该围栏块，走既有 handleSave（saveDraft →
                          // 版本链 manual 留痕 / 反思标 stale / 下游标 stale 全部同源生效）。
                          const next = replaceMermaidBlock(shownContent, oldBlock, nextChart);
                          if (next != null) onSave(next);
                        }}
                      />
                    </div>
                  )}
                </div>
              ) : (
                // 产出正文：不再自带 max-h + 内层滚动。
                // 主区已改成「上段单滚动 + 下段日志常驻」的两段式，产出再套一层
                // 560px 高的滚动框就会形成双层滚动——读一半时内外两个滚动条同时
                // 动，阅读位置反复被打断。滚动统一交给主区上段。
                <div className="bg-muted/40 rounded-lg p-4 border border-border">
                  <MarkdownView
                    content={content ?? ""}
                    pendingItems={stage.pending_items}
                    confirmedItems={stage.confirmed_items}
                    onAdoptPending={(t, inp) => onConfirmPending?.(t, inp)}
                    onMermaidSave={(oldBlock, nextChart) => {
                      const next = replaceMermaidBlock(content ?? "", oldBlock, nextChart);
                      if (next != null) onSave(next);
                    }}
                  />
                </div>
              )}
              {/* 构建阶段：本地构建/编译验证的客观结果（实跑得到的硬证据），与反思并列展示 */}
              {writesCode && stage.build_check && <BuildVerifyPanel buildCheck={stage.build_check} />}
              {/* 测试阶段：自动化测试验证的客观结果（实跑得到的硬证据），与反思并列展示 */}
              {isTest && stage.test_check && <TestVerifyPanel testCheck={stage.test_check} />}
              {/* 运行后验收反思：产出是否满足本阶段验收标准的逐条判定（随草稿持久化，
                  每次运行 / 重跑重新生成）。置于正文之后、待确认事项之前，作为产出的质量自检。 */}
              {stage.reflection && (
                <ReflectionPanel
                  reflection={stage.reflection}
                  objectiveChecks={objectiveChecks}
                  onEditModelPlan={openModelPlan}
                />
              )}
              {/* 反思闭环（F6）：收敛进度条——本轮是第几次产出（iteration），并用历史每轮
                  unmet 条数画一条收敛曲线。unmet 单调下降 = 收敛中；两轮不降 = 触发「多轮未收敛」。 */}
              {((stage.iteration ?? 0) > 0 || (stage.reflection_history || []).length > 0) && (
                <ConvergenceBar
                  iteration={stage.iteration ?? 0}
                  history={stage.reflection_history || []}
                  stalled={!!stage.reflection_stalled}
                />
              )}
              {/* 待确认事项 / 已确认事项均已合并进正文「待确认事项 / 已确认事项」章节
                  （由 PendingItemCard 统一渲染，同时支持「采纳建议」与「自主决策填写意见」，
                  且含评审范围 4 要素等不在正文里的独立事实源），此处不再单独渲染卡片区，
                  避免同一批事项重复展示。 */}
              {/* 审查发现（静态审查问题清单）：独立面板，每条带「采纳修复」按钮，逐条、范围受限地改真实代码库 */}
              {stage.id === "review" && (
                <ReviewFindingsPanel
                  findings={findings}
                  loading={findingsLoading}
                  msg={findingsMsg}
                  fixingId={fixingId}
                  fixLog={fixLog}
                  fixOpen={fixOpen}
                  setFixOpen={setFixOpen}
                  onAdopt={startAdopt}
                  onKeep={startKeep}
                  keepId={keepId}
                />
              )}
            </>
          ) : (
            <div className="text-[12px] text-muted-foreground min-h-[200px] flex items-center justify-center border border-dashed border-border rounded-lg px-4 text-center">
              {scopeMismatch ? (
                <>当前系统「{currentSystemName}」暂未基于本系统生成「{stage.label || stage.name}」的产出，请点击下方「运行」基于本系统生成。</>
              ) : stage.confirm_without_run ? (
                "（未运行 — 点下方「运行」由 AI 生成本阶段产出；如已通过外部工具完成，也可直接点「确认」）"
              ) : (
                "（未运行 — 点下方「运行」由 AI 生成本阶段产出）"
              )}
            </div>
          )}

          {/* 模型方案：默认一行只读摘要（谁写 / 谁判 / 会不会自评），展开后仍是
              执行 / 验收两行同构配置。每个 select 都是「选择即写后端」，没有
              保存 / 取消二段式，所以触发按钮只叫「展开配置 / 收起配置」。 */}
          <section id={planAnchorId} className="rounded-lg border border-border bg-card/40">
            <ModelPlanSummary
              configId={planConfigId}
              open={planOpen}
              busy={planBusy}
              onToggle={togglePlan}
              execText={planExecText}
              reviewText={planReviewText}
              hasReviewer={!!reviewer}
              independent={reviewer?.independent}
              sourceLabel={reviewer?.source_label}
            />
            <div id={planConfigId} hidden={!planOpen} className="space-y-1 border-t border-border px-2 py-1.5">
            <ModelPlanRow
              label="执行方案"
              icon={<Sparkles className="h-3 w-3 text-info shrink-0" />}
              tone="exec"
            >
            <select
              value={effShell ? (shellCli || "claude") : "self"}
              disabled={planBusy}
              onChange={(e) => {
                const v = e.target.value;
                const defMode = stage.kind === "claude_code" ? "shell" : "self";
                const defCli = stage.kind === "claude_code" ? "claude" : undefined;
                if (v === "self") {
                  // 切回自研：若该阶段默认就是自研 → 清除覆盖；否则显式写 self
                  void commitPlan(() => onExecutionModeChange?.("self", undefined, defMode === "self"));
                } else {
                  // 切到执行器：若为默认 CLI（Claude 默认阶段）→ 清除覆盖；否则显式写 shell+cli
                  void commitPlan(() => onExecutionModeChange?.("shell", v, defMode === "shell" && v === defCli));
                }
              }}
              className={PLAN_SELECT_CLASS}
              title="切换本阶段执行方式：自研（内置模型调用）或执行器外部 CLI"
            >
              <option value="self">{selfLabel || "自研（内置模型）"}</option>
              {cliList.map((ex) => (
                <option key={ex.id} value={ex.id}>
                  {ex.label}{ex.installed ? "" : "（未安装）"}
                </option>
              ))}
            </select>
            {effShell ? (
              <>
                {execMeta && !execMeta.installed && (
                  <span
                    className="rounded bg-amber-500/10 px-1 py-0.5 text-[11px] font-semibold text-amber-700"
                    title={`未在 PATH 中发现 ${execMeta.bins.join(" / ")}。安装：${execMeta.install_hint}；也可设置环境变量 FORGE_CLI_${execMeta.id.toUpperCase()}_BIN 或在 config/executors.yaml 的 overrides.${execMeta.id}.bin 指定路径`}
                  >
                    ⚠ 未安装
                  </span>
                )}
                {execNative ? (
                  <CliModelSelect
                    cli={shellCli || "claude"}
                    value={stage.shell_model || ""}
                    disabled={planBusy}
                    meta={executorModels?.[shellCli || "claude"]}
                    onLoad={(c) => loadExecutorModels?.(c)}
                    onRefresh={(c) => loadExecutorModels?.(c, true)}
                    onChange={(m) => void commitPlan(() => onShellModelChange?.(m))}
                    ariaLabel={`${execMeta?.label || "执行器"} 模型`}
                  />
                ) : (
                <>
                <span>/</span>
                {/* 执行器态供应商下拉：仅作「模型筛选器」——执行器实际由 LiteLLM 代理按模型别名路由，
                    不持久化 provider（模型本身经 onLLMChange("", model) 写入覆盖）。
                    过滤 claude_cli 类型：执行器后端本身不应作为「模型供应商」出现。 */}
                <select
                  value={execProvider}
                  disabled={planBusy}
                  onChange={(e) => {
                    const np = e.target.value;
                    const old = execProvider;
                    setExecProvider(np);
                    const ms = modelsByProvider[np] || [];
                    void commitPlan(
                      () => onLLMChange("", ms[0] || stage.model || ""),
                      () => setExecProvider(old),
                    );
                  }}
                  className={PLAN_SELECT_CLASS}
                  title="执行器模型所属供应商（用于筛选模型；执行器实际由 LiteLLM 代理按模型别名路由）"
                >
                  {(providers || []).filter((p) => p.type !== "claude_cli").map((p) => (
                    <option key={p.name} value={p.name}>{p.label}</option>
                  ))}
                </select>
                <span>/</span>
                {/* 执行器态模型下拉：严格按 execProvider 过滤（该供应商支持的模型）。
                    若当前已存模型不在该供应商清单内（历史 override 残留），仍保留为可选项防误清空；
                    该供应商无可用模型时禁用并提示。 */}
                {(() => {
                  const shellModels = modelsByProvider[execProvider] || [];
                  const cur = stage.model || cliDefaultModel || "";
                  const modelOutdated = cur && !shellModels.includes(cur);
                  return (
                    <select
                      value={cur}
                      disabled={planBusy || shellModels.length === 0}
                      onChange={(e) => {
                        const m = e.target.value;
                        const old = execProvider;
                        // 选项本已按 execProvider 过滤，选中项通常就属当前供应商；
                        // 仅当它来自「不在该供应商清单」的历史残留项时，才把供应商下拉跟到真正归属方
                        // （同样排除 claude_cli，理由见 execProvider 反查处注释）。
                        if (!(modelsByProvider[execProvider] || []).includes(m)) {
                          const hit = (providers || []).find(
                            (p) => p.type !== "claude_cli" && (modelsByProvider[p.name] || []).includes(m));
                          if (hit) setExecProvider(hit.name);
                        }
                        void commitPlan(() => onLLMChange("", m), () => setExecProvider(old));
                      }}
                      className={PLAN_SELECT_CLASS}
                      title={shellModels.length === 0 ? "该供应商暂无可选模型" : "执行器使用的模型（LiteLLM 别名，由 CLI 后端经代理决定）"}
                    >
                      {shellModels.length === 0 && <option value="">（无可用模型）</option>}
                      {modelOutdated && cur && <option key={cur} value={cur}>{cur}（不在该供应商清单）</option>}
                      {shellModels.map((m) => (
                        <option key={m} value={m}>{m}</option>
                      ))}
                    </select>
                  );
                })()}
                </>
                )}
              </>
            ) : (
              <>
                <span>/</span>
                {/* 自研(self)路径的供应商下拉：排除执行器(claude_cli)类型后端——
                    它仅服务 Claude Code CLI，不应作为自研路径的供应商出现。 */}
                <select
                  value={llm.provider}
                  disabled={planBusy}
                  onChange={(e) => {
                    const np = e.target.value;
                    const ms = modelsByProvider[np] || [];
                    // 切换供应商即把模型吸附到该供应商首个模型，保证「选供应商后只能选其模型」
                    void commitPlan(() => onLLMChange(np, ms[0] || llm.model));
                  }}
                  className={PLAN_SELECT_CLASS}
                  title="本阶段 LLM 供应商（执行器后端不在此列）"
                >
                  {(providers || []).filter((p) => p.type !== "claude_cli").map((p) => (
                    <option key={p.name} value={p.name}>{p.label}</option>
                  ))}
                </select>
                <span>/</span>
                {/* 模型下拉：严格按已选供应商过滤（modelsByProvider[provider]）。
                    未选有效供应商 / 该供应商无可用模型时禁用并提示，落实「先选供应商再选模型」。
                    若已存模型不在当前清单内（如历史 override 残留），仍保留为可选项防止误清空。 */}
                {(() => {
                  const selfModels = modelsByProvider[llm.provider] || [];
                  const providerValid = (providers || []).some((p) => p.name === llm.provider && p.type !== "claude_cli");
                  const modelOutdated = llm.model && !selfModels.includes(llm.model);
                  return (
                    <select
                      value={llm.model}
                      disabled={planBusy || !providerValid || selfModels.length === 0}
                      onChange={(e) => void commitPlan(() => onLLMChange(llm.provider, e.target.value))}
                      className={PLAN_SELECT_CLASS}
                      title={
                        !providerValid
                          ? "请先选择供应商"
                          : selfModels.length === 0
                            ? "该供应商暂无可选模型（请到 LLM 配置补充）"
                            : "本阶段模型（仅列当前供应商支持模型）"
                      }
                    >
                      {selfModels.length === 0 && (
                        <option value="">（无可用模型）</option>
                      )}
                      {modelOutdated && llm.model && (
                        <option key={llm.model} value={llm.model}>{llm.model}（不在该供应商清单）</option>
                      )}
                      {selfModels.map((m) => (
                        <option key={m} value={m}>{m}</option>
                      ))}
                    </select>
                  );
                })()}
              </>
            )}
            </ModelPlanRow>

            {/* 验收方案行：谁判本阶段产出是否达标。
                「自研 / 执行器」与执行行语义一致；供应商 / 模型独立于执行方案（后端按
                需求覆盖 > 阶段定义 > 全局策略 > 跟随执行方案 逐字段解析）。 */}
            <ModelPlanRow
              label="验收方案"
              icon={<Scale className="h-3 w-3 text-emerald-600 shrink-0" />}
              tone="review"
              trailing={
                <>
                  {/* 警示色只放配置区：这里才是用户当下能改的地方；摘要条与反思页脚
                      分别是「预测」和「既成事实」，用中性色，不做成可撤销的告警。 */}
                  {reviewer?.independent === false && (
                    <span
                      className="rounded bg-amber-500/10 px-1 py-0.5 text-[11px] font-semibold text-amber-700 dark:text-amber-300"
                      title="当前验收与执行共用同一模型，结论可能存在自评偏差；换一个模型做验收更可信"
                    >
                      ⚠ 建议换验收模型
                    </span>
                  )}
                  {reviewerOverridden && (
                    <button
                      type="button"
                      disabled={planBusy}
                      onClick={() => void commitPlan(() => onReviewerReset?.())}
                      className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[11px] text-emerald-700 hover:bg-emerald-500/10 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-info"
                      title="清除本阶段验收方案的定制，恢复为「跟随执行方案」"
                    >
                      <RotateCcw className="h-2.5 w-2.5" /> 跟随执行
                    </button>
                  )}
                  <span
                    className={cn(
                      "rounded px-1 py-0.5 text-[11px]",
                      reviewer?.independent
                        ? "bg-emerald-500/10 text-emerald-700"
                        : "bg-muted text-fg-2 ring-1 ring-border"
                    )}
                    title={
                      reviewer?.independent
                        ? "裁判模型与执行模型不同源（判定更可信）"
                        : "按当前配置，下一轮验收将与生成共用同一模型，可能存在自评偏差"
                    }
                  >
                    {reviewer?.source_label || "跟随执行方案"}
                    {reviewer?.independent ? " · 独立裁判" : " · 将同模型自评"}
                  </span>
                </>
              }
            >
            <select
              value={rvShell ? (reviewer?.shell_cli || "claude") : "self"}
              disabled={planBusy}
              onChange={(e) => {
                const v = e.target.value;
                if (v === "self") void commitPlan(() => onReviewerChange?.({ execution_mode: "self" }));
                else void commitPlan(() => onReviewerChange?.({ execution_mode: "shell", shell_cli: v }));
              }}
              className={PLAN_SELECT_CLASS}
              title="验收执行器：自研（内置模型调用）或外部 CLI。验收只做判定、不需要工具，自研通常更快更省"
            >
              <option value="self">{selfLabel || "自研（内置模型）"}</option>
              {cliList.map((ex) => (
                <option key={ex.id} value={ex.id}>
                  {ex.label}{ex.installed ? "" : "（未安装）"}
                </option>
              ))}
            </select>
            {rvMeta && !rvMeta.installed && (
              <span
                className="rounded bg-amber-500/10 px-1 py-0.5 text-[11px] font-semibold text-amber-700"
                title={`未在 PATH 中发现 ${rvMeta.bins.join(" / ")}。安装：${rvMeta.install_hint}；也可设置环境变量 FORGE_CLI_${rvMeta.id.toUpperCase()}_BIN 或在 config/executors.yaml 的 overrides.${rvMeta.id}.bin 指定路径`}
              >
                ⚠ 未安装
              </span>
            )}
            {rvNative ? (
              <CliModelSelect
                cli={reviewer?.shell_cli || "claude"}
                value={reviewer?.shell_model || ""}
                disabled={planBusy}
                meta={executorModels?.[reviewer?.shell_cli || "claude"]}
                onLoad={(c) => loadExecutorModels?.(c)}
                onRefresh={(c) => loadExecutorModels?.(c, true)}
                onChange={(m) => void commitPlan(() => onReviewerChange?.({ shell_model: m }))}
                ariaLabel={`${rvMeta?.label || "验收执行器"} 模型`}
              />
            ) : (
            <>
            <span>/</span>
            <select
              value={rvProvider}
              disabled={planBusy}
              onChange={(e) => {
                const np = e.target.value;
                const old = rvProvider;
                setRvProvider(np);
                const ms = modelsByProvider[np] || [];
                void commitPlan(
                  () => onReviewerChange?.({ provider: np, model: ms[0] || rvModel }),
                  () => setRvProvider(old),
                );
              }}
              className={PLAN_SELECT_CLASS}
              title="验收模型所属供应商（执行器后端不在此列）"
            >
              {(providers || []).filter((p) => p.type !== "claude_cli").map((p) => (
                <option key={p.name} value={p.name}>{p.label}</option>
              ))}
            </select>
            <span>/</span>
            {(() => {
              const rvModels = modelsByProvider[rvProvider] || [];
              const outdated = rvModel && !rvModels.includes(rvModel);
              return (
                <select
                  value={rvModel}
                  disabled={planBusy || rvModels.length === 0}
                  onChange={(e) => void commitPlan(() => onReviewerChange?.({ model: e.target.value }))}
                  className={PLAN_SELECT_CLASS}
                  title={
                    rvModels.length === 0
                      ? "该供应商暂无可选模型（请到 LLM 配置补充）"
                      : "验收使用的模型（建议与执行方案不同，避免同模型自评）"
                  }
                >
                  {rvModels.length === 0 && <option value="">（无可用模型）</option>}
                  {outdated && rvModel && (
                    <option key={rvModel} value={rvModel}>{rvModel}（不在该供应商清单）</option>
                  )}
                  {rvModels.map((m) => (
                    <option key={m} value={m}>{m}</option>
                  ))}
                </select>
              );
            })()}
            </>
            )}
            </ModelPlanRow>
            <p className="px-1 text-[11px] leading-5 text-fg-3">
              选择后立即写入本需求的阶段覆盖，无需保存；改动影响下一次运行 / 重新反思，不会改写已生成的结论。
            </p>
            </div>
          </section>

          {/* review 阶段：未绑定可用代码库 / 采集失败时引导去绑定（绑定后范围自动解析）；
              评审范围 4 要素会在上方标准「待确认 / 已确认事项」区随确认进度自动出现。

              评审范围要跑 git 采集（本机 200~500ms），已从主链路拆成并行加载：采集期间
              reviewScope 还是 null，若直接按 null 判定就会先闪一句「评审需要先绑定代码库」
              再被真实结果替换 —— 所以先给一条中性的"正在采集"，采集完再分对错。 */}
          {stage.id === "review" && reviewScopeLoading && !(reviewScope && reviewScope.ok) && (
            <div className="flex items-center gap-2 rounded-lg border border-border bg-muted/50 px-3 py-2">
              <Loader2 className="h-4 w-4 shrink-0 animate-spin text-muted-foreground" />
              <div className="text-[12px] leading-6 text-muted-foreground">
                正在采集评审范围（解析代码库分支、时间窗与提交关键字）…
              </div>
            </div>
          )}
          {/* 评审范围不可用提示已并入顶部「拦截摘要区」（见上方 rows），此处不再单独成条 */}

          {/* review 阶段：评审范围 4 要素待确认时给「全部采纳建议值」。
              这几项不写在产出文档里（独立事实源），逐项确认入口在下方正文里，但多系统时
              有 8 项、且一旦漏一项「运行」就一直不可用——建议值本来是由绑定与需求名自动
              解析出来的，采纳即「按解析结果评审」，需要改时间窗 / 关键字的人仍可逐项确认。 */}
          {scopePending.length > 0 && onConfirmReviewScope && (
            <div className="flex items-start gap-2 rounded-lg border border-brand/30 bg-brand/5 px-3 py-2">
              <Scale className="h-4 w-4 text-brand shrink-0 mt-0.5" />
              <div className="min-w-0 flex-1 text-[12px] leading-6 text-foreground/90">
                <span className="font-bold text-brand">评审范围待确认</span>
                （{scopePending.length} 项：{scopePending.slice(0, 4).map((it) => it.text).join("、")}
                {scopePending.length > 4 ? "…" : ""}）
                ——采纳建议值即按自动解析的分支 / 本地路径 / 时间窗 / 关键词评审；
                要改时间窗或关键字，请在下方「待确认事项」区逐项确认时填写。
              </div>
              <Button
                size="sm"
                variant="primary"
                disabled={confirmingScope || running}
                onClick={async () => {
                  setConfirmingScope(true);
                  try { await onConfirmReviewScope(); } finally { setConfirmingScope(false); }
                }}
                title="把 4 项评审范围按建议值一次性确认（可逐项重新确认 / 撤销）"
                className="shrink-0"
              >
                {confirmingScope
                  ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  : <Check className="h-3.5 w-3.5" />}
                全部采纳建议值
              </Button>
            </div>
          )}

          {/* 待确认门禁提示已并入顶部「拦截摘要区」，此处不再单独成条 */}

          {/* 并行运行逐系统状态：实时正文只跟随「当前系统」（多条流合并会把正文拼成乱序），
              这里补的是全局进度——哪个系统跑完了、哪个被上游门禁拦下，一眼可见。 */}
          {parallelChips.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 mb-2">
              <span className="text-[11px] font-semibold text-fg-2">并行进度</span>
              {parallelChips.map((c) => {
                const st = c.status;
                const sr = systemRuns?.[c.id];
                return (
                  <span
                    key={c.id}
                    title={sr?.error
                      || (st === "blocked" ? "上游阶段未确认，该系统的本阶段未启动" : `${c.name}：${c.label}`)}
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] border whitespace-nowrap",
                      st === "running" && "border-brand/40 bg-brand/10 text-brand",
                      st === "done" && "border-emerald-300 bg-emerald-50 text-emerald-700",
                      st === "error" && "border-red-300 bg-red-50 text-red-700",
                      st === "blocked" && "border-amber-300 bg-amber-50 text-amber-700",
                      st === "idle" && "border-border bg-muted text-fg-2",
                    )}
                  >
                    {st === "running" && <Loader2 className="h-2.5 w-2.5 animate-spin" />}
                    {st === "done" && <Check className="h-2.5 w-2.5" />}
                    {st === "error" && <AlertTriangle className="h-2.5 w-2.5" />}
                    {st === "blocked" && <Lock className="h-2.5 w-2.5" />}
                    <span className="font-semibold">{c.name}</span>
                    <span className="opacity-80">{c.label}</span>
                  </span>
                );
              })}
              {/* 并行时同时有多个执行器在跑：单系统的「停止」不够用，给一次全停的入口。
                  自研路径没有可独立终止的子进程，后端返回 0 时会如实提示。 */}
              {onCancelAll && parallelChips.some((c) => c.status === "running") && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={onCancelAll}
                  disabled={!executionAvailable}
                  title="停止所有系统正在运行的执行器子进程（自研路径需等本轮结束）"
                >
                  停止全部
                </Button>
              )}
            </div>
          )}

          {/* 底部操作条 sticky：阶段卡片实测常超 1500px（长正文 + 逐条待确认自带的输入框），
              普通 div 沉在底部，等于「读到一半想运行 / 确认却够不到」。贴上滚动容器底边后
              滚动全程可用；负外边距抵消内容区 padding，右侧圆角对齐卡片。
              注意父级不能有 overflow-hidden，否则 sticky 会失效（见卡片根节点注释）。 */}
          <div className="sticky bottom-0 z-10 -mx-4 -mb-3 mt-2 flex flex-nowrap items-center gap-2 overflow-x-auto rounded-b-xl border-t border-border bg-card px-4 py-3 sm:flex-wrap sm:overflow-x-visible [&>button]:shrink-0">
            {/* 运行 / 重新运行：按是否已有产出切换；所有阶段统一受「本阶段待确认事项是否全部确认」门禁 */}
            {!hasOutput ? (
              <Button
                size="sm"
                variant={runVariant}
                onClick={opBlocked ? () => setBlockedOpen(true) : onRun}
                disabled={!stage.runnable || running || !executionAvailable}
                title={opBlocked
                  ? `尚有 ${ownPendingCount} 项待确认事项未确认，点击查看原因并定位`
                  : !stage.runnable
                    ? "上游阶段尚未确认：请先确认上游阶段，再运行本阶段"
                    : undefined}
              >
                {running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                {running ? "生成中" : "运行"}
              </Button>
            ) : (
              <Button
                size="sm"
                variant={runVariant}
                onClick={opBlocked ? () => setBlockedOpen(true) : onRun}
                disabled={!stage.runnable || running || !executionAvailable}
                title={opBlocked
                  ? `尚有 ${ownPendingCount} 项待确认事项未确认，点击查看原因并定位`
                  : !stage.runnable
                    ? "上游阶段尚未确认：请先确认上游阶段，再重新运行本阶段"
                    : "重新运行本阶段产出"}
              >
                {running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                {running ? "生成中" : "重新运行"}
              </Button>
            )}

            {/* 并行运行：一次在所有已绑定系统上跑同一阶段。各系统产出与门禁独立判定，
                实时正文只跟随「当前系统」（多条流合并会串稿），其余系统看上方并行进度。
                单系统时不展示——与左侧「运行」完全等价，多一个按钮只会造成选择困难。 */}
            {parallelAvailable && onRunAll && (
              <Button
                size="sm"
                variant="outline"
                onClick={opBlocked ? () => setBlockedOpen(true) : onRunAll}
                disabled={!stage.runnable || running || !executionAvailable}
                title={opBlocked
                  ? `尚有 ${ownPendingCount} 项待确认事项未确认，点击查看原因并定位`
                  : !stage.runnable
                    ? "上游阶段尚未确认：请先确认上游阶段，再并行运行本阶段"
                    : `在全部 ${codebases?.length} 个已绑定系统上并行运行本阶段`}
              >
                <Boxes className="h-3.5 w-3.5" />
                {/* 窄屏只留「并行（N）」：全称 173px，会把「确认」挤出首屏，用户得横滑才看得到 */}
                <span className="hidden sm:inline">并行运行全部系统</span>
                <span className="sm:hidden">并行</span>
                （{codebases?.length ?? 0}）
              </Button>
            )}

            {/* 反思闭环（F2/F7）：改进重跑——将上一轮反思的未达标项作为差分反馈注入本轮运行，
                并递增 iteration。仅在已产过至少一次（iteration>0）且非运行态时显示；与「重新运行」
                的区别：会带上「上一轮为何没过」的改进指令，而非从零重跑。 */}
            {onReRunFix && (stage.iteration ?? 0) > 0 && hasOutput && !running && !opBlocked && (
              <Button
                size="sm"
                variant={fixVariant}
                onClick={onReRunFix}
                title="依据上一轮验收反思（未达标项 + 改进建议）做一次针对性改进重跑，并递增迭代序号"
              >
                <Sparkles className="h-3.5 w-3.5" /> 改进重跑
              </Button>
            )}

            {/* 节点门禁结论三态：只做可见性提示，不改变确认按钮的禁用逻辑（后端才是裁决者）。
                无结论不显示；fresh&&passed=通过，fresh&&阻塞=有阻塞，失配=已过期。 */}
            {gateTone && (
              <span className="inline-flex flex-wrap items-center gap-1.5">
                <Badge tone={gateTone.tone} title={gateTone.title}>
                  {gateTone.tone === "ok" ? "✓ " : gateTone.tone === "warn" ? "⚠ " : "○ "}{gateTone.text}
                </Badge>
                {gateTone.firstAction && (
                  <span className="text-[11px] text-fg-3" title={gateTone.title}>
                    下一步：{gateTone.firstAction}
                  </span>
                )}
                {/* 拦截出口按钮：文案说「去哪」，按钮直接带你去（同屏只出一种出口，避免按钮堆叠） */}
                {gateActions.slice(0, 1).map((a) => (
                  <Button key={a.key} size="sm" variant="outline"
                    onClick={a.run} title={`前往处理：${gateTone.firstAction || a.label}`}>
                    {a.label}
                  </Button>
                ))}
              </span>
            )}

            {/* 确认 / 重新确认：按当前是否已确认为切换；所有阶段统一受「本阶段待确认事项是否全部确认」门禁；
                非 build 阶段另受「确认/重新确认需发生在执行或重新执行之后」门禁（确认无产出前禁用） */}
            {stage.status !== "confirmed" ? (
              <Button
                size="sm"
                variant={confirmDegraded || opBlocked ? "outline" : "ok"}
                onClick={() => {
                  // 待确认事项未处理完：不再「点不动」，改为弹说明 + 一键定位
                  if (opBlocked) { setBlockedOpen(true); return; }
                  if (showDirectConfirm) { setExtConfirmOpen(true); return; }
                  onConfirm();
                }}
                disabled={running || showUpstreamGate || buildUpstreamGate || (!opBlocked && (!canConfirm || (confirmRequiresRun && !hasOutput)))}
                title={buildUpstreamGate
                  ? "需先确认上游阶段（设计阶段）：设计确定或重新确定后，才能确认构建阶段"
                  : confirmRequiresRun && !hasOutput
                    ? "请先「运行」或「重新运行」本阶段产出，再确认"
                    : opBlocked
                      ? `尚有 ${ownPendingCount} 项待确认事项未确认，点击查看原因并定位`
                      : showUpstreamGate
                        ? `上一阶段尚有 ${upstreamPendingTotal} 项待确认事项，需全部确认后才能确认本阶段`
                        : confirmDegraded
                          ? confirmGate.join("；")
                          : showDirectConfirm
                            ? "本阶段可不经运行直接确认（外部工具已完成，或无需重跑）"
                            : "确认本阶段产出并解锁下一阶段"}
              >
                <Check className="h-3.5 w-3.5" /> {showDirectConfirm ? "直接确认（不运行）" : "确认"}
              </Button>
            ) : (
              <Button
                size="sm"
                variant={confirmDegraded || opBlocked ? "outline" : "ok"}
                onClick={() => { if (opBlocked) { setBlockedOpen(true); return; } onConfirm(); }}
                disabled={running || showUpstreamGate || buildUpstreamGate || (!opBlocked && (confirmRequiresRun && !hasOutput))}
                title={buildUpstreamGate
                  ? "需先确认上游阶段（设计阶段）：设计确定或重新确定后，才能重新确认构建阶段"
                  : confirmRequiresRun && !hasOutput
                    ? "请先「运行」或「重新运行」本阶段产出，再重新确认"
                    : opBlocked
                      ? `尚有 ${ownPendingCount} 项待确认事项未确认，点击查看原因并定位`
                      : showUpstreamGate
                        ? `上一阶段尚有 ${upstreamPendingTotal} 项待确认事项，需全部确认后才能重新确认本阶段`
                        : confirmDegraded
                          ? confirmGate.join("；")
                          : "重新确认本阶段（已确认状态下再次确认）"}
              >
                <RotateCcw className="h-3.5 w-3.5" /> 重新确认
              </Button>
            )}

            {/* 主操作（运行 / 并行 / 确认）与工具操作（定制 / 驳回 / 编辑 / 全屏 / 下载）分组：
                仅加一条 1px 分隔线表达层级，不隐藏任何按钮、不改变可达性。 */}
            <span aria-hidden="true" className="mx-0.5 h-5 w-px shrink-0 bg-border" />
            {onCustomize && (
              <Button size="sm" variant="ghost" onClick={onCustomize} title="定制本阶段：提示词 / 模型 / 验收标准（按需求生效）">
                <Settings2 className="h-3.5 w-3.5" /> 定制
              </Button>
            )}
            {stage.id === "review" && onBindCodebase && (
              <Button size="sm" variant="ghost" onClick={onBindCodebase}
                      title="去关联代码库：绑定 git 仓库（含本地路径与分支），评审范围据此自动确定">
                <FolderGit2 className="h-3.5 w-3.5" /> 绑定代码库
              </Button>
            )}
            <Button size="sm" variant="ghost" onClick={onReject} disabled={!canReject} className="text-bad">
              <RotateCcw className="h-3.5 w-3.5" /> 驳回
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setFsEdit(true)} disabled={!canEdit}>
              <Pencil className="h-3.5 w-3.5" /> 编辑
            </Button>
            {shownContent && !editing && (
              <>
                <Button size="sm" variant="ghost" onClick={() => onFullscreen(stage.id)}>
                  <Maximize2 className="h-3.5 w-3.5" /> 全屏
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => downloadMarkdown(shownContent, buildStageDocName(requirementName, stageLabel(stage), `V1.${stage.minor_version ?? 0}`, currentSystemName))}
                  title="下载本阶段产出（Markdown 文件，文件名含代码库 / 需求 / 阶段前缀）"
                >
                  <Download className="h-3.5 w-3.5" /> 下载
                </Button>
              </>
            )}
          </div>
      </div>

      {/* 全屏编辑：点编辑直接全屏大视野编辑阶段产出，保存即回写看板 */}
      {(fsEdit || editing) && (
        <StageFullscreenEditDialog
          title={`全屏编辑 · ${stage.label || stage.name}`}
          val={val}
          onValChange={setVal}
          onSave={() => { setFsEdit(false); doSave(); }}
          onClose={() => { setFsEdit(false); if (editing) onEditingChange(false); }}
        />
      )}

      {/* 待确认事项未处理完 → 点按钮不再「毫无反应」。门禁是这套工作台的核心差异化，
          拦截必须伴随可执行建议（说清缺哪几项、谁才能拍板、下一步点哪里）。 */}
      <StagePendingBlockedDialog
        open={blockedOpen}
        onClose={() => setBlockedOpen(false)}
        ownPendingCount={ownPendingCount}
        goToPending={goToPending}
        stage={stage}
      />

      {/* 「直接确认（不运行）」二次确认（confirm_without_run 阶段，如 build） */}
      <StageExtConfirmDialog
        open={extConfirmOpen}
        onClose={() => setExtConfirmOpen(false)}
        stage={stage}
        onConfirm={() => { setExtConfirmOpen(false); onConfirm(); }}
      />

      {/* 采纳修复确认：明确「将严格按建议在真实代码库修改本项文件」，再执行 */}
      <StageAdoptConfirmDialog
        open={!!adoptTarget}
        onClose={() => !adoptBusy && setAdoptTarget(null)}
        adoptBusy={adoptBusy}
        adoptTarget={adoptTarget}
        confirmAdopt={confirmAdopt}
      />

      {/* 产出历史（不可变版本链）：查看 / 采用 / 导出。采用后由 App 刷新阶段数据——
          草稿指针变了，不刷新会让用户继续看着旧正文。 */}
      {requirementId && (
        <RevisionPanel
          open={revisionOpen}
          onClose={() => setRevisionOpen(false)}
          requirementId={requirementId}
          stageId={stage.id}
          stageLabel={stage.label || stage.name}
          codebaseId={stage.codebase_id || null}
          onAdopted={onDocAdopted}
        />
      )}
    </div>
  );
}
