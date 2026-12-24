import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Search, Plus, FileText, ChevronLeft, ChevronRight, Pencil, Eraser, EyeOff, GripVertical, Maximize2, MoreVertical, GitBranch, Code2, Sparkles, Package, Users, Loader2, LayoutDashboard, Archive, Settings2 } from "lucide-react";
import { cn, fmtDate, fmtShortDate } from "../lib/utils";
import { Input, Button, Modal } from "./ui";
import type { RequirementSummary, User } from "../lib/api";
import { loadOrder, saveOrder, clearOrder, applyOrder, moveId } from "../lib/reqOrder";
import { deriveRequirementExec, type RequirementExec } from "../lib/stageState";
import { bucketOf, summarizeRequirements } from "../lib/reqStats";

type Filter = "all" | "todo" | "doing" | "done";

const FILTERS: { key: Filter; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "todo", label: "未开始" },
  { key: "doing", label: "进行中" },
  { key: "done", label: "已完成" },
];

// ── 执行状态：四态「彩色圆点 + 文字」统一口径（卡片 / 预览共用）──────────────
// 未开始=灰、进行中=蓝(微动效)、已完成=绿、异常/驳回=红。
// 之前「未开始」用 bg-border（近白）或 bg-muted-foreground 的 1.5px 小点，对比度太低；
// 这里用实心、可辨识的 2px 圆点 + 同色文字，且把 rejected / stale 收敛成红色异常态，
// 不再另挂一个「重跑N」小标，减少一枚标签。
// 判定逻辑收敛到 lib/stageState.ts，与顶栏「进行中需求数」共用一份结论，
// 避免侧栏卡片与顶栏各写一套 confirmed/total + stale 的组合条件。
type Exec = RequirementExec;
const execOf = deriveRequirementExec;

const EXEC_META: Record<Exec, { dot: string; text: string; chip: string }> = {
  todo: { dot: "bg-fg-3", text: "text-fg-2", chip: "border-border bg-muted" },
  doing: { dot: "bg-brand animate-pulse", text: "text-brand", chip: "border-brand/25 bg-brand/10" },
  done: { dot: "bg-ok", text: "text-ok", chip: "border-ok/25 bg-ok-soft" },
  error: { dot: "bg-bad animate-pulse", text: "text-bad", chip: "border-bad/25 bg-bad-soft" },
};

/** 卡片「⋯」菜单项 */
type MenuEntry = { key: string; label: string; title: string; icon: ReactNode; danger?: boolean; onClick: () => void };

