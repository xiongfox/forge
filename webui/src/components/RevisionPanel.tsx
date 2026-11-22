import { useCallback, useEffect, useState } from "react";
import { Download, Loader2 } from "lucide-react";
import { revisionsApi, type StageRevision } from "../lib/api";
import { Button, Modal } from "./ui";
import { cn } from "../lib/utils";

/**
 * 产出历史（不可变版本链）：列表 / 查看 / 采用 / 导出。
 *
 * 三条规则：
 * 1. **当前版本只有一版**（`status=current`）：其余是 superseded，冲突版本是 conflict；
 * 2. 采用历史版本会把阶段状态打回 `draft` —— 正文变了，之前的确认是对旧正文的确认；
 * 3. 导出带 YAML front-matter + 变更记录表，正文一个字不改。
 */
export function RevisionPanel({
  open, onClose, requirementId, stageId, stageLabel, codebaseId, onAdopted,
}: {
  open: boolean;
  onClose: () => void;
  requirementId: string;
  stageId: string;
  stageLabel?: string;
  codebaseId?: string | null;
  onAdopted?: () => void;
}) {
  const [rows, setRows] = useState<StageRevision[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [content, setContent] = useState<Record<number, string>>({});
  const [busy, setBusy] = useState<number | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setErr(null);
    try {
      const out = await revisionsApi.list(requirementId, stageId, codebaseId);
      setRows(out.revisions || []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [requirementId, stageId, codebaseId]);

  useEffect(() => {
    if (open) {
      setExpanded(null);
      setContent({});
      void load();
    }
  }, [open, load]);

  const toggle = async (no: number) => {
    if (expanded === no) {
      setExpanded(null);
      return;
    }
    setExpanded(no);
    if (content[no] != null) return;
    try {
      const rev = await revisionsApi.get(requirementId, stageId, no, codebaseId);
      setContent((m) => ({ ...m, [no]: rev.content || "" }));
    } catch (e) {
      setContent((m) => ({ ...m, [no]: `（读取失败：${e instanceof Error ? e.message : e}）` }));
    }
  };

  const adopt = async (no: number) => {
    const ok = window.confirm(
      `采用第 ${no} 版？\n\n本阶段会回到「草稿待确认」状态（产出变了，旧确认不再有效），`
      + `下游阶段会被标记为需重跑。`);
    if (!ok) return;
    setBusy(no);
    try {
      await revisionsApi.adopt(requirementId, stageId, no, codebaseId);
      await load();
      onAdopted?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  };

  const exportDoc = async (no?: number) => {
    try {
      const text = await revisionsApi.exportText(requirementId, stageId, no, codebaseId);
      const blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${stageLabel || stageId}${no ? `-r${no}` : ""}.md`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={`产出历史${stageLabel ? ` · ${stageLabel}` : ""}`}
      description="每次运行 / 人工编辑各留一版，正文不可变；带署名与变更摘要。"
      width="max-w-3xl"
      actions={rows.length > 0 ? (
        <Button variant="outline" size="sm" onClick={() => void exportDoc()}>
          <Download className="h-3.5 w-3.5" />导出当前版
        </Button>
      ) : undefined}
    >
      {loading && (
        <div className="flex items-center gap-2 py-8 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />读取版本链…
        </div>
      )}

      {err && (
        <div role="alert" className="mb-3 rounded-md border border-border bg-muted px-3 py-2 text-xs text-bad">
          {err}
        </div>
      )}

      {!loading && !err && rows.length === 0 && (
        <div className="rounded-xl border border-dashed border-border bg-card px-5 py-10 text-center text-sm text-muted-foreground">
          还没有版本记录。产出历史从「团队节点运行」或「人工编辑」开始累积；
          单机直跑的旧产出没有版本链。
        </div>
      )}

      {rows.length > 0 && (
        <ul className="space-y-1.5">
          {[...rows].reverse().map((r) => {
            const isOpen = expanded === r.revision_no;
            const tag = r.status === "current" ? "当前" : r.status === "conflict" ? "待决" : "历史";
            return (
              <li key={r.id} className="rounded-lg border border-border">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2 text-xs">
                  <span className={cn(
                    "inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-medium",
                    r.status === "current" ? "bg-ok/15 text-ok"
                      : r.status === "conflict" ? "bg-bad/15 text-bad"
                        : "bg-muted text-muted-foreground",
                  )}>
                    {/* 不只靠颜色：状态同时有文字 */}
                    {tag}
                  </span>
                  <span className="font-medium text-foreground">第 {r.revision_no} 版</span>
                  <span className="text-muted-foreground">{fmt(r.created_at)}</span>
                  <span className="text-muted-foreground">
                    {r.actor_label || r.actor_user || "未绑定执行人"}
                    {r.node_label || r.actor_node ? ` @ ${r.node_label || r.actor_node}` : ""}
                  </span>
                  <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                    {SOURCE_LABEL[r.source] || r.source}
                  </span>
                  {r.model && <span className="font-mono text-[11px] text-muted-foreground">{r.model}</span>}
                  <span className="text-muted-foreground">{diffText(r)}</span>
                  <span className="ml-auto inline-flex gap-1">
                    <Button variant="ghost" size="xs" onClick={() => void toggle(r.revision_no)}>
                      {isOpen ? "收起" : "查看"}
                    </Button>
                    <Button variant="outline" size="xs" onClick={() => void exportDoc(r.revision_no)}>
                      导出
                    </Button>
                    {r.status !== "current" && (
                      <Button
                        variant="primary" size="xs"
                        disabled={busy === r.revision_no}
                        onClick={() => void adopt(r.revision_no)}
                      >
                        {busy === r.revision_no ? "采用中…" : "采用此版"}
                      </Button>
                    )}
                  </span>
                </div>
                {r.note && (
                  <div className="border-t border-border px-3 py-1 text-[11px] text-muted-foreground">
                    {r.note}
                  </div>
                )}
                {isOpen && (
                  <div className="border-t border-border bg-muted/30 px-3 py-2">
                    {content[r.revision_no] == null ? (
                      <div className="py-4 text-center text-xs text-muted-foreground">读取正文…</div>
                    ) : (
                      <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-words text-[11px] leading-relaxed text-foreground">
                        {content[r.revision_no]}
                      </pre>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </Modal>
  );
}

const SOURCE_LABEL: Record<string, string> = {
  agent: "自动生成",
  manual: "人工编辑",
  fix: "修复重跑",
  repair: "自愈补章",
  adopt: "采用历史版本",
};

function diffText(r: StageRevision): string {
  const d = r.diff;
  if (!d) return "";
  if (d.first) return "首版";
  const added = d.added_lines || 0;
  const removed = d.removed_lines || 0;
  if (!added && !removed) return "无变化";
  return `+${added}/-${removed} 行`;
}

function fmt(v?: string): string {
  if (!v) return "";
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return String(v).slice(0, 16).replace("T", " ");
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
