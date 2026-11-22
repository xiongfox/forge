import React, { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { cn } from "../lib/utils";
import { normalizeSharedScope, shareScopeOption } from "../lib/stageForm";
import { X, Search, Plus, AlertTriangle } from "lucide-react";
import {
  SKILL_NAME_RE, describeSkill, skillMatches,
} from "../lib/skillCatalog";

/**
 * forge 基础组件层 · 设计系统落地处
 *
 * 全站所有页面共用这一层，因此「控件一致性」只需在这里收口一次：
 * - 圆角：控件 8px、容器 12px、浮层 16px；不再出现同一按钮不同圆角。
 * - 字重：只用 400 / 500；标题靠字号与留白建立层级，不靠堆叠 bold。
 * - 颜色：一律走 index.css 的语义 token，禁止写 Tailwind 默认色阶。
 * - 状态：StatusBadge 恒为「色点 + 文字」，满足 WCAG 1.4.1 不只靠颜色传达信息。
 * - 焦点：由 index.css 的全局 :focus-visible 统一提供 2px 主色环。
 */

// ---------- Button ----------
type BtnVariant = "primary" | "outline" | "ghost" | "destructive" | "ok";
type BtnSize = "xs" | "sm" | "md" | "icon";

const BTN_VARIANT: Record<BtnVariant, string> = {
  // 圆角统一由 Button 基类给出，variant 只负责配色，避免主按钮与次按钮形状不一致
  primary: "bg-brand text-brand-foreground hover:bg-brand-strong shadow-sm",
  outline: "border border-border bg-card hover:bg-muted text-foreground",
  ghost: "hover:bg-muted text-muted-foreground",
  destructive: "bg-bad text-white hover:opacity-90 shadow-sm",
  ok: "bg-ok text-white hover:opacity-90 shadow-sm",
};
// 高度三档语义：md=36 主操作、sm=32 次操作、xs=24 密集行内（表格/摘要条/chip 容器内）。
// 组件里手写的裸 button 若处于行内密集场景，优先用 xs 而不是再叠一套 py 计算。
const BTN_SIZE: Record<BtnSize, string> = {
  xs: "h-6 min-w-6 px-2 text-[11px] rounded-md",
  sm: "h-8 min-w-8 px-3 text-xs",
  md: "h-9 px-4 text-sm",
  // 图标按钮放大到 36px，接近 44px 触控目标下限，同时不撑破密集工具栏
  icon: "h-9 w-9 p-0",
};

export function Button({
  variant = "outline", size = "md", className, disabled, loading, children, ...rest
}: {
  variant?: BtnVariant; size?: BtnSize; className?: string; disabled?: boolean;
  /** busy 态：内置 Spinner + 自动禁用，避免各业务组件再各写一套 Loader2 / 重入锁 */
  loading?: boolean;
  children: ReactNode;
} & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      className={cn(
        "inline-flex items-center justify-center gap-1.5 rounded-lg font-medium transition-colors duration-150",
        "disabled:opacity-45 disabled:cursor-not-allowed disabled:pointer-events-none active:scale-[.98]",
        BTN_VARIANT[variant], BTN_SIZE[size], className
      )}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      {...rest}
    >
      {loading && <Spinner className="h-3.5 w-3.5" />}
      {children}
    </button>
  );
}

// ---------- Card ----------
export function Card({ className, children, ...rest }: {
  className?: string; children: ReactNode;
} & React.HTMLAttributes<HTMLDivElement>) {
  return <div className={cn("rounded-xl border border-border bg-card shadow-sm", className)} {...rest}>{children}</div>;
}
export function CardHeader({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("px-4 py-3 border-b border-border", className)}>{children}</div>;
}
export function CardBody({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("p-4", className)}>{children}</div>;
}

// ---------- Badge ----------
/** 语义徽标色档；不传 variant 时不附加配色，兼容既有调用点自带的 className。 */
export type BadgeTone = "neutral" | "brand" | "ok" | "info" | "warn" | "bad" | "pending";
const BADGE_TONE: Record<BadgeTone, string> = {
  neutral: "bg-muted text-muted-foreground border border-border",
  brand: "bg-brand/10 text-brand border border-brand/20",
  ok: "bg-ok-soft text-ok-text border border-ok-line",
  info: "bg-info-soft text-info-text border border-info-line",
  warn: "bg-warn-soft text-warn-text border border-warn-line",
  bad: "bg-bad-soft text-bad-text border border-bad-line",
  pending: "bg-pending-soft text-pending-text border border-pending-line",
};

