import {
  useEffect, useLayoutEffect, useRef,
  type ClipboardEvent, type KeyboardEvent, type ReactNode,
} from "react";
import {
  AlertTriangle, ArrowDown, ArrowUp, ListChecks, Plus, Trash2,
} from "lucide-react";
import { Badge, Button, Callout, Hint } from "./ui";
import { cn } from "../lib/utils";

/**
 * 验收标准的**唯一**展示 / 编辑组件。
 *
 * 之前同一个概念散落三套实现：内置模板是「每行一条」的大文本框、自定义阶段详情是
 * `验收：A；B；C` 挤成一行、需求级定制是逐行 input。看的人读不出有几条、长条款被
 * 横向截断，编辑的人也无法单独增删改。这里统一成「带序号的条目列表」：
 *
 * - 编辑态：一条一行、自动增高（长中文条款完整可见），可添加 / 删除 / 上下移，
 *   Enter 直接开下一项、空项按 Backspace 删除、粘贴多行自动拆成多条；
 * - 只读态：治理台详情用，同样带序号与条数，不再用分号拼接；
 * - 默认对比：把 sdlc.yaml 默认**逐条**列出，标出「沿用 / 已移除 / 新增」；
 * - 逐条校验：空项与重复项当场提示，不阻断编辑（空项保存时丢弃）。
 *
 * 数据契约：验收标准天然是 `string[]`，编辑态允许中间出现空串（用户正在输入），
 * 保存前用 `compactAcceptance` 清理。字符串 ↔ 数组的转换只按**换行**进行——
 * 中文验收条款里的逗号 / 分号是句内标点，旧实现按 `/[\n,;]/` 切会把一句话拆成两条。
 */

export const ACCEPTANCE_PLACEHOLDER =
  "逐条给出合规结论，如：已基于已确认规划文档做方案设计";

/** 只按换行切分：句内标点不再误伤中文验收条款。 */
export function parseAcceptance(raw: string): string[] {
  return raw.split("\n").map((s) => s.trim()).filter(Boolean);
}

/** 保存前清理：丢弃空白项、去掉首尾空格（顺序保留，反思会逐条核对）。 */
export function compactAcceptance(items: string[]): string[] {
  return items.map((s) => s.trim()).filter(Boolean);
}

const ROW_BOX =
  "min-h-8 w-full flex-1 resize-none overflow-hidden rounded-lg border border-input " +
  "bg-card px-2.5 py-1.5 text-[12px] leading-5 outline-none " +
  "focus:border-brand focus-visible:ring-2 focus-visible:ring-ring " +
  "disabled:cursor-not-allowed disabled:bg-muted/50";
const ICON_BTN =
  "inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-fg-3 " +
  "transition-colors duration-150 hover:bg-muted hover:text-foreground " +
  "disabled:cursor-not-allowed disabled:opacity-35";

