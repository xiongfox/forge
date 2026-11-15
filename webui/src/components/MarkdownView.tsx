import { memo, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Check, FileText, Link2 } from "lucide-react";
import { cn } from "../lib/utils";
import { segmentPending, type PendingSectionSegment } from "../lib/pendingDisplay";
import { PendingItemCard } from "./PendingItemCard";
import { Mermaid } from "./Mermaid";
import type { RequirementReference, PendingItem } from "../lib/api";

// react-markdown v9 的 MarkdownHooks 把 remarkPlugins 放进 useEffect 依赖；每次渲染传
// 新数组会让整篇文档重新 parse。SSE 每个 chunk 触发一次父级重渲染 → O(chunks × doc)。
const REMARK_PLUGINS = [remarkGfm];

// Markdown 渲染样式：prose + 代码块深色 + 表格描边。
// 支持引用芯片：正文中的 [文字](ref:<id>) 渲染为可点击芯片——外部链接新标签页打开，
// 本地文件点击复制路径（浏览器无法直开本地文件）。references 提供 id → 地址 的映射。
export const MarkdownView = memo(function MarkdownView({
  content,
  className,
  references,
  onAdoptPending,
  pendingItems,
  confirmedItems,
}: {
  content: string;
  className?: string;
  references?: RequirementReference[];
  // 正文「待确认事项 / 已确认事项」章节内联采纳入口：未确认且含建议的事项，一键采纳（沿用建议原文确认）。
  // 不传则不渲染采纳按钮（如需求文档 / 全屏预览等只读场景）。
  onAdoptPending?: (text: string, input?: string) => void;
  // 后端结构化的待确认 / 已确认事项（含评审范围 4 要素等不在文档正文里的独立事实源）。
  // 传入后，正文「待确认事项 / 已确认事项」章节统一以该权威列表渲染交互卡片（待确认 + 已确认合并到文档正文，
  // 不再另设下方卡片区重复展示）；不传（只读场景）则退回章节内 checkbox 解析渲染。
  pendingItems?: PendingItem[];
  confirmedItems?: PendingItem[];
}) {
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  useEffect(() => () => {
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
  }, []);

  const copyPath = async (id: string, path: string) => {
    try {
      await navigator.clipboard.writeText(path);
      setCopiedId(id);
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(
        () => setCopiedId((c) => (c === id ? null : c)), 1500);
    } catch {
      /* 剪贴板不可用时静默 */
    }
  };

  // components 对象同样不能每次渲染新建：只在引用列表 / 复制态变化时重建
  const mdComponents = useMemo(() => ({
    pre({ children }: any) {
      return <>{children}</>;
    },
    a({ href, children, ...props }: any) {
      const h = href || "";
      if (h.startsWith("ref:")) {
        const id = h.slice(4);
        const ref = references?.find((r) => r.id === id);
        const text = String(children).replace(/\n$/, "");
        if (!ref) return <span className="text-foreground">{text}</span>;
        const isUrl = ref.kind === "url";
        const copied = copiedId === ref.id;
        const chip = (
          <span
            title={isUrl ? `外部链接：${ref.url}` : `本地文件：${ref.path}`}
            className={cn(
              "mx-0.5 inline-flex max-w-[18rem] items-center gap-1 rounded border px-1.5 py-0.5 align-baseline text-[12px] font-medium",
              "border-brand/30 bg-brand/10 text-brand",
            )}
          >
            {copied ? (
              <Check className="h-3 w-3 shrink-0" />
            ) : isUrl ? (
              <Link2 className="h-3 w-3 shrink-0" />
            ) : (
              <FileText className="h-3 w-3 shrink-0" />
            )}
            <span className="truncate">{copied ? "已复制路径" : ref.name}</span>
          </span>
        );
        if (isUrl) {
          return (
            <a href={ref.url} target="_blank" rel="noreferrer" className="no-underline">
              {chip}
            </a>
          );
        }
        return (
          <button type="button" onClick={() => copyPath(ref.id, ref.path || "")} className="no-underline align-baseline">
            {chip}
          </button>
        );
      }
      return (
        <a href={h} target="_blank" rel="noreferrer" {...props}>
          {children}
        </a>
      );
    },
    code({ className: c, children, ...props }: any) {
      const isBlock = String(children).includes("\n") || (c || "").includes("language-");
      if (!isBlock) {
        return (
          <code className="rounded bg-muted px-1.5 py-0.5 text-[12px] font-mono text-muted-foreground">
            {children}
          </code>
        );
      }
      // Mermaid 代码块：渲染为可视化图表
      if ((c || "").includes("language-mermaid")) {
        return <Mermaid chart={String(children).replace(/\n$/, "")} />;
      }
      return (
        <pre className={cn("my-3 overflow-auto rounded-lg border border-border bg-slate-950 p-4 text-[12.5px] leading-5 text-slate-100 shadow-sm", c || "")}>
          <code className="font-mono" {...props}>{children}</code>
        </pre>
      );
    },
    table({ children }: any) {
      return (
        <div className="my-4 overflow-x-auto rounded-lg border border-border bg-card shadow-sm">
          <table className="min-w-full border-collapse text-left text-[13px] text-muted-foreground">{children}</table>
        </div>
      );
    },
    thead({ children }: any) {
      return <thead className="bg-muted text-[12px] uppercase tracking-wide text-muted-foreground">{children}</thead>;
    },
    th({ children }: any) {
      return <th className="border-b border-border px-3 py-2 font-semibold">{children}</th>;
    },
    td({ children }: any) {
      return <td className="border-b border-border px-3 py-2 align-top">{children}</td>;
    },
  }), [references, copiedId]);

  const segments = useMemo(() => segmentPending(content), [content]);
  // 「待确认 / 已确认」两种模式各自只渲染一次：用后端权威列表（pendingItems / confirmedItems）
  // 渲染首个命中的同名章节，其余同名章节（模型重复写标题 / 重跑回填导致）直接丢弃，杜绝双处重复。
  // 若某模式在文档中完全没有章节、但后端列表非空（如评审范围 4 要素等独立事实源），再补一个
  // 合成章节。只读场景（未传列表）则退回各章节自身解析，并按模式去重。
  const renderedModes = new Set<string>();
  const rendered: React.ReactNode[] = [];
  segments.forEach((seg, idx) => {
    if (typeof seg === "string") {
      rendered.push(
        <ReactMarkdown key={idx} remarkPlugins={REMARK_PLUGINS} components={mdComponents}>
          {seg}
        </ReactMarkdown>,
      );
      return;
    }
    const mode = seg.mode;
    if (renderedModes.has(mode)) return; // 同名重复章节：丢弃，避免同一批事项渲染多次
    renderedModes.add(mode);
    rendered.push(
      <PendingSectionView
        key={idx}
        seg={seg}
        pendingItems={mode === "pending" ? pendingItems : undefined}
        confirmedItems={mode === "confirmed" ? confirmedItems : undefined}
        onAdoptPending={onAdoptPending}
      />,
    );
  });
  // 合成章节兜底：文档里完全没有该模式章节、但后端确有事项（独立事实源不在正文）。
  if (pendingItems && pendingItems.length > 0 && !renderedModes.has("pending")) {
    rendered.push(
      <PendingSectionView key="syn-pending" mode="pending" pendingItems={pendingItems} onAdoptPending={onAdoptPending} />,
    );
  }
  if (confirmedItems && confirmedItems.length > 0 && !renderedModes.has("confirmed")) {
    rendered.push(
      <PendingSectionView key="syn-confirmed" mode="confirmed" confirmedItems={confirmedItems} onAdoptPending={onAdoptPending} />,
    );
  }

  return (
    <div className={cn("prose-forge dark:prose-invert text-[13.5px] leading-relaxed", className)}>
      {rendered}
    </div>
  );
});

