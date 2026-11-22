import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Search } from "lucide-react";
import { cn } from "../lib/utils";
import {
  filterGrouped, flattenGroups, stepIndex, type CommandLike,
} from "../lib/commandPalette";

/**
 * 命令面板（Cmd/Ctrl+K）：一个输入框同时承担「找需求」和「执行操作」。
 *
 * 组件是纯展示 + 键盘导航，不认识 api / 路由：命令由调用方组装（见 App.tsx 的 commands），
 * 因此这里可以脱开业务单测，后续新增命令也不必改本文件。
 *
 * 设计：搜索框与面板头部融为一体，**不画独立焦点框**（打开即聚焦，光标本身就是焦点信号），
 * 焦点反馈交给放大镜图标变主色；选中行用 info-soft 底色 + 左侧 2px 主色条，
 * 在灰度 / 色弱环境下也能靠「底色 + 左边条 + aria-selected」辨认。
 */
export interface PaletteCommand extends CommandLike {
  /** 右侧补充信息（进度、作用域等），不参与检索 */
  hint?: string;
  icon?: ReactNode;
  run: () => void;
}

function Kbd({ children }: { children: ReactNode }) {
  return (
    <kbd className="inline-flex h-5 min-w-5 items-center justify-center rounded-md border border-border bg-muted/60 px-1.5 text-[11px] font-medium text-fg-2">
      {children}
    </kbd>
  );
}