export function Badge({
  className, children, title, tone,
}: {
  className?: string; children: ReactNode; title?: string; tone?: BadgeTone;
}) {
  return (
    <span title={title} className={cn(
      "inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-medium leading-4",
      tone ? BADGE_TONE[tone] : "", className,
    )}>
      {children}
    </span>
  );
}

/** 自定义阶段的「共享范围」徽标：三态统一表达，编排页列表与治理台共用，
 *  旧数据只有 shared bool 时由 normalizeSharedScope 归一化（不擅自扩大可见范围）。 */
export function ShareScopeBadge({ value }: {
  value?: { shared?: boolean | null; shared_scope?: string | null } | null;
}) {
  const opt = shareScopeOption(normalizeSharedScope(value));
  return <Badge tone={opt.tone} title={opt.hint}>{opt.short}</Badge>;
}

// ---------- 状态徽标（色点 + 文字，单一状态表达）----------
export type StatusTone = "confirmed" | "running" | "draft" | "stale" | "pending";

/** 与 lib/stageView.ts 的 FlowStatus 同名同序；图例、列表、卡片共用。 */
const STATUS_TONE_CLASS: Record<StatusTone, string> = {
  confirmed: "bg-ok-soft text-ok-text border-ok-line",
  running: "bg-info-soft text-info-text border-info-line",
  draft: "bg-warn-soft text-warn-text border-warn-line",
  stale: "bg-bad-soft text-bad-text border-bad-line",
  pending: "bg-pending-soft text-pending-text border-pending-line",
};
const STATUS_DOT_CLASS: Record<StatusTone, string> = {
  confirmed: "bg-ok-line",
  running: "bg-info-line animate-pulse",
  draft: "bg-warn-line",
  stale: "bg-bad-line",
  pending: "bg-pending-line",
};

export function StatusBadge({
  status, label, count, className,
}: {
  status: StatusTone;
  /** 文字标签：必填，保证灰度 / 色弱环境下状态仍可读 */
  label: string;
  count?: number;
  className?: string;
}) {
  return (
    <span className={cn(
      "inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-medium leading-4",
      STATUS_TONE_CLASS[status], className,
    )}>
      <span className={cn("h-1.5 w-1.5 shrink-0 rounded-full", STATUS_DOT_CLASS[status])} />
      {label}{count !== undefined && count > 0 ? ` ${count}` : ""}
    </span>
  );
}

/** 独立色点：用于必须极紧凑的行内位置，但必须配 title 提供等价文字。 */
export function StatusDot({ status, label, className }: {
  status: StatusTone; label: string; className?: string;
}) {
  return (
    <span
      role="img"
      aria-label={`进度：${label}`}
      title={`进度：${label}`}
      className={cn("h-1.5 w-1.5 shrink-0 rounded-full", STATUS_DOT_CLASS[status], className)}
    />
  );
}

// ---------- 辅助文本 / 提示条 ----------
export function Hint({ className, children }: { className?: string; children: ReactNode }) {
  return <p className={cn("text-[11px] leading-relaxed text-fg-3", className)}>{children}</p>;
}

const CALLOUT_TONE = {
  info: "border-info-line/40 bg-info-soft text-info-text",
  ok: "border-ok-line/40 bg-ok-soft text-ok-text",
  warn: "border-warn-line/50 bg-warn-soft text-warn-text",
  bad: "border-bad-line/40 bg-bad-soft text-bad-text",
} as const;

/** 条件性引导条：图标 + 说明 + 可选操作区，替代原先散落的裸色块。 */
export function Callout({
  tone = "info", icon, children, action, className,
}: {
  tone?: keyof typeof CALLOUT_TONE;
  icon?: ReactNode;
  children: ReactNode;
  action?: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn(
      "flex items-center justify-between gap-3 rounded-lg border px-3 py-2 text-[12px] leading-relaxed",
      CALLOUT_TONE[tone], className,
    )}>
      <div className="flex min-w-0 items-start gap-2">
        {icon && <span className="mt-0.5 shrink-0">{icon}</span>}
        <span className="min-w-0">{children}</span>
      </div>
      {action && <div className="shrink-0">{action}</div>}
    </div>
  );
}