// 「待确认事项 / 已确认事项」章节：标题 + 分组 + 每条渲染为完整交互卡片
// （直接复用 PendingItemCard：同时支持「采纳建议」与「自主决策填写意见」两种确认方式，
//  合并原「正文内联采纳」与「看板下方独立卡片区」两处展示，避免同一批事项重复出现）。
// 渲染数据源优先级：传入的后端结构化列表（pendingItems / confirmedItems，含不在正文里的
//  评审范围等独立事实源）> 章节内 checkbox 解析（只读场景退回）。无对应章节时以合成章节呈现。
function PendingSectionView({
  seg,
  mode,
  pendingItems,
  confirmedItems,
  onAdoptPending,
}: {
  seg?: PendingSectionSegment;
  mode?: "pending" | "confirmed";
  pendingItems?: PendingItem[];
  confirmedItems?: PendingItem[];
  onAdoptPending?: (text: string, input?: string) => void;
}) {
  const resolvedMode: "pending" | "confirmed" = mode || seg?.mode || "pending";
  const title = resolvedMode === "pending" ? "待确认事项" : "已确认事项";
  // 组装分组：优先用后端权威列表；后端列表为空（如阶段内容暂未就绪 / 解析遗漏）时，
  // 回落到章节内 checkbox 文档解析——否则会显示「0 项」并让所有「采纳」入口凭空消失。
  // 仅当后端列表非空时才以它为准（它仍按 suggestion / needs_input 决定每条是否带「采纳」按钮）。
  type RenderedItem = { item: PendingItem; checked: boolean };
  let groups: { label: string; entries: RenderedItem[] }[] = [];
  if (resolvedMode === "pending" && pendingItems && pendingItems.length > 0) {
    groups = [{ label: `仍待确认（${pendingItems.length} 项）`, entries: pendingItems.map((p) => ({ item: p, checked: false })) }];
  } else if (resolvedMode === "confirmed" && confirmedItems && confirmedItems.length > 0) {
    groups = [{ label: `已确认（${confirmedItems.length} 项，可重新确认）`, entries: confirmedItems.map((p) => ({ item: p, checked: true })) }];
  } else if (seg) {
    groups = seg.groups.map((g) => ({
      label: g.label,
      entries: g.entries.map((e) => ({
        item: {
          text: e.text,
          // 已确认项不再展示「建议」（正文已改写为决策意见），避免把旧建议误当结论
          suggestion: e.checked ? undefined : e.suggestion,
          impact: e.impact,
          needs_input: e.needsInput,
          custom_hint: e.customHint,
        } as PendingItem,
        checked: e.checked,
      })),
    }));
  }
  return (
    <div className="my-3">
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={mdComponentsPlain}>
        {seg?.heading || `## ${title}`}
      </ReactMarkdown>
      {seg && seg.preamble.length > 0 && (
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={mdComponentsPlain}>
          {seg.preamble.join("\n")}
        </ReactMarkdown>
      )}
      {groups.map((g, gi) => (
        <div key={gi} className="mt-2">
          <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={mdComponentsPlain}>
            {`**${g.label}**`}
          </ReactMarkdown>
          <div className="space-y-2">
            {g.entries.map((e, ei) => (
              <PendingItemCard
                key={e.item.scope_key ? `scope::${e.item.scope_key}` : `item::${e.item.text ?? ei}`}
                item={e.item}
                confirmed={e.checked}
                disabled={!onAdoptPending}
                onConfirm={(t, inp) => onAdoptPending?.(t, inp)}
              />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

// 仅渲染文本/标题的精简组件（无引用芯片交互），用于小标题与章节标题行。
const mdComponentsPlain = {
  table({ children }: any) {
    return (
      <div className="my-4 overflow-x-auto rounded-lg border border-border bg-card shadow-sm">
        <table className="min-w-full border-collapse text-left text-[13px] text-muted-foreground">{children}</table>
      </div>
    );
  },
  thead({ children }: any) {
    return <thead className="bg-muted text-[12px] uppercase tracking-wide text-muted-foreground">{children}</thead>;
  },
  th({ children }: any) {
    return <th className="border-b border-border px-3 py-2 font-semibold">{children}</th>;
  },
  td({ children }: any) {
    return <td className="border-b border-border px-3 py-2 align-top">{children}</td>;
  },
};

// 单条待确认项：已迁移至文档正文「待确认事项」章节，由 PendingItemCard 统一渲染
// （同时支持「采纳建议」与「自主决策填写意见」两种确认方式，合并原两处展示）。

