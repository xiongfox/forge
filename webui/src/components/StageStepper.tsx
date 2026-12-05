import { useState } from "react";
import { Check, Flag, AlertTriangle, ChevronRight, ChevronDown, ListChecks, FileText, Download, LayoutList, Workflow } from "lucide-react";
import { cn, fmtDate, downloadMarkdown, buildStageDocName } from "../lib/utils";
import { stageLabel } from "../lib/stageView";
import { deriveStageState, stageProgress, stageStateTooltip, type StageState } from "../lib/stageState";
import { runNotice } from "../lib/runStatus";
import { Badge } from "./ui";
import { StageCanvas } from "./StageCanvas";
import type { StageInfo } from "../lib/api";

// 当前环节（导航语义）的蓝色高亮：只叠加在「待运行 / 待确认 / 待上游」上。
// 需重跑 / 已驳回 / 已停用 / 运行中 / 已确认 一律保持各自状态色，避免导航态把状态色盖掉
// （旧实现里 stale 虽显示「需重跑」，节点却仍按 isConfirmed 画绿、连接线也画绿）。
const CURRENT_NODE = "bg-brand text-brand-foreground border-brand current-node-ring animate-[breathe_2s_ease-in-out_infinite]";

// 右栏两档宽度：列表是紧凑竖排步进器（212px）；画布要放得下拓扑图，
// 212px 缩到能看懂的字号已经不现实，所以切到画布时把这一栏加宽。
const WIDTH_LIST = "w-[212px]";
const WIDTH_CANVAS = "w-[360px]";