export function CommandPalette({
  open, onClose, commands, placeholder = "搜索需求或执行命令…",
}: {
  open: boolean;
  onClose: () => void;
  commands: PaletteCommand[];
  placeholder?: string;
}) {
  const [q, setQ] = useState("");
  // -1 = 无预选：空输入时直接回车不执行任何命令，避免误触「新建需求」这类操作项。
  // 用户按 ↓ / ↑ 或输入关键词后才进入常规选中态；详见 onKeyDown 的起跳处理。
  const [active, setActive] = useState(-1);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const groups = useMemo(() => filterGrouped(commands, q), [commands, q]);
  const flat = useMemo(() => flattenGroups(groups), [groups]);
  // id → 线性序号：渲染时按 id 取活动态，避免每行都 indexOf（n 小也要避免 O(n²)）
  const indexOf = useMemo(() => {
    const m = new Map<string, number>();
    flat.forEach((it, i) => m.set(it.id, i));
    return m;
  }, [flat]);

  // 每次打开都回到干净状态并聚焦输入框（下次打开不残留上次的关键词）
  useEffect(() => {
    if (!open) return;
    setQ("");
    setActive(-1);
    inputRef.current?.focus();
  }, [open]);

  // 查询变化：空输入保持无预选（防误触）；一旦有关键词则自动选中首项，回车直接命中结果
  useEffect(() => { setActive(q ? 0 : -1); }, [q]);
  // 命令集合异步变化（需求列表刷新）时防越界
  useEffect(() => { setActive((i) => (i >= flat.length ? 0 : i)); }, [flat.length]);
  // 选中项始终滚在可视区内（跨组移动时尤其需要）。
  // 用 typeof 守卫：jsdom 没有实现 scrollIntoView，直接调用会让测试整片失败。
  useEffect(() => {
    const el = listRef.current?.querySelector<HTMLElement>('[data-active="true"]');
    if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "nearest" });
  }, [active, groups]);

  if (!open) return null;

  const commit = (cmd?: PaletteCommand) => {
    if (!cmd) return;
    onClose();
    cmd.run();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((i) => (i < 0 ? 0 : stepIndex(i, 1, flat.length)));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => (i < 0 ? flat.length - 1 : stepIndex(i, -1, flat.length)));
    }
    else if (e.key === "Enter") { e.preventDefault(); commit(flat[active]); }
    else if (e.key === "Escape") { e.preventDefault(); onClose(); }
  };

  return (
    <div
      className="fixed inset-0 z-[80] flex items-start justify-center bg-overlay px-4 pt-[12vh] animate-[fadeIn_.15s_ease]"
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        className="w-full max-w-xl overflow-hidden rounded-2xl border border-border bg-card shadow-2xl animate-[paletteIn_.14s_ease]"
      >
        <div className="group flex h-12 items-center gap-2.5 border-b border-border px-4">
          <Search className="h-4 w-4 shrink-0 text-fg-3 transition-colors group-focus-within:text-brand" aria-hidden="true" />
          <input
            ref={inputRef}
            value={q}
            onChange={(e) => setQ(e.target.value)}
            onKeyDown={onKeyDown}
            placeholder={placeholder}
            aria-label="搜索需求或执行命令"
            aria-controls="forge-command-list"
            aria-activedescendant={flat[active] ? `forge-cmd-${flat[active].id}` : undefined}
            // focus-visible:outline-none 同时让 index.css 的「裸输入兜底焦点环」跳过本控件：
            // 这里不画框，焦点由左侧图标变主色 + 光标表达，避免出现悬空的直角矩形。
            className="h-full flex-1 bg-transparent text-[13px] outline-none focus-visible:outline-none placeholder:text-fg-3"
          />
          <Kbd>Esc</Kbd>
        </div>

        <div
          id="forge-command-list"
          role="listbox"
          aria-label="命令与需求"
          ref={listRef}
          className="thin-scroll max-h-[54vh] overflow-y-auto py-1.5"
        >
          {flat.length === 0 && (
            <div className="flex flex-col items-center gap-1.5 px-4 py-10 text-center">
              <Search className="h-4 w-4 text-fg-3" aria-hidden="true" />
              <p className="text-[13px] text-fg-2">
                没有匹配的{commands.length ? "命令或需求" : "内容"}
              </p>
              <p className="text-[11px] text-fg-3">换个关键词试试</p>
            </div>
          )}
          {groups.map((g, gi) => (
            <div key={g.group || "_"} role="group" aria-label={g.group || "未分组"}>
              {g.group && (
                <div className={cn(
                  "px-4 pb-1.5 pt-2.5 text-[11px] font-medium tracking-wide text-fg-3",
                  gi > 0 && "mt-1 border-t border-border pt-3",
                )}>
                  {g.group}
                </div>
              )}
              {g.items.map((item) => {
                const idx = indexOf.get(item.id) ?? -1;
                const on = active >= 0 && idx === active;
                return (
                  <button
                    key={item.id}
                    id={`forge-cmd-${item.id}`}
                    type="button"
                    role="option"
                    aria-selected={on}
                    data-active={on}
                    // 鼠标进入即同步选中：否则键盘高亮停在别处、点击的却是我飘到的这行
                    onMouseEnter={() => setActive(idx)}
                    onClick={() => commit(item)}
                    className={cn(
                      "flex w-full items-center gap-3 border-l-2 px-4 py-2 text-left text-[13px] transition-colors",
                      on
                        ? "border-info-line bg-info-soft text-foreground"
                        : "border-transparent text-fg-2 hover:bg-muted/60",
                    )}
                  >
                    <span className={cn("shrink-0", on ? "text-brand" : "text-fg-3")}>
                      {item.icon}
                    </span>
                    <span className="flex-1 truncate">{item.title}</span>
                    {item.hint && (
                      <span className={cn("shrink-0 text-[11px] tabular-nums", on ? "text-info-text" : "text-fg-3")}>
                        {item.hint}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          ))}
        </div>

        <div className="flex items-center gap-3 border-t border-border px-4 py-2 text-[11px] text-fg-3">
          <span className="flex items-center gap-1"><Kbd>↑</Kbd><Kbd>↓</Kbd> 选择</span>
          <span className="flex items-center gap-1"><Kbd>↵</Kbd> 执行</span>
          <span className="ml-auto tabular-nums">{flat.length} 项</span>
        </div>
      </div>
    </div>
  );
}