/** 单个条款的输入框：高度随内容伸缩，不产生内部滚动条，长条款不会被横向截断。 */
function AcceptanceInput({
  value, index, disabled, placeholder, markEmptyInvalid,
  onChange, onKeyDown, onPaste, inputRef,
}: {
  value: string;
  index: number;
  disabled?: boolean;
  placeholder?: string;
  /** 空态那条占位行不算「填错」，只有真实存在的空项才标 invalid */
  markEmptyInvalid?: boolean;
  onChange: (v: string) => void;
  onKeyDown: (e: KeyboardEvent<HTMLTextAreaElement>) => void;
  onPaste: (e: ClipboardEvent<HTMLTextAreaElement>) => void;
  inputRef: (el: HTMLTextAreaElement | null) => void;
}) {
  const elRef = useRef<HTMLTextAreaElement | null>(null);
  useLayoutEffect(() => {
    const el = elRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.max(el.scrollHeight, 32)}px`;
  }, [value]);
  return (
    <textarea
      ref={(el) => { elRef.current = el; inputRef(el); }}
      rows={1}
      value={value}
      disabled={disabled}
      placeholder={placeholder}
      spellCheck={false}
      aria-label={`第 ${index + 1} 项验收标准`}
      aria-invalid={markEmptyInvalid && !value.trim() ? true : undefined}
      className={ROW_BOX}
      onChange={(e) => onChange(e.target.value)}
      onKeyDown={onKeyDown}
      onPaste={onPaste}
    />
  );
}

/** 与 sdlc.yaml 默认逐条对照：比一整段 `<pre>` 更容易回答「我到底改了哪几条」。 */
function AcceptanceCompare({ value, defaultValue }: {
  value: string[];
  defaultValue: string[];
}) {
  const current = compactAcceptance(value);
  const currentSet = new Set(current);
  const defaultSet = new Set(defaultValue);
  const removed = defaultValue.filter((d) => !currentSet.has(d));
  const added = current.filter((c) => !defaultSet.has(c));
  return (
    <details className="text-[11px] text-fg-3">
      <summary className="w-fit cursor-pointer select-none rounded px-1 py-0.5 hover:text-foreground">
        对比 sdlc.yaml 默认 · {defaultValue.length} 项
        {added.length || removed.length
          ? `（${added.length} 新增 / ${removed.length} 移除）` : "（未改动）"}
      </summary>
      <div className="mt-1 space-y-1 rounded bg-muted/60 p-2">
        {defaultValue.map((d, i) => {
          const gone = !currentSet.has(d);
          return (
            <div key={`d-${i}`} className="flex items-start gap-1.5">
              <span className="w-4 shrink-0 text-right font-mono">{i + 1}.</span>
              <span className={cn("min-w-0 flex-1 whitespace-pre-wrap break-words",
                gone && "text-fg-3 line-through")}>{d}</span>
              {gone
                ? <Badge tone="warn">已移除</Badge>
                : <span className="shrink-0 text-fg-3">沿用</span>}
            </div>
          );
        })}
        {added.map((a, i) => (
          <div key={`a-${i}`} className="flex items-start gap-1.5">
            <span className="w-4 shrink-0 text-right font-mono">+</span>
            <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">{a}</span>
            <Badge tone="brand">新增</Badge>
          </div>
        ))}
        {!defaultValue.length && !added.length && <div>（默认无验收标准）</div>}
      </div>
    </details>
  );
}

export interface AcceptanceListEditorProps {
  value: string[];
  /** 不传即只读展示（治理台的自定义阶段详情用） */
  onChange?: (next: string[]) => void;
  /** sdlc.yaml 默认值，用于逐条对比 */
  defaultValue?: string[];
  label?: string;
  hint?: string;
  /** 右上角状态（已定制 / 沿用默认等），由各作用域自己决定口径 */
  status?: ReactNode;
  /** 右上角附加动作（如「恢复默认」） */
  actions?: ReactNode;
  disabled?: boolean;
  placeholder?: string;
  emptyHint?: string;
  showCompare?: boolean;
  /** 详情面板里的紧凑只读模式 */
  compact?: boolean;
  className?: string;
}

export function AcceptanceListEditor({
  value, onChange, defaultValue = [], label = "验收标准", hint,
  status, actions, disabled = false, placeholder = ACCEPTANCE_PLACEHOLDER,
  emptyHint = "未设置验收标准，确认前不会有逐条核对依据。",
  showCompare = false, compact = false, className,
}: AcceptanceListEditorProps) {
  const editable = !!onChange && !disabled;
  const items = value;
  const rows = editable && items.length === 0 ? [""] : items;
  const count = compactAcceptance(items).length;
  const refs = useRef<Array<HTMLTextAreaElement | null>>([]);
  const pendingFocus = useRef<number | null>(null);

  useEffect(() => {
    const i = pendingFocus.current;
    if (i == null) return;
    pendingFocus.current = null;
    refs.current[i]?.focus();
  });

  const emit = (next: string[]) => onChange?.(next);

  const updateLine = (i: number, v: string) => {
    if (items.length === 0) { emit([v]); return; }
    emit(items.map((x, j) => (j === i ? v : x)));
  };
  const addLine = (at = items.length) => {
    const next = [...items];
    next.splice(at, 0, "");
    emit(next);
    pendingFocus.current = at;
  };
  const removeLine = (i: number) => {
    emit(items.filter((_, j) => j !== i));
    if (items.length > 1) pendingFocus.current = Math.max(0, i - 1);
  };
  const moveLine = (i: number, delta: number) => {
    const j = i + delta;
    if (j < 0 || j >= items.length) return;
    const next = [...items];
    [next[i], next[j]] = [next[j], next[i]];
    emit(next);
    pendingFocus.current = j;
  };

  /** 粘贴多行 = 一次录入多条，避免换行符被塞进单行输入框里变成不可见内容。 */
  const handlePaste = (i: number) => (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const text = e.clipboardData.getData("text");
    if (!text.includes("\n")) return;
    e.preventDefault();
    const pasted = text.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!pasted.length) return;
    const next = items.length === 0 ? [] : [...items];
    // 当前行已有内容时保留它，粘贴内容接在后面
    next.splice(items.length === 0 ? 0 : i + 1, 0, ...pasted);
    emit(items.length === 0 ? pasted : next);
    pendingFocus.current = Math.min((items.length === 0 ? 0 : i + 1) + pasted.length - 1, next.length - 1);
  };

  const handleKeyDown = (i: number) => (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      addLine(items.length === 0 ? 1 : i + 1);
    } else if (e.key === "Backspace" && !rows[i]?.trim() && items.length > 1) {
      e.preventDefault();
      removeLine(i);
    }
  };

  const blankCount = items.filter((x) => !x.trim()).length;
  const dupIndices = new Set<number>();
  const seen = new Map<string, number>();
  items.forEach((x, i) => {
    const k = x.trim();
    if (!k) return;
    if (seen.has(k)) { dupIndices.add(i); dupIndices.add(seen.get(k)!); }
    else seen.set(k, i);
  });

  return (
    <section className={cn("space-y-2", className)} aria-label={label}>
      <div className="flex flex-wrap items-center gap-2">
        {!compact && <ListChecks className="h-4 w-4 text-brand" aria-hidden />}
        <span className={compact
          ? "text-[11px] font-medium text-fg-2"
          : "text-[12px] font-medium text-foreground"}>{label}</span>
        <Badge tone="neutral">{count} 项</Badge>
        {status}
        {(actions || editable) && (
          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            {actions}
            {editable && (
              <Button size="sm" variant="ghost" onClick={() => addLine()} disabled={disabled}>
                <Plus className="h-3.5 w-3.5" /> 添加验收项
              </Button>
            )}
          </div>
        )}
      </div>

      {hint && <Hint>{hint}</Hint>}
      {count === 0 && !editable && <Hint>{emptyHint}</Hint>}
      {count === 0 && editable && (
        <Hint>还没有验收标准；可直接在下面输入第一条，或粘贴多行一次录入。</Hint>
      )}

      {rows.length > 0 && (
        <ol className="space-y-1.5">
          {rows.map((item, i) => (
            <li key={i} className="flex items-start gap-1.5">
              {/* 条款用 1. 编号：阶段清单的 01… 是另一层级，两套序号不能长得一样 */}
              <span className="mt-1.5 w-5 shrink-0 text-right font-mono text-[11px] text-fg-3">
                {i + 1}.
              </span>
              {editable ? (
                <>
                  <AcceptanceInput
                    value={item}
                    index={i}
                    disabled={disabled}
                    placeholder={i === 0 ? placeholder : "再写一条验收标准…"}
                    markEmptyInvalid={items.length > 0}
                    inputRef={(el) => { refs.current[i] = el; }}
                    onChange={(v) => updateLine(i, v)}
                    onKeyDown={handleKeyDown(i)}
                    onPaste={handlePaste(i)}
                  />
                  {dupIndices.has(i) && <Badge tone="warn" title="与另一条内容重复">重复</Badge>}
                  {items.length > 1 && (
                    <div className="flex shrink-0 flex-col gap-0.5">
                      <button type="button" className={ICON_BTN} disabled={i === 0 || disabled}
                        aria-label={`上移第 ${i + 1} 项验收标准`} title="上移"
                        onClick={() => moveLine(i, -1)}><ArrowUp className="h-3 w-3" /></button>
                      <button type="button" className={ICON_BTN}
                        disabled={i === items.length - 1 || disabled}
                        aria-label={`下移第 ${i + 1} 项验收标准`} title="下移"
                        onClick={() => moveLine(i, 1)}><ArrowDown className="h-3 w-3" /></button>
                    </div>
                  )}
                  {items.length > 0 && (
                    <button type="button" className={ICON_BTN} disabled={disabled}
                      aria-label={`删除第 ${i + 1} 项验收标准`} title="删除该项"
                      onClick={() => removeLine(i)}>
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </>
              ) : (
                <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-[12px] leading-relaxed text-fg-2">
                  {item}
                </span>
              )}
            </li>
          ))}
        </ol>
      )}

      {editable && (blankCount > 0 || dupIndices.size > 0) && (
        <Callout tone="warn" icon={<AlertTriangle className="h-3.5 w-3.5" />}>
          {[
            blankCount > 0 ? `${blankCount} 项为空（保存时会忽略）` : "",
            dupIndices.size > 0 ? `${dupIndices.size} 项内容重复，建议合并或改写` : "",
          ].filter(Boolean).join(" · ")}
        </Callout>
      )}

      {showCompare && (
        <AcceptanceCompare value={items} defaultValue={defaultValue} />
      )}
    </section>
  );
}
