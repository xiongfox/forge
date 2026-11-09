import { useMemo, useState } from "react";
import { Search, Plus, FileText, ChevronLeft, ChevronRight, CheckCircle2, Circle, Loader2, Pencil, Eraser } from "lucide-react";
import { cn, fmtDate } from "../lib/utils";
import { Input, Button, Badge } from "./ui";
import type { RequirementSummary, User } from "../lib/api";

type Filter = "all" | "todo" | "doing" | "done";

const FILTERS: { key: Filter; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "todo", label: "未开始" },
  { key: "doing", label: "进行中" },
  { key: "done", label: "已完成" },
];

function progressMeta(s: RequirementSummary) {
  if (s.confirmed >= s.total && s.total > 0) return { label: "已完成", cls: "bg-ok-soft text-ok" };
  if (s.confirmed > 0) return { label: `进行中 ${s.confirmed}/${s.total}`, cls: "bg-brand/10 text-brand" };
  // 已执行某阶段但都还没确认（草稿态）：也算「进行中」，而非「未开始」
  if (s.in_progress) return { label: "进行中（草稿待确认）", cls: "bg-brand/10 text-brand" };
  return { label: "未开始", cls: "bg-pending-soft text-pending" };
}

export function Sidebar({
  summaries, users, selectedId, onSelect, onNew, onEdit, onReset, collapsed, onToggle,
}: {
  summaries: RequirementSummary[];
  users?: User[];
  selectedId: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  onEdit?: (id: string) => void;
  onReset?: (id: string) => void;
  collapsed: boolean;
  onToggle: () => void;
}) {
  const [q, setQ] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [limit, setLimit] = useState(40);

  const filtered = useMemo(() => {
    const kw = q.trim().toLowerCase();
    return summaries.filter((s) => {
      if (kw && !s.name.toLowerCase().includes(kw)) return false;
      // 「未开始」= 无任何阶段产出（既无确认也无草稿）；已执行草稿的需求归入「进行中」
      const started = s.confirmed > 0 || s.in_progress;
      if (filter === "todo") return !started;
      if (filter === "doing") return started && s.confirmed < s.total;
      if (filter === "done") return s.confirmed >= s.total;
      return true;
    });
  }, [summaries, q, filter]);

  const shown = filtered.slice(0, limit);
  const userMap = useMemo(() => {
    const m = new Map<string, User>();
    (users || []).forEach((u) => m.set(u.id, u));
    return m;
  }, [users]);
  const counts = useMemo(() => {
    const c = { all: summaries.length, todo: 0, doing: 0, done: 0 };
    for (const s of summaries) {
      const started = s.confirmed > 0 || s.in_progress;
      if (!started) c.todo++;
      else if (s.confirmed >= s.total) c.done++;
      else c.doing++;
    }
    return c;
  }, [summaries]);

  if (collapsed) {
    return (
      <div className="w-14 shrink-0 flex flex-col items-center py-4 gap-4 border-r border-border bg-card">
        <Button size="icon" variant="ghost" className="text-brand" onClick={onNew} title="新建需求">
          <Plus className="h-5 w-5" />
        </Button>
        <button onClick={onToggle} className="text-muted-foreground hover:text-foreground" title="展开">
          <ChevronRight className="h-4 w-4" />
        </button>
        <FileText className="h-5 w-5 text-muted-foreground/40" />
      </div>
    );
  }

  return (
    <aside className="w-[300px] shrink-0 flex flex-col border-r border-border bg-card">
      <div className="flex items-center justify-between px-3 py-3 border-b border-border">
        <h2 className="text-sm font-bold text-foreground">需求</h2>
        <div className="flex items-center gap-1">
          <Button size="icon" variant="ghost" className="text-brand" onClick={onNew} title="新建需求">
            <Plus className="h-4.5 w-4.5" />
          </Button>
          <button onClick={onToggle} className="text-muted-foreground hover:text-foreground p-1" title="收起">
            <ChevronLeft className="h-4 w-4" />
          </button>
        </div>
      </div>

      <div className="px-3 py-2.5 space-y-2 border-b border-border">
        <div className="relative">
          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted-foreground" />
          <Input
            value={q}
            onChange={(e) => { setQ(e.target.value); setLimit(40); }}
            placeholder="搜索需求标题…"
            className="pl-8 h-8 text-[13px]"
          />
        </div>
        <div className="flex flex-wrap gap-1.5">
          {FILTERS.map((f) => (
            <button
              key={f.key}
              onClick={() => { setFilter(f.key); setLimit(40); }}
              className={cn(
                "px-2.5 py-1 rounded-full text-[11px] font-semibold transition border",
                filter === f.key
                  ? "bg-brand text-brand-foreground border-brand"
                  : "bg-muted text-muted-foreground border-transparent hover:border-border"
              )}
            >
              {f.label} {counts[f.key as keyof typeof counts] > 0 && (
                <span className="ml-0.5 opacity-70">{counts[f.key as keyof typeof counts]}</span>
              )}
            </button>
          ))}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto thin-scroll px-2 py-2">
        {shown.length === 0 && (
          <div className="flex flex-col items-center justify-center py-10 text-center text-muted-foreground">
            <FileText className="h-8 w-8 mb-2 opacity-30" />
            <p className="text-xs">没有匹配的需求</p>
          </div>
        )}
        <div className="space-y-1.5">
          {shown.map((s) => {
            const m = progressMeta(s);
            const active = s.id === selectedId;
            return (
              <div
                key={s.id}
                role="button"
                tabIndex={0}
                onClick={() => onSelect(s.id)}
                onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(s.id); } }}
                className={cn(
                  "group relative w-full text-left rounded-xl border px-3 py-2.5 transition cursor-pointer",
                  active
                    ? "bg-brand/10 border-brand/40 ring-1 ring-brand/20"
                    : "bg-card border-transparent hover:border-border hover:bg-muted/60"
                )}
              >
                <div className={cn("text-[13px] font-semibold truncate pr-7", active ? "text-brand" : "text-foreground")}>
                  {s.name}
                </div>
                <div className="flex items-center justify-between mt-1.5">
                  <span className="text-[10px] text-muted-foreground">{fmtDate(s.created_at)}</span>
                  <Badge className={m.cls}>
                    {s.confirmed >= s.total ? <CheckCircle2 className="h-3 w-3 mr-0.5" /> : s.confirmed === 0 ? <Circle className="h-3 w-3 mr-0.5" /> : <Loader2 className="h-3 w-3 mr-0.5" />}
                    {m.label}
                  </Badge>
                </div>
                {(s.collaborators && s.collaborators.length > 0) && (
                  <div className="flex items-center gap-1 mt-1.5">
                    {s.collaborators.slice(0, 3).map((cid) => {
                      const u = userMap.get(cid);
                      const name = u?.display_name || u?.username || "?";
                      return (
                        <span
                          key={cid}
                          title={name}
                          className="h-5 w-5 rounded-full bg-brand/15 text-brand text-[10px] font-semibold flex items-center justify-center"
                        >
                          {name.slice(0, 1)}
                        </span>
                      );
                    })}
                    {s.collaborators.length > 3 && (
                      <span className="text-[10px] text-muted-foreground">+{s.collaborators.length - 3}</span>
                    )}
                  </div>
                )}
                {(onEdit || onReset) && (
                  <div
                    className={cn(
                      "absolute right-2 top-2 flex items-center gap-1",
                      active ? "" : "hidden group-hover:flex"
                    )}
                  >
                    {onReset && (
                      <button
                        type="button"
                        title="重置需求（清空全部产出，状态回到未开始 / 待运行）"
                        onClick={(e) => { e.stopPropagation(); onReset(s.id); }}
                        className="flex items-center justify-center h-6 w-6 rounded-md text-muted-foreground hover:bg-rose-50 hover:text-rose-600"
                      >
                        <Eraser className="h-3.5 w-3.5" />
                      </button>
                    )}
                    {onEdit && (
                      <button
                        type="button"
                        title="编辑需求"
                        onClick={(e) => { e.stopPropagation(); onEdit(s.id); }}
                        className="flex items-center justify-center h-6 w-6 rounded-md text-muted-foreground hover:bg-brand/10 hover:text-brand"
                      >
                        <Pencil className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
        {filtered.length > limit && (
          <button onClick={() => setLimit((l) => l + 40)} className="w-full mt-2 text-[11px] text-brand hover:underline py-1">
            加载更多（{filtered.length - limit} 条）…
          </button>
        )}
      </div>
    </aside>
  );
}