// ---------- Input / Textarea ----------
export function Input({ className, ...rest }: { className?: string } & React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      className={cn(
        "h-9 w-full rounded-lg border border-input bg-card px-3 text-sm outline-none",
        "focus:border-brand focus-visible:ring-2 focus-visible:ring-ring transition-colors duration-150",
        className
      )}
      {...rest}
    />
  );
}
export function Textarea({ className, ...rest }: { className?: string } & React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return (
    <textarea
      className={cn(
        "w-full rounded-lg border border-input bg-card px-3 py-2 text-sm outline-none",
        "focus:border-brand focus-visible:ring-2 focus-visible:ring-ring transition-colors duration-150 resize-y",
        className
      )}
      {...rest}
    />
  );
}

// ---------- Spinner ----------
export function Spinner({ className }: { className?: string }) {
  return <span role="status" aria-label="加载中" className={cn("inline-block h-4 w-4 animate-spin rounded-full border-2 border-brand border-t-transparent", className)} />;
}

// ---------- Modal ----------
// 全局弹窗栈：一次 Esc 曾同时关掉命令面板与底层弹窗（每个 Modal 各自挂 window keydown）；
// 现在只有栈顶响应 Esc / Tab 陷阱，App 的全局快捷键也据此让位。
let modalSeq = 0;
const modalStack: number[] = [];
export function hasOpenModal(): boolean { return modalStack.length > 0; }

export function Modal({
  open, onClose, title, description, children, footer, actions, width = "max-w-lg",
}: {
  open: boolean; onClose: () => void; title: string; description?: string;
  children: ReactNode; footer?: ReactNode;
  actions?: ReactNode;   // 头部右侧操作区（关闭按钮左侧），如「下载」按钮
  width?: string;
}) {
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement>(null);
  // onClose 常写成内联箭头函数：放进 ref 才能让 effect 只在 open 变化时运行，
  // 否则每次父级渲染都会重跑「焦点归还 + 重新聚焦」，键盘焦点被反复抢走。
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    const token = ++modalSeq;
    modalStack.push(token);
    const restoreTo = document.activeElement as HTMLElement | null;
    const FOCUSABLE =
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
    const focusables = () => Array.from(
      panelRef.current?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? []
    ).filter((el) => el.getClientRects().length > 0);
    const onKey = (e: KeyboardEvent) => {
      // 多弹窗叠加：只有栈顶响应，避免一次 Esc 关掉两层
      if (modalStack[modalStack.length - 1] !== token) return;
      if (e.key === "Escape") { onCloseRef.current(); return; }
      if (e.key !== "Tab") return;
      const items = focusables();
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      const inside = !!panelRef.current?.contains(active);
      if (e.shiftKey && (!inside || active === first)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (!inside || active === last)) { e.preventDefault(); first.focus(); }
    };
    window.addEventListener("keydown", onKey);
    // 打开时把焦点移进弹窗，否则 Tab 仍从底层三栏开始（键盘主链路断裂的根因之一）
    const raf = requestAnimationFrame(() => { focusables()[0]?.focus(); });
    return () => {
      window.removeEventListener("keydown", onKey);
      cancelAnimationFrame(raf);
      const i = modalStack.lastIndexOf(token);
      if (i >= 0) modalStack.splice(i, 1);
      // 关闭后归还焦点，键盘用户不会掉回页面开头
      restoreTo?.focus?.();
    };
  }, [open]);
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-overlay p-4 animate-[fadeIn_.15s_ease]">
      <div
        ref={panelRef}
        role="dialog" aria-modal="true" aria-labelledby={titleId}
        className={cn("w-full rounded-2xl border border-border bg-card shadow-2xl flex flex-col max-h-[90vh]", width)}
      >
        <div className="flex items-start justify-between gap-3 px-5 pt-4 pb-3 border-b border-border">
          <div className="min-w-0">
            <h3 id={titleId} className="text-base font-medium text-foreground">{title}</h3>
            {description && <p className="text-xs text-fg-3 mt-1 leading-relaxed">{description}</p>}
          </div>
          <div className="flex items-center gap-1 shrink-0">
            {actions}
            <button onClick={onClose} aria-label="关闭" title="关闭（Esc）"
              className="rounded-md p-1.5 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors">
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>
        <div className="px-5 py-4 overflow-auto thin-scroll flex-1">{children}</div>
        {footer && <div className="px-5 py-3 border-t border-border flex justify-end gap-2">{footer}</div>}
      </div>
    </div>
  );
}

