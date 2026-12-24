import { CheckCircle2, Loader2, Wrench, XCircle } from "lucide-react";
import { cn } from "../lib/utils";
import { Button } from "./ui";
import { type ReviewFinding } from "../lib/api";

function severityMeta(sev: string): { label: string; cls: string } {
  switch (sev) {
    case "阻塞": return { label: "阻塞", cls: "bg-red-100 text-red-700 border-red-300" };
    case "严重": return { label: "严重", cls: "bg-orange-100 text-orange-700 border-orange-300" };
    case "一般": return { label: "一般", cls: "bg-amber-100 text-amber-700 border-amber-300" };
    case "建议": return { label: "建议", cls: "bg-sky-100 text-sky-700 border-sky-300" };
    default: return { label: sev || "—", cls: "bg-muted text-muted-foreground border-border" };
  }
}

// 审查发现（静态审查问题清单）：独立面板，每条带「采纳修复」按钮，逐条、范围受限地改真实代码库。
// 状态由宿主 StageCard 通过 props 注入（findings / loading / 修复中态 / 采纳与保持现状回调），
// 本组件只负责展示与触发，不持有任何数据流。
export function ReviewFindingsPanel(props: {
  findings: ReviewFinding[];
  loading: boolean;
  msg: string;
  fixingId: string | null;
  fixLog: string;
  fixOpen: boolean;
  setFixOpen: (v: boolean) => void;
  onAdopt: (f: ReviewFinding) => void;
  onKeep: (f: ReviewFinding, revert?: boolean) => void;
  keepId: string | null;
}) {
  const { findings, loading, msg, fixingId, fixLog, fixOpen, setFixOpen, onAdopt, onKeep, keepId } = props;
  if (loading) {
    return (
      <div className="rounded-lg border border-border bg-muted/40 p-3 text-[12px] text-muted-foreground">
        <Loader2 className="h-3.5 w-3.5 inline animate-spin mr-1.5" /> 正在抽取静态审查发现…
      </div>
    );
  }
  if (!findings.length) {
    return (
      <div className="rounded-lg border border-dashed border-border bg-muted/40 p-3 text-[12px] text-muted-foreground">
        {msg || "暂无待修复的静态审查发现（或评审报告未列出问题清单）。"}
      </div>
    );
  }
  return (
    <div className="rounded-lg border border-border bg-muted/40 p-3 space-y-2">
      <div className="flex items-center gap-1.5 text-[12px] font-bold text-foreground/80">
        <Wrench className="h-3.5 w-3.5 text-brand" />
        审查发现（静态审查问题清单，{findings.length} 项可逐条采纳修复）
      </div>
      {findings.map((f) => {
        const sm = severityMeta(f.severity);
        const isFixing = fixingId === f.id;
        const fixed = f.fix_status === "fixed";
        const failed = f.fix_status === "failed";
        const kept = f.fix_status === "kept";
        const otherFixing = !!fixingId && !isFixing;
        const keepBusy = keepId === f.id;
        const scopeBad = fixed && f.fix_scope_ok === false;
        return (
          <div key={f.id} className="rounded-lg border border-border bg-card p-3 space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className={cn("inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-bold", sm.cls)}>{sm.label}</span>
              <span className="inline-flex items-center rounded-full border border-border bg-muted px-2 py-0.5 text-[11px] font-bold text-muted-foreground">{f.category}</span>
              {f.file && <code className="text-[11px] text-brand truncate max-w-[60%]" title={f.file}>{f.file}</code>}
              {f.line && <span className="text-[11px] text-muted-foreground">{f.line}</span>}
              {f.unverified && (
                <span
                  className="inline-flex items-center rounded-full border border-warn-line bg-warn-soft px-2 py-0.5 text-[11px] font-bold text-warn-text"
                  title={f.unverified_reason || "文件路径或行号未通过代码事实校验"}
                >未通过事实校验</span>
              )}
            </div>
            <div className="text-[13px] leading-6 text-foreground/90"><span className="font-bold text-foreground/70">问题：</span>{f.description}</div>
            {f.impact && <div className="text-[12px] leading-6 text-muted-foreground"><span className="font-bold">影响：</span>{f.impact}</div>}
            <div className="text-[12px] leading-6 text-foreground/90"><span className="font-bold text-foreground/70">建议：</span>{f.suggestion}</div>

            {/* 修复中：展示流式过程 */}
            {isFixing && (
              <div className="space-y-1">
                <button
                  onClick={() => setFixOpen(!fixOpen)}
                  className="text-[11px] text-brand hover:underline"
                >{fixOpen ? "收起修复过程" : "展开修复过程"}</button>
                {fixOpen && (
                  <pre className="max-h-[260px] overflow-auto thin-scroll whitespace-pre-wrap rounded-md bg-slate-950 text-slate-100 text-[12px] leading-5 p-3 border border-border">{fixLog || "（等待输出…）"}</pre>
                )}
              </div>
            )}

            {/* 已修复：展示结果 diff + 范围校验 */}
            {fixed && (
              <div className="space-y-1">
                {scopeBad && (
                  <div className="rounded-md bg-red-50 border border-red-300 px-2.5 py-1.5 text-[12px] text-red-700">
                    ⚠️ 范围校验：修复改动了发现文件之外的文件，请复核：{(f.fix_extra_files || []).join("、")}
                  </div>
                )}
                <button
                  onClick={() => setFixOpen(!fixOpen)}
                  className="text-[11px] text-brand hover:underline"
                >{fixOpen ? "收起修复结果" : "查看修复结果（diff）"}</button>
                {fixOpen && (
                  <pre className="max-h-[300px] overflow-auto thin-scroll whitespace-pre-wrap rounded-md bg-slate-950 text-slate-100 text-[12px] leading-5 p-3 border border-border">{f.fix_diff || "（无 diff 文本，可能是新增文件或未捕获）"}</pre>
                )}
              </div>
            )}

            {/* 采纳 / 修复 / 保持现状 按钮 */}
            <div className="flex items-center gap-2 pt-1">
              {kept ? (
                <span className="inline-flex items-center gap-1 text-[12px] font-semibold text-muted-foreground">
                  <XCircle className="h-3.5 w-3.5" /> 已保持现状
                </span>
              ) : fixed ? (
                <span className="inline-flex items-center gap-1 text-[12px] font-semibold text-emerald-600">
                  <CheckCircle2 className="h-3.5 w-3.5" /> 已修复
                </span>
              ) : failed ? (
                <Button size="sm" variant="primary" onClick={() => onAdopt(f)}
                        disabled={otherFixing || keepBusy || !!f.unverified}
                        title={f.unverified ? (f.unverified_reason || "路径 / 行号未通过事实校验，禁止自动修复") : undefined}>
                  重试修复
                </Button>
              ) : isFixing ? (
                <Button size="sm" variant="primary" disabled>
                  <Loader2 className="h-3.5 w-3.5 animate-spin" /> 修复中…
                </Button>
              ) : (
                <Button size="sm" variant="primary" onClick={() => onAdopt(f)}
                        disabled={otherFixing || keepBusy || !!f.unverified}
                        title={f.unverified ? (f.unverified_reason || "路径 / 行号未通过事实校验，禁止自动修复")
                          : otherFixing ? "已有发现正在修复，请等待完成（逐条采纳）"
                            : "采纳该建议并严格范围受限地修复代码"}>
                  <Wrench className="h-3.5 w-3.5" /> 采纳修复
                </Button>
              )}

              {/* 保持现状：未采纳（pending / failed）且非修复进行中时可见；不改任何文件 */}
              {!fixed && !kept && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => onKeep(f)}
                  disabled={otherFixing || isFixing || keepBusy}
                  title={keepBusy ? "处理中…" : "不采纳该建议，保持代码现状（不修改任何文件）"}
                >
                  {keepBusy ? "处理中…" : "保持现状"}
                </Button>
              )}

              {/* 已保持现状时提供「重新采纳」撤销，回到待处理 */}
              {kept && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => onKeep(f, true)}
                  disabled={otherFixing || isFixing || keepBusy}
                  title="撤销「保持现状」，重新开放采纳修复"
                >
                  {keepBusy ? "处理中…" : "重新采纳"}
                </Button>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}
