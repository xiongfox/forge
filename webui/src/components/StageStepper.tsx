import { useState } from "react";
import { Check, Flag, AlertTriangle, ChevronRight, ChevronDown, ListChecks, FileText, Download } from "lucide-react";
import { cn, STATUS_META, fmtDate, downloadMarkdown, buildStageDocName } from "../lib/utils";
import { Badge } from "./ui";
import type { StageInfo } from "../lib/api";

// 状态徽标短标签（节省横向篇幅）
const SHORT_LABEL: Record<string, string> = {
  pending: "待运行",
  draft: "草稿",
  confirmed: "已确认",
  rejected: "驳回",
};

// 看板右侧「流程进度」：紧凑纵向步骤条；专注模式下由 App 直接隐藏（不渲染）。
// 结构自上而下：进度头 → 当前环节验收标准（可折叠）→ 阶段节点列表（状态卡片）。
// 每个阶段卡片下方、两节点之间直接内嵌该阶段的「文档」链接（点击全屏查看）。
export function StageStepper({
  stages, currentId, viewingId, activeStage, onSwitch, onViewDoc,
  outputs = {}, requirementName, codebaseName,
}: {
  stages: StageInfo[];
  currentId: string | null;     // 流程当前所处环节（第一个未确认阶段）
  viewingId: string | null;     // 中间看板正在展示的环节
  activeStage: StageInfo | null; // 当前查看的阶段（其验收标准展示在节点列表上方）
  onSwitch: (id: string) => void;
  onViewDoc?: (id: string) => void;  // 点击「阶段文档」项 → 查看该阶段产出
  outputs?: Record<string, string | null>;  // 各阶段产出（doc_type 内容），用于流程进度中罗列
  requirementName?: string;     // 需求标题，作为阶段文档下载文件名前缀
  codebaseName?: string | null; // 当前选中的代码库名称（胶囊系统条），作为文件名最前缀
}) {
  // 验收标准默认折叠为一行，避免占用节点列表空间
  const [showAcceptance, setShowAcceptance] = useState(false);

  const total = stages.length || 1;
  const confirmed = stages.filter((s) => s.status === "confirmed").length;
  const staleCount = stages.filter((s) => s.stale).length;
  const pct = Math.round((confirmed / total) * 100);

  const nodeCls = (s: StageInfo, isViewing: boolean, isCurrent: boolean, isConfirmed: boolean) =>
    cn(
      "absolute left-0 top-0 w-6 h-6 rounded-full flex items-center justify-center text-[11px] font-bold border-2 transition",
      isConfirmed && !s.stale
        ? "bg-ok text-white border-ok"
        : isCurrent
        ? "bg-brand text-brand-foreground border-brand shadow-[0_0_0_3px_rgba(59,130,246,0.18)]"
        : s.stale
        ? "bg-warn-soft border-warn text-warn"
        : "bg-card border-border text-muted-foreground",
      isViewing && "ring-2 ring-brand/40"
    );

  return (
    <aside className="w-[212px] shrink-0 border-l border-border bg-card/50 flex flex-col">
      <div className="px-3 py-2 border-b border-border shrink-0">
        <div className="flex items-center gap-1.5">
          <Flag className="h-3.5 w-3.5 text-brand shrink-0" />
          <h3 className="text-[12px] font-bold truncate">流程进度</h3>
          <span className="ml-auto text-[10.5px] text-muted-foreground shrink-0">{confirmed}/{stages.length}</span>
        </div>
        <div className="mt-1.5 h-1 rounded-full bg-muted overflow-hidden">
          <div className="h-full bg-ok transition-all duration-500" style={{ width: `${pct}%` }} />
        </div>
        {staleCount > 0 && (
          <div className="mt-1.5 flex items-center gap-1 text-[10px] text-warn font-semibold leading-tight">
            <AlertTriangle className="h-3 w-3 shrink-0" /> {staleCount} 个阶段需重跑
          </div>
        )}
      </div>

      {/* 当前环节验收标准（位于节点列表上方）：从主区卡片移到这里，让看板主区只聚焦产出。
          默认折叠为一行，展开后列出条目 + 门禁 / stale 提示（限高可滚动） */}
      {activeStage && (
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
              <div className="text-[10.5px] font-bold text-foreground mb-1 truncate">
                {activeStage.name}
              </div>
              <ul className="list-disc pl-4 space-y-1 text-[11px] leading-snug text-foreground/90">
                {activeStage.acceptance.map((a, i) => <li key={i}>{a}</li>)}
              </ul>
              {!activeStage.runnable && activeStage.status === "pending" && (
                <div className="mt-2 text-[10.5px] text-warn bg-warn-soft rounded-lg px-2 py-1">
                  ⛔ 需先确认上游：{activeStage.gate_missing.join("、")}
                </div>
              )}
              {activeStage.stale && (
                <div className="mt-1.5 text-[10.5px] text-warn bg-warn-soft rounded-lg px-2 py-1">
                  ⚠️ {activeStage.stale_reason
                    ? activeStage.stale_reason.replace(/。.*/, "")
                    : `上游（${activeStage.stale_from}）已变更`}
                </div>
              )}
              {activeStage.confirmed_at && !activeStage.stale && (
                <div className="mt-1.5 text-[10px] text-muted-foreground">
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
            const meta = STATUS_META[s.status];
            const isCurrent = s.id === currentId;
            const isViewing = s.id === viewingId;
            const isLast = i === stages.length - 1;
            const isConfirmed = s.status === "confirmed";
            // 阶段名取中文短名（"Design · 设计" → "设计"），节省横向空间
            const shortName = s.name.includes(" · ") ? s.name.split(" · ")[1] : s.name;
            // 该阶段文档：紧贴卡片下方、位于两阶段节点之间
            const out = outputs?.[s.id] || "";
            const hasDoc = out.trim().length > 0;
            const docLen = out.replace(/\s+/g, "").length;
            const docLabel = docLen >= 1000 ? `${(docLen / 1000).toFixed(1)}k字` : `${docLen}字`;
            // 文档名：与下载文件名保持一致（<阶段中文名><版本>，如「需求调研V1.0」）
            const docName = `${s.label || shortName}${`V1.${s.minor_version ?? 0}`}`;
            return (
              <li
                key={s.id}
                className="relative pl-8 pb-1.5 cursor-pointer group"
                onClick={() => onSwitch(s.id)}
                title={`${s.name} · ${meta.label} — 点击在中间看板查看`}
              >
                {/* 连接线：贯穿到下一节点（文档行位于其间） */}
                {!isLast && (
                  <span
                    className={cn(
                      "absolute left-[11px] top-6 bottom-0 w-0.5",
                      isConfirmed ? "bg-ok/40" : "bg-border"
                    )}
                  />
                )}
                {/* 节点圆（与卡片同属 li 的点击区） */}
                <span className={nodeCls(s, isViewing, isCurrent, isConfirmed)}>
                  {isConfirmed && !s.stale ? <Check className="h-3 w-3" /> : s.stale ? "!" : s.order}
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
                    <Badge className={cn(meta.cls, "ml-auto shrink-0 text-[10px] px-1.5 py-0")}>
                      {s.stale ? "需重跑" : SHORT_LABEL[s.status] ?? meta.label}
                    </Badge>
                  </div>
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
                      <FileText className={cn("h-3.5 w-3.5 shrink-0", isConfirmed ? "text-ok" : "text-brand")} />
                      <span className="text-[11px] font-semibold text-foreground/90 truncate flex-1">{docName}</span>
                      <span className="text-[10px] text-muted-foreground shrink-0 group-hover:text-brand">{docLabel}</span>
                      <ChevronRight className="h-3 w-3 text-muted-foreground/50 shrink-0 group-hover:text-brand" />
                    </button>
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        downloadMarkdown(out, buildStageDocName(requirementName, s.label || s.name, `V1.${s.minor_version ?? 0}`, codebaseName));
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

    </aside>
  );
}