// ---------- 技能关联选择器 ----------
/**
 * 需求级「阶段定制」与管理员「阶段模板管理」曾各写一套技能交互：
 * 前者是一次性 <select>（选完即清空、看不到全貌），后者是纯 textarea 手打目录名。
 * 这里收口成同一个控件：可搜索候选、逐项健康状态、键盘可达、允许自定义名称。
 *
 * 健康数据由需求级 override 接口返回；模板层只写内容字段、后端不校验技能名，
 * 因此 available / invalid / incompatible 均为可选——没有清单时退化为自由输入，
 * 不会假装具备校验能力。
 *
 * 功能说明来自 lib/skillCatalog.ts（各 SKILL.md 的中文摘要）：已选项与候选项都直接写明
 * 「这个技能能做什么」，并允许用中文功能词检索；中文词不会被当成目录名自由添加。
 */
export interface SkillIssue { skill: string; missing_tools: string[] }

const SKILL_INPUT =
  "h-9 w-full rounded-lg border border-input bg-card pr-3 text-[12px] " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring";

/** 整行状态色：已选技能从「一堆 chip」改成可读的说明行，健康标签落在 listitem 本身。 */
function skillTone(name: string, invalid: Set<string>, missing: Map<string, string[]>) {
  if (invalid.has(name)) return {
    line: "border-bad-line/60 bg-bad-soft text-bad-text", dot: "bg-bad-line", label: "已失效",
  };
  if (missing.has(name)) return {
    line: "border-warn-line/60 bg-warn-soft text-warn-text", dot: "bg-warn-line", label: "缺工具",
  };
  return {
    line: "border-border bg-muted/30 text-foreground", dot: "bg-info-line", label: "",
  };
}

const NO_SUMMARY = "暂无内置说明 · 请查看 config/skills 下该技能的 SKILL.md";