// 看板右侧「流程进度」：紧凑纵向步骤条；专注模式下由 App 直接隐藏（不渲染）。
// 结构自上而下：进度头 → 当前环节验收标准（可折叠）→ 阶段节点列表（状态卡片）。
// 每个阶段卡片下方、两节点之间直接内嵌该阶段的「文档」链接（点击全屏查看）。
//
// 状态口径：全部走 lib/stageState.ts 的 8 态派生，不在本组件内自行组合
// status / stale / runnable / running；SHORT_LABEL 与 STATUS_META 已移除。
export function StageStepper({
  stages, currentId, viewingId, activeStage, onSwitch, onViewDoc,
  outputs = {}, requirementName, codebaseName, runningStageId = null, runningStageIds,
}: {
  stages: StageInfo[];
  currentId: string | null;     // 流程当前所处环节（第一个未完成阶段）
  viewingId: string | null;     // 中间看板正在展示的环节
  activeStage: StageInfo | null; // 当前查看的阶段（其验收标准展示在节点列表上方）
  onSwitch: (id: string) => void;
  onViewDoc?: (id: string) => void;  // 点击「阶段文档」项 → 查看该阶段产出
  outputs?: Record<string, string | null>;  // 各阶段产出（doc_type 内容），用于流程进度中罗列
  requirementName?: string;     // 需求标题，作为阶段文档下载文件名前缀
  codebaseName?: string | null; // 当前选中的代码库名称（胶囊系统条），作为文件名最前缀
  runningStageId?: string | null; // SSE 正在运行的阶段（单阶段兼容口径）
  runningStageIds?: readonly string[]; // 并行运行时全部在跑阶段
}) {
  // 验收标准默认折叠为一行，避免占用节点列表空间
  const [showAcceptance, setShowAcceptance] = useState(false);
  // 视图切换：列表（读单点状态）/ 画布（读依赖结构与回流关系）
  const [view, setView] = useState<"list" | "canvas">("list");

  const ctx = { runningStageId, runningStageIds };
  const stateOf = (s: StageInfo): StageState => deriveStageState(s, ctx);
  // 阶段级聚合：只有「已确认」计入 n/total，需重跑 / 驳回 / 待确认都不算完成
  const { confirmed, pct } = stageProgress(stages, ctx);
  const staleCount = stages.filter((s) => stateOf(s).key === "stale").length;
  // 运行失败 / 中断 / 被拦截的阶段数：与 stale 正交（前者是运行结论，后者是产出需重做）。
  // 面板头给出总量，节点下方给出单条原因——窄栏放不下的完整信息进 tooltip。
  const failedCount = stages.filter((s) => runNotice(s.last_run)).length;
  const runningCount = runningStageIds?.length ?? (runningStageId ? 1 : 0);
  const activeState = activeStage ? stateOf(activeStage) : null;

  const nodeCls = (state: StageState, isViewing: boolean, isCurrent: boolean) =>
    cn(
      "absolute left-0 top-0 w-6 h-6 rounded-full flex items-center justify-center text-[11px] font-bold border-2 transition",
      isCurrent && ["pending_run", "pending_confirm", "blocked_upstream"].includes(state.key)
        ? CURRENT_NODE
        : state.nodeCls,
      isViewing && "ring-2 ring-brand/40"
    );

  return (
    <aside
      className={cn(
        "shrink-0 border-l border-border bg-card/50 flex flex-col transition-[width] duration-200",
        view === "canvas" ? WIDTH_CANVAS : WIDTH_LIST,
      )}
    >
      <div className="px-3 py-2 border-b border-border shrink-0">
        <div className="flex items-center gap-1.5">
          <Flag className="h-3.5 w-3.5 text-brand shrink-0" />
          <h3 className="text-[12px] font-bold truncate">流程进度</h3>
          <span className="ml-auto text-[11px] text-muted-foreground shrink-0">{confirmed}/{stages.length}</span>
        </div>
        <div className="mt-1.5 h-1 rounded-full bg-muted overflow-hidden">
          <div className="h-full bg-ok transition-all duration-500" style={{ width: `${pct}%` }} />
        </div>
        {staleCount > 0 && (
          <div className="mt-1.5 flex items-center gap-1 text-[11px] text-warn font-semibold leading-tight">
            <AlertTriangle className="h-3 w-3 shrink-0" /> {staleCount} 个阶段需重跑
          </div>
        )}
        {failedCount > 0 && (
          <div className="mt-1 flex items-center gap-1 text-[11px] text-bad font-semibold leading-tight">
            <AlertTriangle className="h-3 w-3 shrink-0" /> {failedCount} 个阶段运行异常
          </div>
        )}
        {runningCount > 1 && (
          <div className="mt-1 flex items-center gap-1 text-[11px] text-brand font-semibold leading-tight">
            <Workflow className="h-3 w-3 shrink-0" /> {runningCount} 个阶段并行中
          </div>
        )}

        {/* 视图切换：列表读「单点状态」，画布读「依赖结构 + 往回走」。
            两者回答的问题不同，所以做成并列的两个入口，而不是把画布硬塞进列表。 */}
        <div className="mt-2 inline-flex rounded-lg border border-border bg-muted p-0.5 text-[11px]">
          <button
            onClick={() => setView("list")}
            className={cn(
              "px-2 py-0.5 rounded-md font-medium transition flex items-center gap-1",
              view === "list" ? "bg-card text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground",
            )}
            title="列表视图：逐个环节看状态与产出"
            aria-pressed={view === "list"}
          >
            <LayoutList className="h-3 w-3" /> 列表
          </button>
          <button
            onClick={() => setView("canvas")}
            className={cn(
              "px-2 py-0.5 rounded-md font-medium transition flex items-center gap-1",
              view === "canvas" ? "bg-card text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground",
            )}
            title="画布视图：看依赖拓扑与失败回流 / 门禁打回"
            aria-pressed={view === "canvas"}
          >
            <Workflow className="h-3 w-3" /> 画布
          </button>
        </div>
      </div>

      {view === "canvas" ? (
        <div className="flex-1 overflow-y-auto thin-scroll">
          <StageCanvas stages={stages} runningStageId={runningStageId} runningStageIds={runningStageIds} />
        </div>
      ) : (
        <>
      {/* 当前环节验收标准（位于节点列表上方）：从主区卡片移到这里，让看板主区只聚焦产出。
          默认折叠为一行，展开后列出条目 + 门禁 / stale 提示（限高可滚动）。
          这些提示属于「修饰信息层」，只解释主状态为何成立，不改写状态名。 */}
      {activeStage && activeState && (
        <div className="border-b border-border shrink-0 bg-muted/40">
          <button
            onClick={() => setShowAcceptance((v) => !v)}
            className="w-full flex items-center gap-1 px-3 py-2 text-[11px] font-bold text-muted-foreground hover:text-foreground transition"
            title="展开 / 收起当前环节的验收标准"
          >
            {showAcceptance ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            <ListChecks className="h-3.5 w-3.5 shrink-0" />
            <span className="truncate">验收标准 · {activeStage.acceptance.length} 项</span>
          </button>
          {showAcceptance && (
            <div className="px-3 pb-2.5 max-h-[38vh] overflow-y-auto thin-scroll">
              <div className="text-[11px] font-bold text-foreground mb-1 truncate">
                {stageLabel(activeStage)}
              </div>
              <ul className="list-disc pl-4 space-y-1 text-[11px] leading-snug text-foreground/90">
                {activeStage.acceptance.map((a, i) => <li key={i}>{a}</li>)}
              </ul>
              {activeState.key === "blocked_upstream" && (
                <div className="mt-2 text-[11px] text-warn bg-warn-soft rounded-lg px-2 py-1">
                  ⛔ 需先确认上游：{activeStage.gate_missing.join("、")}
                </div>
              )}
              {activeState.key === "stale" && (
                <div className="mt-1.5 text-[11px] text-warn bg-warn-soft rounded-lg px-2 py-1">
                  ⚠️ {activeStage.stale_reason
                    ? activeStage.stale_reason.replace(/。.*/, "")
                    : `上游（${activeStage.stale_from}）已变更`}
                </div>
              )}
              {activeState.key === "confirmed" && activeStage.confirmed_at && (
                <div className="mt-1.5 text-[12px] text-fg-3">
                  确认于 {fmtDate(activeStage.confirmed_at)}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      <div className="flex-1 overflow-y-auto thin-scroll p-2.5">
        <ol className="relative">
          {stages.map((s, i) => {
            const state = stateOf(s);
            // 运行留痕（失败 / 中断 / 被拦截）：与 8 态主状态正交，失败不改写产出状态
            const notice = runNotice(s.last_run);
            const isCurrent = s.id === currentId;
            const isViewing = s.id === viewingId;
            const isLast = i === stages.length - 1;
            // 阶段名取中文短名（统一口径，节省横向空间）
            const shortName = stageLabel(s);
            // 该阶段文档：紧贴卡片下方、位于两阶段节点之间
            const out = outputs?.[s.id] || "";
            const hasDoc = out.trim().length > 0;
            const docLen = out.replace(/\s+/g, "").length;
            const docLabel = docLen >= 1000 ? `${(docLen / 1000).toFixed(1)}k字` : `${docLen}字`;
            // 文档名：与下载文件名保持一致（<阶段中文名><版本>，如「需求调研V1.0」）
            const docName = `${shortName}${`V1.${s.minor_version ?? 0}`}`;
            return (
              <li
                key={s.id}
                className="relative pl-8 pb-1.5 cursor-pointer group"
                onClick={() => onSwitch(s.id)}
                title={`${stageLabel(s)} · ${stageStateTooltip(s, state)} — 点击在中间看板查看`}
              >
                {/* 连接线：只有「已确认」画绿；stale / 驳回 / 待确认不再沿用已确认的绿线 */}
                {!isLast && (
                  <span
                    className={cn(
                      "absolute left-[11px] top-6 bottom-0 w-0.5",
                      state.lineDone ? "bg-ok/40" : "bg-border"
                    )}
                  />
                )}
                {/* 节点圆（与卡片同属 li 的点击区） */}
                <span className={nodeCls(state, isViewing, isCurrent)}>
                  {state.key === "confirmed"
                    ? <Check className="h-3 w-3" />
                    : ["stale", "rejected"].includes(state.key) ? "!" : s.order}
                </span>

                {/* 节点内容：阶段名 + 状态 + 定制模型徽标 */}
                <div
                  className={cn(
                    "rounded-md pl-2 pr-1.5 py-1 flex flex-col gap-0.5 transition",
                    isViewing
                      ? "ring-2 ring-brand/50 bg-brand/5"
                      : isCurrent
                      ? "ring-2 ring-brand/25 bg-brand/5"
                      : "group-hover:bg-muted/60"
                  )}
                >
                  {/* 精简为「阶段名 + 状态徽标」两元素：定制 / 模型徽章已移至看板区阶段卡片标题
                      （那里横向空间充足可完整显示），此处不再展示，避免窄面板下的截断与换行。 */}
                  <div className="flex items-center gap-1 min-w-0">
                    <span className="text-[12px] font-bold leading-tight truncate min-w-0">{shortName}</span>
                    <Badge className={cn(state.badgeCls, "ml-auto shrink-0 text-[11px] px-1.5 py-0")}>
                      {state.shortLabel}
                    </Badge>
                  </div>
                  {/* 运行留痕（失败 / 中断 / 被拦截）：节点下方一行短文案，
                      完整原因进 tooltip——212px 窄栏放不下整条详情。 */}
                  {notice && (
                    <div
                      className={cn(
                        "flex items-center gap-1 text-[11px] font-semibold leading-tight truncate",
                        notice.tone === "bad" ? "text-bad" : "text-warn"
                      )}
                      title={notice.tooltip}
                    >
                      <AlertTriangle className="h-3 w-3 shrink-0" />
                      <span className="truncate">{notice.short}</span>
                    </div>
                  )}
                </div>

                {/* 该阶段文档：紧跟卡片下方、两阶段节点之间；点击查看（不触发卡片切换）；
                    右侧下载图标可直接保存为 .md 文件 */}
                {hasDoc && (
                  <div className="pl-2 pr-1 mt-1 flex items-center gap-1">
                    <button
                      onClick={(e) => { e.stopPropagation(); onViewDoc?.(s.id); }}
                      className="flex-1 min-w-0 flex items-center gap-1.5 rounded-md px-2 py-1.5 text-left transition group hover:bg-brand/5 hover:ring-1 hover:ring-brand/30"
                      title={`查看 ${docName} 文档`}
                    >
                      <FileText className={cn("h-3.5 w-3.5 shrink-0", state.key === "confirmed" ? "text-ok" : "text-brand")} />
                      <span className="text-[11px] font-semibold text-foreground/90 truncate flex-1">{docName}</span>
                      <span className="text-[11px] text-muted-foreground shrink-0 group-hover:text-brand">{docLabel}</span>
                      <ChevronRight className="h-3 w-3 text-muted-foreground/50 shrink-0 group-hover:text-brand" />
                    </button>
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        downloadMarkdown(out, buildStageDocName(requirementName, stageLabel(s), `V1.${s.minor_version ?? 0}`, codebaseName));
                      }}
                      className="shrink-0 rounded-md p-1.5 text-muted-foreground transition hover:bg-brand/5 hover:text-brand"
                      title={`下载 ${docName} 文档（Markdown）`}
                    >
                      <Download className="h-3.5 w-3.5" />
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ol>
      </div>
        </>
      )}
    </aside>
  );
}