export function Sidebar({
  summaries, users, selectedId, pendingId, onSelect, onNew, onEdit, onConfigure, onReset, onCustomizePipeline, onOpenCodebases, collapsed, onToggle,
  aiReadyIds, codebaseNamesById, overlay = false, onBackToOverview, onOpenRecycleBin,
}: {
  summaries: RequirementSummary[];
  users?: User[];
  selectedId: string | null;
  /** 正在切换到的需求 id：卡片立即显示加载态，避免"点了没反应又点一次" */
  pendingId?: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  /** 编辑正文：进主区内容编辑视图（标题 / 正文 / 引用） */
  onEdit?: (id: string) => void;
  /** 需求配置：开轻量弹窗（协作 / 属性 / 代码库 / 状态） */
  onConfigure?: (id: string) => void;
  onReset?: (id: string) => void;
  /** 需求级流程编排：作用于卡片对应的需求，可能与当前选中需求不同 */
  onCustomizePipeline?: (id: string) => void;
  /** 关联代码库管理：只在「放大预览」详情里暴露（卡片上仅显示数量）；点击打开该需求的编辑弹窗并定位到关联代码库区块 */
  onOpenCodebases?: (id: string) => void;
  collapsed: boolean;
  onToggle: () => void;
  /** 已关联 AI 素材（需求文档 / 引用）或已有 AI 产出的需求 id → 显示「✨ AI」小标 */
  aiReadyIds?: ReadonlySet<string>;
  /** 各需求绑定的代码库名称（侧栏批量拉取）→ 卡片只显示「📦 N」，Hover 出列表 */
  codebaseNamesById?: Record<string, string[]>;
  /** 窄屏抽屉模式：展开态改成浮层，不再占据 300px 布局宽度挤压主区 */
  overlay?: boolean;
  /** 回到工作台概览（首页看板）：只在选中需求时传入，未选中时不渲染入口 */
  onBackToOverview?: () => void;
  /** 回收站：恢复被归档（软删）的需求；不传则不渲染入口 */
  onOpenRecycleBin?: () => void;
}) {
  const [q, setQ] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [limit, setLimit] = useState(40);
  // 需求卡片拖拽排序：前端 localStorage 顺序覆盖（无后端持久化）
  const [order, setOrder] = useState<string[]>(() => loadOrder());
  const [dragId, setDragId] = useState<string | null>(null);
  const [dragOverId, setDragOverId] = useState<string | null>(null);
  // 细轨点「搜索」→ 展开列表并聚焦搜索框：展开会重新挂载整个列表，用 autoFocus 即可；
  // 挂载后立刻复位，避免下次用箭头展开时又莫名抢走焦点。
  const [focusSearch, setFocusSearch] = useState(false);
  // 需求卡片「放大查看」：点开后用遮罩层把该卡片的内容放大居中展示（灯箱式预览）
  const [previewId, setPreviewId] = useState<string | null>(null);
  // 卡片「⋯」菜单：同一时刻只展开一个（id 命中即展开），点击空白 / 切换卡片自动收起
  const [menuId, setMenuId] = useState<string | null>(null);
  useEffect(() => {
    if (!focusSearch) return;
    const t = window.setTimeout(() => setFocusSearch(false), 0);
    return () => window.clearTimeout(t);
  }, [focusSearch]);
  // 菜单开启时：点到菜单 / 触发按钮之外的区域即收起（菜单与触发按钮都带 data-card-menu，内部点击不误关）
  useEffect(() => {
    if (!menuId) return;
    const onDown = (e: MouseEvent) => {
      if ((e.target as HTMLElement).closest("[data-card-menu]")) return;
      setMenuId(null);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [menuId]);

  const resetSorting = () => { clearOrder(); setOrder([]); };

  const filtered = useMemo(() => {
    const kw = q.trim().toLowerCase();
    return summaries.filter((s) => {
      if (kw && !s.name.toLowerCase().includes(kw)) return false;
      // 筛选口径与首页概览 / 顶栏摘要同源（lib/reqStats.ts → deriveRequirementExec）：
      // 异常（需重跑 / 已驳回）计入「进行中」——它们同样是未收口的需求，
      // 卡片上也是红色异常点。原先这里另写一套 confirmed/total 条件，与别处分叉。
      const b = bucketOf(s);
      if (filter === "todo") return b === "todo";
      if (filter === "doing") return b === "doing" || b === "error";
      if (filter === "done") return b === "done";
      return true;
    });
  }, [summaries, q, filter]);

  // 应用用户拖拽得到的顺序（未命中的新需求按 created_at 倒序补在末尾）
  const shown = useMemo(() => applyOrder(filtered.slice(0, limit), order), [filtered, limit, order]);

  const userMap = useMemo(() => {
    const m = new Map<string, User>();
    (users || []).forEach((u) => m.set(u.id, u));
    return m;
  }, [users]);
  const counts = useMemo(() => {
    // 与首页概览、顶栏摘要共用同一分桶（lib/reqStats.ts），三处数字必须一致
    const b = summarizeRequirements(summaries);
    return { all: b.total, todo: b.todo, doing: b.doing, done: b.done };
  }, [summaries]);

  // 放大预览目标：从 summaries 取，无需额外请求
  const pv = previewId ? summaries.find((x) => x.id === previewId) ?? null : null;

  if (collapsed) {
    // 窄屏（抽屉模式）收起时整条让出：56px 细轨在 390px 屏上白占 14% 宽度，
    // 而展开入口已移到顶栏（菜单按钮），细轨在这里纯属占位。
    if (overlay) return null;
    // 细轨也要能干活：新建 / 搜索（展开并聚焦）/ 需求数量 / 展开。
    return (
      <div className="w-14 shrink-0 flex flex-col items-center gap-2 border-r border-border bg-card py-3">
        <Button size="icon" variant="ghost" className="text-brand" onClick={onNew} title="新建需求">
          <Plus className="h-5 w-5" />
        </Button>
        <button
          type="button"
          onClick={() => { onToggle(); setFocusSearch(true); }}
          className="rounded-lg p-2 text-muted-foreground transition hover:bg-muted hover:text-foreground"
          title="搜索需求（展开列表）"
        >
          <Search className="h-4 w-4" />
        </button>
        <span
          title={`共 ${summaries.length} 个需求`}
          className="rounded-md bg-muted px-1.5 py-0.5 text-[11px] font-semibold tabular-nums text-muted-foreground"
        >
          {summaries.length}
        </span>
        <button
          type="button"
          onClick={onToggle}
          className="mt-auto rounded-lg p-2 text-muted-foreground transition hover:bg-muted hover:text-foreground"
          title="展开需求列表"
        >
          <ChevronRight className="h-4 w-4" />
        </button>
      </div>
    );
  }

  return (
    <aside className={cn(
      "flex flex-col border-r border-border bg-card",
      overlay
        ? "fixed inset-y-0 left-0 z-50 w-[300px] max-w-[85vw] shadow-2xl animate-[fadeIn_.12s_ease]"
        : "w-[300px] shrink-0",
    )}>
      <div className="flex items-center justify-between px-3 py-3 border-b border-border">
        <h2 className="text-sm font-bold text-foreground">需求</h2>
        <div className="flex items-center gap-1">
          {order.length > 0 && (
            <button
              onClick={resetSorting}
              title="恢复默认顺序（按创建时间）"
              className="text-[11px] text-muted-foreground hover:text-brand underline-offset-2 hover:underline mr-1"
            >
              重置排序
            </button>
          )}
          {/* 回到工作台概览：选中需求后，首页看板需要一个明确可达的入口 */}
          {onBackToOverview && (
            <Button size="icon" variant="ghost" onClick={onBackToOverview}
              title="返回工作台概览" aria-label="返回工作台概览">
              <LayoutDashboard className="h-4 w-4" />
            </Button>
          )}
          {/* 回收站：归档是软删，必须有 UI 入口把需求找回来，否则等于数据丢失 */}
          {onOpenRecycleBin && (
            <Button size="icon" variant="ghost" onClick={onOpenRecycleBin}
              title="回收站（恢复已归档需求）" aria-label="回收站">
              <Archive className="h-4 w-4" />
            </Button>
          )}
          <Button size="icon" variant="ghost" className="text-brand" onClick={onNew} title="新建需求">
            <Plus className="h-4.5 w-4.5" />
          </Button>
          <button onClick={onToggle} className="text-muted-foreground hover:text-foreground p-1" title="收起">
            <ChevronLeft className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* 筛选态与列表解耦：搜索框 + 筛选胶囊作为固定头部（不随列表滚动）；
          胶囊改为紧凑横向滚动条，避免 flex-wrap 换行吃掉纵向空间、也避免需求多时拥挤。 */}
      <div className="px-3 py-2.5 space-y-2 border-b border-border">
        <div className="relative">
          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted-foreground" />
          <Input
            value={q}
            onChange={(e) => { setQ(e.target.value); setLimit(40); }}
            placeholder="搜索需求标题…"
            autoFocus={focusSearch}
            className="pl-8 h-8 text-[13px]"
          />
        </div>
        {/* 滚动条用非 layer 的 .scrollbar-none 隐藏：utilities 层的任意属性赢不过全局滚动条规则 */}
        <div className="flex gap-1.5 overflow-x-auto scrollbar-none pb-0.5 -mx-0.5 px-0.5">
          {FILTERS.map((f) => (
            <button
              key={f.key}
              onClick={() => { setFilter(f.key); setLimit(40); }}
              className={cn(
                "shrink-0 whitespace-nowrap px-2.5 py-1 rounded-full text-[11px] font-semibold transition border",
                filter === f.key
                  ? "bg-brand text-brand-foreground border-brand"
                  : "bg-muted text-muted-foreground border-transparent hover:border-border"
              )}
            >
              {f.label} <span className={cn(
                "ml-0.5",
                counts[f.key as keyof typeof counts] > 0 ? "opacity-70" : "opacity-40"
              )}>{counts[f.key as keyof typeof counts]}</span>
            </button>
          ))}
        </div>
      </div>

      {/* 列表区域：独立纵向滚动容器（flex-1），筛选头部已固定在上，需求多时只滚这里、不卡主区 */}
      <div className="flex-1 overflow-y-auto thin-scroll px-2 py-2">
        {/* 空列表要区分两种成因：一条需求都没有（引导新建）vs 被搜索 / 筛选清空（给清除入口）。
            此前两者共用「没有匹配的需求」，新库用户会以为数据丢了、也找不到下一步动作。 */}
        {shown.length === 0 && (
          <div className="flex flex-col items-center justify-center px-3 py-10 text-center text-muted-foreground">
            <FileText className="h-8 w-8 mb-2 opacity-30" />
            {summaries.length === 0 ? (
              <>
                <p className="text-xs font-semibold text-foreground">还没有需求</p>
                <p className="mt-1 text-[11px] leading-relaxed">新建一个需求，按可编排的阶段管道逐级推进</p>
                <Button size="sm" variant="outline" className="mt-3" onClick={onNew}>
                  <Plus className="h-3.5 w-3.5" /> 新建需求
                </Button>
              </>
            ) : (
              <>
                <p className="text-xs font-semibold text-foreground">当前筛选下没有需求</p>
                <p className="mt-1 text-[11px] leading-relaxed">
                  {q.trim() ? `没有标题包含「${q.trim()}」的需求` : "试着换个状态筛选"}
                </p>
                <button
                  type="button"
                  onClick={() => { setQ(""); setFilter("all"); setLimit(40); }}
                  className="mt-2 text-[12px] font-semibold text-brand hover:underline"
                >
                  清除筛选条件
                </button>
              </>
            )}
          </div>
        )}
        <div className="space-y-1.5">
          {shown.map((s) => {
            const active = s.id === selectedId;
            // 正在加载这条需求：卡片先亮起 + 标题旁转圈，让点击在下一帧就有回应。
            // 与 active 分开判定：selectedId 在拿到代码库列表时（约 2ms）就切过去，而阶段总览
            // 还要再等 100~300ms —— 那段"已选中但还没内容"的窗口正是用户以为没点中的时候。
            const pending = s.id === pendingId;
            const exec = execOf(s);
            const em = EXEC_META[exec.key];
            // 管道定义摘要：后端 summary 一次返回，老数据缺字段时回落到 total
            const digest = s.pipeline ?? {
              total: s.total, custom_count: 0, disabled_count: 0, labels: [],
            };
            const labels = digest.labels;
            // 当前所处阶段：第一个尚未确认的阶段即「当前」；全部完成则为「已完成」
            const currentStageName = labels.length && s.confirmed < labels.length
              ? labels[s.confirmed]
              : (s.total > 0 && s.confirmed >= s.total ? "已完成" : "未开始");
            const isDragSource = dragId === s.id;
            const menuOpen = menuId === s.id;
            // 元信息：时间 / AI 素材 / 代码库数量 / 协作者 / 待确认卡点
            const cbNames = codebaseNamesById?.[s.id] ?? [];
            const collaboratorIds = s.collaborators ?? [];
            const collaboratorNames = collaboratorIds.map((cid) => {
              const u = userMap.get(cid);
              return u?.display_name || u?.username || cid || "?";
            });
            const aiReady = !!aiReadyIds?.has(s.id);
            // 卡片「⋯」菜单：内容编辑与配置是两个独立入口（前者进主区视图、后者开轻量弹窗），
            // 再加低频的重置 / 放大。编排已固定为右上角常驻小图标，关联代码库管理移入「放大查看」详情。
            const menuItems: MenuEntry[] = [
              ...(onEdit ? [{ key: "edit", label: "编辑内容", title: "编辑内容：在主区编辑标题 / 正文 / 引用", icon: <Pencil className="h-3.5 w-3.5" />, onClick: () => onEdit(s.id) }] : []),
              ...(onConfigure ? [{ key: "configure", label: "需求配置", title: "需求配置：协作人 / 属性 / 代码库 / 状态", icon: <Settings2 className="h-3.5 w-3.5" />, onClick: () => onConfigure(s.id) }] : []),
              ...(onReset ? [{ key: "reset", label: "重置需求", title: "重置需求：清空全部产出，状态回到未开始", icon: <Eraser className="h-3.5 w-3.5" />, danger: true, onClick: () => onReset(s.id) }] : []),
              { key: "preview", label: "放大查看", title: "放大查看：遮罩层放大预览需求卡片（含关联代码库管理）", icon: <Maximize2 className="h-3.5 w-3.5" />, onClick: () => setPreviewId(s.id) },
            ];
            return (
              <div
                key={s.id}
                onClick={() => onSelect(s.id)}
                onDragOver={(e) => {
                  if (dragId && dragId !== s.id) {
                    e.preventDefault();
                    e.dataTransfer.dropEffect = "move";
                    if (dragOverId !== s.id) setDragOverId(s.id);
                  }
                }}
                onDragLeave={() => { if (dragOverId === s.id) setDragOverId(null); }}
                onDrop={(e) => {
                  e.preventDefault();
                  const from = e.dataTransfer.getData("text/plain") || dragId;
                  if (from && from !== s.id) {
                    // 基于「全量需求」重排，使隐藏（搜索 / 筛选）下的相对顺序也保持正确
                    const full = applyOrder(summaries, order).map((x) => x.id);
                    const next = moveId(full, from, s.id);
                    setOrder(next);
                    saveOrder(next);
                  }
                  setDragId(null);
                  setDragOverId(null);
                }}
                className={cn(
                  "group relative w-full rounded-xl border transition cursor-pointer",
                  active || pending
                    ? "bg-select border-brand/45 shadow-[0_2px_10px_-4px_rgba(59,130,246,.32)]"
                    : "bg-card border-transparent hover:border-border hover:bg-muted/60",
                  isDragSource && "opacity-60",
                  dragOverId === s.id && dragId && dragId !== s.id && "ring-2 ring-brand/50",
                )}
              >
                {/* 选中态：左侧 4px 主色竖条（在圆角内收 8px，不顶到边框棱角） */}
                {(active || pending) && (
                  <span aria-hidden className="absolute left-0 top-2 bottom-2 z-20 w-1 rounded-r-full bg-brand" />
                )}
                {/* 键盘可达的「选中」按钮：铺底覆盖整卡，提供焦点环与屏幕阅读器标签；
                    避免「role=button 容器套按钮」的非法嵌套——本层为空，不包裹任何交互控件 */}
                <button
                  type="button"
                  aria-label={`选择需求：${s.name}`}
                  onClick={(e) => { e.stopPropagation(); onSelect(s.id); }}
                  onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(s.id); } }}
                  className="absolute inset-0 z-0 rounded-xl cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-brand/50"
                />
                {/* 可见内容层（置于铺底按钮之上） */}
                <div className="relative z-10 px-3 py-2.5 pl-3.5">
                  {/* 第一行：标题（左）+ 右上角常驻「编排」小图标与低频操作（右）。
                      之前操作簇是 absolute 悬浮，会盖住右上角状态徽标；现在改成 flex 内排版，
                      状态徽标下移到第二行，彻底消除重叠。 */}
                  <div className="flex items-start justify-between gap-1">
                    <div className="min-w-0 flex-1">
                      <div className="flex min-w-0 items-center gap-1.5">
                        {pending && (
                          <Loader2
                            className="h-3 w-3 shrink-0 animate-spin text-brand"
                            aria-label="正在加载该需求的阶段进度"
                          />
                        )}
                        <div
                          className={cn("truncate text-[13px] leading-snug min-w-0", active ? "font-bold text-brand-strong" : "font-semibold text-foreground")}
                          title={s.name}
                        >
                          {s.name}
                        </div>
                      </div>
                    </div>
                    <div data-card-menu className="flex shrink-0 items-center gap-0.5 -mr-1 -mt-0.5">
                      {/* 编排：高频操作 → 常驻小图标（低对比但可见），hover 加深 */}
                      {onCustomizePipeline && (
                        <button
                          type="button"
                          title="流程编排：查看 / 调整该需求的管道定义（顺序 · 启停 · 自定义阶段）"
                          aria-label="流程编排"
                          onClick={(e) => { e.stopPropagation(); onCustomizePipeline(s.id); }}
                          className="flex h-6 w-6 items-center justify-center rounded-md text-fg-3 transition hover:bg-brand/10 hover:text-brand"
                        >
                          <GitBranch className="h-3.5 w-3.5" />
                        </button>
                      )}
                      <button
                        type="button"
                        title="拖拽排序"
                        aria-label="拖拽排序"
                        draggable
                        onDragStart={(e) => {
                          e.dataTransfer.setData("text/plain", s.id);
                          e.dataTransfer.effectAllowed = "move";
                          setDragId(s.id);
                        }}
                        onDragEnd={() => { setDragId(null); setDragOverId(null); }}
                        onClick={(e) => e.stopPropagation()}
                        className={cn(
                          "flex h-6 w-6 items-center justify-center rounded-md text-fg-3 transition hover:bg-brand/10 hover:text-brand cursor-grab active:cursor-grabbing",
                          active ? "opacity-70" : "opacity-0 group-hover:opacity-70 focus:opacity-100",
                        )}
                      >
                        <GripVertical className="h-3.5 w-3.5" />
                      </button>
                      <button
                        type="button"
                        title="更多操作"
                        aria-label="更多操作"
                        aria-haspopup="menu"
                        aria-expanded={menuOpen}
                        onClick={(e) => { e.stopPropagation(); setMenuId(menuOpen ? null : s.id); }}
                        className={cn(
                          "flex h-6 w-6 items-center justify-center rounded-md text-fg-3 transition hover:bg-brand/10 hover:text-brand",
                          active ? "opacity-70" : "opacity-0 group-hover:opacity-70 focus:opacity-100",
                        )}
                      >
                        <MoreVertical className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>

                  {/* 第二行：状态（彩色圆点 + 文字）+ 紧凑时间 + ✨AI / 📦N / 👥N 徽标 + 卡点。
                      状态从右上挪到这里，用四态同色编码；时间改用短格式，省横向空间。 */}
                  {/* 不用 overflow-hidden：📦 的 Hover 浮层是 absolute，会被裁掉。
                      改用 flex-wrap，徽标多时自然折行，卡片略高但不丢信息、浮层也能溢出卡片。 */}
                  <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-1">
                    <span
                      title={`阶段：${currentStageName} · 执行状态：${exec.label}（${s.confirmed}/${s.total}）`}
                      className={cn("inline-flex shrink-0 items-center gap-1 rounded-full border px-1.5 py-0.5 text-[11px] font-semibold", em.chip)}
                    >
                      <span className={cn("h-2 w-2 shrink-0 rounded-full", em.dot)} />
                      <span className={em.text}>{exec.label}</span>
                    </span>
                    <span className="shrink-0 text-[11px] tabular-nums text-fg-3" title={fmtDate(s.created_at)}>
                      {fmtShortDate(s.created_at)}
                    </span>
                    {aiReady && (
                      <span
                        title="已关联需求文档 / 引用或已有 AI 产出，可运行 AI 阶段生成"
                        aria-label="已关联 AI，可运行"
                        className="inline-flex shrink-0 items-center gap-0.5 rounded border border-brand/20 bg-brand/[0.07] px-1 py-0.5 text-[11px] font-bold text-brand"
                      >
                        <Sparkles className="h-2.5 w-2.5" /> AI
                      </span>
                    )}
                    {/* 关联代码库：只显示数量，Hover 出名称列表；点开进入详情（管理在详情里） */}
                    {cbNames.length > 0 && (
                      <span className="group/cb relative shrink-0" data-card-menu>
                        <button
                          type="button"
                          title={`关联代码库 ${cbNames.length} 个：\n${cbNames.map((n) => "· " + n).join("\n")}\n（点击进入详情管理）`}
                          aria-label={`关联代码库 ${cbNames.length} 个：${cbNames.join("、")}`}
                          onClick={(e) => { e.stopPropagation(); setPreviewId(s.id); }}
                          className="inline-flex items-center gap-0.5 rounded border border-border bg-muted px-1 py-0.5 text-[11px] font-semibold text-fg-2 transition hover:border-brand/30 hover:text-brand"
                        >
                          <Package className="h-2.5 w-2.5" /> {cbNames.length}
                        </button>
                        {/* Hover 名称列表：向上展开（bottom-full）避免盖住下方相邻卡片的数据；
                            pointer-events-none 不挡卡片点击，z-50 压过相邻卡片 */}
                        <span className="pointer-events-none absolute left-0 bottom-full z-50 mb-1 hidden w-max max-w-[220px] rounded-lg border border-border bg-popover px-2 py-1.5 text-[11px] leading-relaxed text-foreground shadow-card group-hover/cb:block">
                          <span className="mb-0.5 block font-semibold text-fg-2">关联代码库 · {cbNames.length}</span>
                          {cbNames.map((n, i) => <span key={`${n}-${i}`} className="block truncate">· {n}</span>)}
                        </span>
                      </span>
                    )}
                    {/* 人称精简：头像栈改为「👥 N」紧凑徽标，完整名单放 title；放大预览仍展示头像 */}
                    {collaboratorIds.length > 0 && (
                      <span
                        title={`协作者：${collaboratorNames.join("、")}`}
                        className="inline-flex shrink-0 items-center gap-0.5 text-[11px] font-semibold text-fg-3"
                      >
                        <Users className="h-2.5 w-2.5" /> {collaboratorIds.length}
                      </span>
                    )}
                    {(s.pending_count ?? 0) > 0 && (
                      <span
                        title={`${s.pending_count} 项待确认事项未处理（未确认阶段）`}
                        className="shrink-0 rounded bg-warn-soft px-1 py-0.5 text-[11px] font-semibold text-warn"
                      >
                        待确认{s.pending_count}
                      </span>
                    )}
                  </div>

                  {/* 卡片不展示流程信息（阶段数 / 圆点链路 / n/total / 自定义数 / 停用数）。
                      管道细节统一收进右上角「流程编排」入口与「放大查看」详情，避免卡片信息过载；
                      状态行仍保留执行状态（含阶段名与 n/total 的 hover 说明）。 */}
                </div>

                {/* 「⋯」下拉菜单：只保留低频操作（编辑 / 重置 / 放大查看）。
                    编排已常驻、代码库管理移入详情，避免同一动作在卡片上重复出现。 */}
                {menuOpen && (
                  <div
                    role="menu"
                    data-card-menu
                    className="absolute right-1 top-8 z-40 w-40 rounded-xl border border-border bg-popover shadow-card p-1 animate-[fadeIn_.12s_ease]"
                  >
                    {menuItems.map((it) => (
                      <button
                        key={it.key}
                        role="menuitem"
                        title={it.title}
                        onClick={(e) => { e.stopPropagation(); it.onClick(); setMenuId(null); }}
                        className={cn(
                          "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[12px] font-medium transition hover:bg-muted",
                          it.danger ? "text-bad hover:bg-bad-soft" : "text-foreground/90",
                        )}
                      >
                        {it.icon}
                        <span>{it.label}</span>
                      </button>
                    ))}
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

      {/* 需求卡片「放大查看」遮罩层：把卡片级信息重排成可读的详情页。
          设计口径：①副标题讲需求事实，不讲 UI 自己；②进度 / 管道两列分组，数值用 24px 建立层级；
          ③阶段链改 chip，长流程不再挤成一串纯文本；④主操作固定 footer，长内容不必滚到底；
          ⑤状态一律「色点 + 文字」，进度条补 ARIA，协作者独立成区且带姓名。 */}
      <Modal
        open={!!pv}
        onClose={() => setPreviewId(null)}
        title={pv ? pv.name : ""}
        description={pv ? [
          `已确认 ${pv.confirmed}/${pv.total}`,
          fmtDate(pv.created_at) ? `${fmtDate(pv.created_at)} 创建` : "",
        ].filter(Boolean).join(" · ") : ""}
        width="max-w-3xl"
        footer={pv && (
          <Button size="sm" variant="primary" onClick={() => { setPreviewId(null); onSelect(pv.id); }}>
            进入处理
          </Button>
        )}
      >
        {pv && (() => {
          const digest = pv.pipeline ?? { total: pv.total, custom_count: 0, disabled_count: 0, labels: [] as string[] };
          const pct = pv.total > 0 ? Math.round((pv.confirmed / pv.total) * 100) : 0;
          const exec = execOf(pv);
          const em = EXEC_META[exec.key];
          const pvCbNames = codebaseNamesById?.[pv.id] ?? [];
          const pvAiReady = !!aiReadyIds?.has(pv.id);
          return (
            <div className="space-y-4 animate-[zoomIn_.18s_ease]">
              {/* 概览：状态 / AI 素材 / 卡点，同一行同一套 12px 胶囊语言 */}
              <div className="flex flex-wrap items-center gap-2">
                {/* 状态只有一处口径：四态圆点 + 文字，不再与「已完成」标签并存自相矛盾 */}
                <span className={cn("inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[12px] font-semibold", em.chip)}>
                  <span className={cn("h-2 w-2 rounded-full", em.dot)} />
                  <span className={em.text}>{exec.label}</span>
                </span>
                {pvAiReady && (
                  <span title="已关联需求文档 / 引用或已有 AI 产出，可运行 AI 阶段生成"
                    className="inline-flex items-center gap-1 rounded-md border border-brand/20 bg-brand/[0.07] px-2 py-1 text-[11px] font-semibold text-brand">
                    <Sparkles className="h-3 w-3" /> AI 可运行
                  </span>
                )}
                {(pv.stale_count ?? 0) > 0 && (
                  <span className="rounded-md bg-bad-soft px-2 py-1 text-[11px] font-semibold text-bad" title="需重跑（上游 / 需求文档已变更）">
                    重跑 {pv.stale_count}
                  </span>
                )}
                {(pv.pending_count ?? 0) > 0 && (
                  <span className="rounded-md bg-warn-soft px-2 py-1 text-[11px] font-semibold text-warn" title="有待确认事项未处理">
                    待确认 {pv.pending_count}
                  </span>
                )}
              </div>

              {/* 主区两列：进度与管道各占一卡，窄屏自动退化为单列 */}
              <div className="grid gap-4 sm:grid-cols-2">
                <section className="rounded-xl border border-border p-4">
                  <h4 className="text-[12px] font-semibold text-fg-2">阶段确认进度</h4>
                  <div className="mt-2 flex items-baseline gap-2">
                    <span className="text-2xl font-semibold tabular-nums text-foreground">{pct}<span className="text-base">%</span></span>
                    <span className="text-[12px] tabular-nums text-fg-2">{pv.confirmed}/{pv.total}（{pct}%）</span>
                  </div>
                  <div
                    role="progressbar" aria-label="阶段确认进度"
                    aria-valuenow={pv.confirmed} aria-valuemin={0} aria-valuemax={pv.total}
                    className="mt-3 h-2.5 w-full overflow-hidden rounded-full bg-muted"
                  >
                    <div className="h-full rounded-full bg-brand transition-all" style={{ width: `${pct}%` }} />
                  </div>
                </section>

                <section className="rounded-xl border border-brand/20 bg-brand/[0.04] p-4">
                  <h4 className="text-[12px] font-semibold text-fg-2">流程管道</h4>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <span className="text-2xl font-semibold tabular-nums text-brand">{digest.total} 阶段</span>
                    {digest.custom_count > 0 && (
                      <span className="rounded bg-brand/15 px-1.5 py-0.5 text-[11px] font-semibold text-brand">自定义{digest.custom_count}</span>
                    )}
                    {digest.disabled_count > 0 && (
                      <span className="inline-flex items-center gap-0.5 rounded bg-muted px-1.5 py-0.5 text-[11px] font-semibold text-fg-2">
                        <EyeOff className="h-3 w-3" /> 停用{digest.disabled_count}
                      </span>
                    )}
                  </div>
                  <div className="mt-3 flex flex-wrap items-center gap-1">
                    {digest.labels.length ? digest.labels.map((label, i) => (
                      <span key={`${label}-${i}`} className="inline-flex items-center gap-1">
                        {i > 0 && <ChevronRight className="h-3 w-3 text-fg-3" />}
                        <span className="rounded-md border border-border bg-card px-2 py-0.5 text-[11px] text-foreground/85">{label}</span>
                      </span>
                    )) : <span className="text-[12px] text-fg-3">默认流程</span>}
                  </div>
                </section>
              </div>

              {/* 关联代码库：详情里给出完整名称 + 管理入口（卡片只显示数量） */}
              <section className="rounded-xl border border-border p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h4 className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-foreground">
                    <Package className="h-3.5 w-3.5 text-brand" /> 关联代码库
                    <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] tabular-nums text-fg-2">{pvCbNames.length}</span>
                  </h4>
                  {onOpenCodebases && (
                    <Button size="sm" variant="outline" title="打开该需求的「需求配置」弹窗，在关联代码库区块中维护绑定"
                      onClick={() => { setPreviewId(null); onOpenCodebases(pv.id); }}>
                      <Code2 className="h-3.5 w-3.5" /> 管理关联代码库
                    </Button>
                  )}
                </div>
                {pvCbNames.length > 0 ? (
                  <div className="mt-3 flex flex-wrap gap-1.5">
                    {pvCbNames.map((n, i) => (
                      <span key={`${n}-${i}`} className="rounded-md border border-border bg-muted/60 px-2 py-1 text-[11px] text-foreground/80">{n}</span>
                    ))}
                  </div>
                ) : (
                  <p className="mt-3 text-[12px] leading-relaxed text-fg-3">尚未绑定代码库。可在需求编辑中添加，供评审 / 构建阶段采集真实代码。</p>
                )}
              </section>

              {/* 协作者：独立成区，头像 + 可见姓名，不再与卡点标记混排 */}
              {pv.collaborators && pv.collaborators.length > 0 && (
                <section className="rounded-xl border border-border p-4">
                  <h4 className="text-[12px] font-semibold text-foreground">
                    协作者 <span className="font-normal text-fg-3">· {pv.collaborators.length} 人</span>
                  </h4>
                  <div className="mt-3 flex flex-wrap gap-2">
                    {pv.collaborators.slice(0, 6).map((cid) => {
                      const u = userMap.get(cid);
                      const name = u?.display_name || u?.username || cid || "?";
                      return (
                        <span key={cid} className="inline-flex items-center gap-1.5 rounded-full border border-border bg-muted/50 py-1 pl-1 pr-2.5 text-[11px] text-foreground">
                          <span title={name} className="flex h-6 w-6 items-center justify-center rounded-full bg-brand/15 text-[11px] font-semibold text-brand">
                            {name.slice(0, 1)}
                          </span>
                          {name}
                        </span>
                      );
                    })}
                    {pv.collaborators.length > 6 && (
                      <span className="self-center text-[11px] text-fg-3">+{pv.collaborators.length - 6}</span>
                    )}
                  </div>
                </section>
              )}
            </div>
          );
        })()}
      </Modal>
    </aside>
  );
}