export function SkillPicker({
  selected, onChange, available = [], invalid = [], incompatible = [],
  defaultValue = [], disabled = false, note, ariaLabel = "关联技能",
}: {
  selected: string[];
  onChange: (next: string[]) => void;
  /** 可选技能目录名；为空时退化为自由输入 */
  available?: string[];
  /** 已失效（目录删除 / hidden）：需求级保存会被拒绝 */
  invalid?: string[];
  /** 声明的工具未被 build CLI 授予：运行时可能降级 */
  incompatible?: SkillIssue[];
  defaultValue?: string[];
  disabled?: boolean;
  note?: string;
  ariaLabel?: string;
}) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const listId = useId();
  const inputRef = useRef<HTMLInputElement>(null);

  const invalidSet = useMemo(() => new Set(invalid), [invalid]);
  const missingMap = useMemo(
    () => new Map(incompatible.map((x) => [x.skill, x.missing_tools])),
    [incompatible],
  );
  const pool = useMemo(() => available.filter((s) => !selected.includes(s)), [available, selected]);
  const q = query.trim().toLowerCase();
  // 名称之外还匹配中文功能说明 / 分类：用户往往只记得「我想要代码评审」，
  // 而不是英文目录名 piv-review-changes。
  const hits = useMemo(() => pool.filter((s) => skillMatches(s, q)), [pool, q]);
  // 目录很多不能一次铺满：默认给前 6 条，其余靠关键词（含中文功能词）收敛
  const candidates = hits.slice(0, 6);
  const trimmed = query.trim();
  // 只有合法目录名才允许自由添加：中文检索词绝不能被当成技能名提交
  const canFreeAdd = !!trimmed && SKILL_NAME_RE.test(trimmed)
    && !available.includes(trimmed) && !selected.includes(trimmed);

  const add = (name: string) => {
    const v = name.trim();
    if (!v || disabled || selected.includes(v)) return;
    onChange([...selected, v]);
    setQuery("");
    setActive(0);
    setOpen(false);
    inputRef.current?.focus();
  };
  const remove = (name: string) => {
    if (!disabled) onChange(selected.filter((x) => x !== name));
  };
  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Escape") { setOpen(false); setQuery(""); return; }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setOpen(true);
      setActive((i) => Math.min(i + 1, Math.max(candidates.length - 1, 0)));
      return;
    }
    if (e.key === "ArrowUp") { e.preventDefault(); setActive((i) => Math.max(i - 1, 0)); return; }
    if (e.key === "Enter") {
      e.preventDefault();
      if (open && candidates[active]) add(candidates[active]);
      else if (canFreeAdd) add(trimmed);
    }
  };

  return (
    <div className="space-y-2">
      {selected.length > 0 ? (
        <div role="list" aria-label="已关联技能" className="space-y-1.5">
          {selected.map((s) => {
            const tone = skillTone(s, invalidSet, missingMap);
            const miss = missingMap.get(s);
            const info = describeSkill(s);
            return (
              <div key={s} role="listitem"
                title={invalidSet.has(s)
                  ? `技能已失效：config/skills/${s} 不存在或已隐藏`
                  : miss ? `缺少工具：${miss.join("、")}` : `技能目录：config/skills/${s}`}
                className={cn("flex items-start gap-2 rounded-lg border px-2.5 py-2", tone.line)}>
                <span className={cn("mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full", tone.dot)} aria-hidden />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                    <span className={cn("font-mono text-[12px]", invalidSet.has(s) && "line-through")}>{s}</span>
                    {info && (
                      <span className="rounded border border-border/70 px-1 text-[11px] text-fg-3">{info.group}</span>
                    )}
                    {tone.label && <span className="text-[11px] font-medium">{tone.label}</span>}
                  </div>
                  {/* 功能说明常驻可见，不藏在 hover 里：选之前和选之后都读得懂 */}
                  <p className="mt-0.5 text-[11px] leading-4 text-fg-3">{info?.summary ?? NO_SUMMARY}</p>
                </div>
                <button type="button" disabled={disabled}
                  aria-label={`移除技能 ${s}`} title={`移除 ${s}`}
                  onClick={() => remove(s)}
                  className="mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded hover:bg-muted">
                  <X className="h-3 w-3" />
                </button>
              </div>
            );
          })}
        </div>
      ) : (
        <Hint>本阶段未关联任何技能；清空即不使用技能。</Hint>
      )}

      {/* 汇总：点名 + 后果 + 该做什么，替代原先两段小灰字 */}
      {invalid.length > 0 && (
        <Callout tone="bad" icon={<AlertTriangle className="h-4 w-4" />}>
          已选技能 {invalid.join("、")} 已失效（目录被删除或标记 hidden）。保存会被拒绝，请先移除。
        </Callout>
      )}
      {incompatible.length > 0 && (
        <Callout tone="warn" icon={<AlertTriangle className="h-4 w-4" />}>
          工具未授予：{incompatible.map((x) => `${x.skill}（缺 ${x.missing_tools.join("、")}）`).join("；")}。
          build CLI 未授予这些工具，运行时可能无法执行对应步骤。
        </Callout>
      )}

      <div className="space-y-1.5">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-3" aria-hidden />
          <input
            ref={inputRef}
            type="text"
            role="combobox"
            aria-label={ariaLabel}
            aria-expanded={open}
            aria-controls={listId}
            aria-autocomplete="list"
            aria-activedescendant={open && candidates[active] ? `${listId}-opt-${active}` : undefined}
            value={query}
            disabled={disabled}
            placeholder={pool.length ? `按名称或功能搜索技能 · 可选 ${pool.length} 个` : "输入技能目录名并回车添加"}
            className={cn(SKILL_INPUT, "pl-8")}
            onFocus={() => setOpen(true)}
            onChange={(e) => { setQuery(e.target.value); setActive(0); setOpen(true); }}
            onKeyDown={onKeyDown}
          />
        </div>
        {open && (
          <div id={listId} role="listbox" aria-label="可选技能"
            className="rounded-lg border border-border bg-card p-1">
            {candidates.map((s, i) => {
              const info = describeSkill(s);
              return (
                <button key={s} id={`${listId}-opt-${i}`} type="button" role="option"
                  aria-selected={i === active} disabled={disabled}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => add(s)}
                  className={cn(
                    "flex w-full items-start gap-2 rounded-md px-2 py-1.5 text-left transition-colors duration-150",
                    i === active ? "bg-info-soft text-info-text" : "text-fg-2 hover:bg-muted",
                  )}>
                  <Plus className="mt-0.5 h-3 w-3 shrink-0" aria-hidden />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-mono text-[12px]">{s}</span>
                    <span className="mt-0.5 block truncate text-[11px] text-fg-3">
                      {info?.summary ?? NO_SUMMARY}
                    </span>
                  </span>
                  {info && <span className="mt-0.5 shrink-0 text-[11px] text-fg-3">{info.group}</span>}
                </button>
              );
            })}
            {canFreeAdd && (
              <button type="button" disabled={disabled}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => add(trimmed)}
                className="flex w-full items-center gap-2 rounded-md border-t border-border px-2 py-1.5 text-left text-[11px] text-fg-2 hover:bg-muted">
                <Plus className="h-3 w-3 shrink-0" aria-hidden />
                添加自定义名称 <span className="font-mono text-foreground">{trimmed}</span>
                <span className="text-fg-3">（不在已知清单）</span>
              </button>
            )}
            {!candidates.length && !canFreeAdd && (
              <div className="px-2 py-1.5 text-[11px] text-fg-3">
                {trimmed && !SKILL_NAME_RE.test(trimmed)
                  ? "按功能搜索时请点选候选技能；如需自由添加，请输入英文目录名"
                  : pool.length ? "没有匹配的技能，换个关键词试试" : "已知技能已全部关联，也可直接输入目录名"}
              </div>
            )}
            <div className="mt-1 border-t border-border px-2 pt-1 text-[11px] text-fg-3">
              功能说明摘自各技能 SKILL.md；部署环境新增技能可直接输入目录名
            </div>
          </div>
        )}
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <Hint className="mr-auto">
            {defaultValue.length ? `默认：${defaultValue.join("、")}` : "默认不使用技能"}
            {note ? ` · ${note}` : ""}
          </Hint>
          {open && (
            <button type="button" onClick={() => setOpen(false)}
              className="text-[11px] text-fg-3 hover:text-foreground">收起候选</button>
          )}
        </div>
      </div>
    </div>
  );
}

// ---------- Toast ----------
export function useToast() {
  const [toasts, setToasts] = useState<{ id: number; msg: string; type: "ok" | "err" | "info" }[]>([]);
  // 定时器必须可清理：卸载后仍 setState 会泄漏，测试里也会留下悬挂 timer
  const timersRef = useRef<number[]>([]);
  useEffect(() => () => { timersRef.current.forEach((t) => window.clearTimeout(t)); }, []);
  const dismiss = useCallback((id: number) => {
    setToasts((t) => t.filter((x) => x.id !== id));
  }, []);
  // push 必须引用稳定（useCallback 空依赖），否则依赖它的 useEffect/useCallback 会无限重建
  const push = useCallback((msg: string, type: "ok" | "err" | "info" = "info") => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t, { id, msg, type }]);
    const timer = window.setTimeout(() => dismiss(id), 3000);
    timersRef.current.push(timer);
  }, [dismiss]);
  const node = (
    <div className="fixed top-4 left-1/2 -translate-x-1/2 z-[100] flex flex-col gap-2" aria-live="polite">
      {toasts.map((t) => (
        <div
          key={t.id}
          // 错误必须是 assertive + alert，读屏用户才能立即听到失败；成功/信息保持 polite
          role={t.type === "err" ? "alert" : "status"}
          aria-live={t.type === "err" ? "assertive" : undefined}
          className={cn(
            "flex items-center gap-3 px-4 py-2 rounded-lg shadow-lg text-sm font-medium animate-[fadeIn_.2s_ease]",
            t.type === "err" ? "bg-bad text-white"
              : t.type === "ok" ? "bg-ok text-white"
                : "bg-foreground text-background",
          )}
        >
          <span>{t.msg}</span>
          <button
            type="button"
            onClick={() => dismiss(t.id)}
            aria-label="关闭提示"
            className="shrink-0 rounded p-0.5 opacity-70 hover:opacity-100 focus-visible:ring-2 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      ))}
    </div>
  );
  return { push, node };
}
