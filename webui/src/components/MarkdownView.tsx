import { memo, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown, { defaultUrlTransform } from "react-markdown";
import remarkGfm from "remark-gfm";
import { Check, ChevronRight, FileText, ImageOff, Link2, Loader2 } from "lucide-react";
import { cn } from "../lib/utils";
import { segmentPending, type PendingSectionSegment } from "../lib/pendingDisplay";
import { buildMermaidBlockMap } from "../lib/mermaidDoc";
import { PendingItemCard } from "./PendingItemCard";
import { Button } from "./ui";
import { Mermaid } from "./Mermaid";
import { getToken } from "../lib/api";
import type { RequirementReference, PendingItem } from "../lib/api";

// react-markdown v9 的 MarkdownHooks 把 remarkPlugins 放进 useEffect 依赖；每次渲染传
// 新数组会让整篇文档重新 parse。SSE 每个 chunk 触发一次父级重渲染 → O(chunks × doc)。
const REMARK_PLUGINS = [remarkGfm];

// 正文图片（Markdown `![alt](src)`）：两种来源分开对待。
//
// 1. `forge-media:<asset_id>` —— 阶段运行前由系统从公域抓取并落库的真实素材
//    （见 forge/media_service.py）。地址改写成 `/api/media/<id>` 取二进制；
//    图注显示 alt（内含系统注入的来源域名），读者可回溯原始页面。
// 2. 其它地址 —— 历史产出 / 人工编辑留下的直链或相对路径，多为模型编造
//    （如 placeholder_front.jpg）。裸 <img> 加载失败时浏览器只丢一个破图标 + alt，
//    读者分不清「文档本来就没配图」与「查看器坏了」，所以统一兜底成缺图说明条。
const FORGE_MEDIA_PREFIX = "forge-media:";

// react-markdown 默认的 urlTransform 只认 http/https/mailto/tel 等已知协议，
// 自定义的 `forge-media:` 会被清成空串（图变一张空图）。这里放行自己的前缀，
// 其余一律交给默认实现——安全边界不因为多了一个前缀而放宽。
const urlTransform = (url: string): string =>
  url.startsWith(FORGE_MEDIA_PREFIX) ? url : defaultUrlTransform(url);

// 素材二进制必须走「带鉴权的 fetch → blob URL」：
// `<img src="/api/media/x">` 发不出 Authorization 头，而 /api 全局受会话保护 → 一律 401。
// 按内容寻址（id = 内容哈希）意味着同一 id 的字节永不变化，所以模块级缓存可以长期复用。
// 刻意不 revokeObjectURL：revoke 会让已渲染的 <img> 变成空图；几十张图的 blob
// 常驻内存（几十 MB 上限）是这个页面的可控代价。
const mediaBlobCache = new Map<string, string>();
const mediaInflight = new Map<string, Promise<string>>();

function loadMediaBlob(assetId: string): Promise<string> {
  const hit = mediaBlobCache.get(assetId);
  if (hit) return Promise.resolve(hit);
  const pending = mediaInflight.get(assetId);
  if (pending) return pending;
  const task = (async () => {
    const token = getToken();
    const r = await fetch(`/api/media/${encodeURIComponent(assetId)}`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const url = URL.createObjectURL(await r.blob());
    mediaBlobCache.set(assetId, url);
    return url;
  })();
  mediaInflight.set(assetId, task);
  // 失败后从 inflight 摘掉，下次渲染可以重试（不缓存失败态：素材可能是稍后才落库的）
  task.catch(() => undefined).finally(() => mediaInflight.delete(assetId));
  return task;
}

function DocImage({ src, alt, title }: { src?: string; alt?: string; title?: string }) {
  const raw = typeof src === "string" ? src.trim() : "";
  const isForgeMedia = raw.startsWith(FORGE_MEDIA_PREFIX);
  // 素材 id 只允许字母数字与 -_（与服务端 media_rid 的白名单一致），其它一律当直链
  const assetId = isForgeMedia ? raw.slice(FORGE_MEDIA_PREFIX.length) : "";
  const [mediaUrl, setMediaUrl] = useState<string | null>(
    () => (isForgeMedia && assetId ? mediaBlobCache.get(assetId) ?? null : null),
  );
  // 一开始不知道能否加载：先尝试请求，onError 后再切成说明块（避免每次渲染都闪现占位）。
  const [failed, setFailed] = useState(!raw || (isForgeMedia && !assetId));
  // SSE 流式刷新 / 人工编辑会让同一位置的图片换地址：组件实例被复用，失败态必须跟着地址重置，
  // 否则「先失败、后改对」的图片永远停在缺图提示上。
  useEffect(() => {
    if (!raw) {
      setFailed(true);
      return;
    }
    if (!isForgeMedia) {
      setFailed(false);
      return;
    }
    if (!assetId) {
      setFailed(true);
      return;
    }
    let alive = true;
    setFailed(false);
    setMediaUrl(mediaBlobCache.get(assetId) ?? null);
    loadMediaBlob(assetId)
      .then((u) => { if (alive) setMediaUrl(u); })
      .catch(() => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [raw, isForgeMedia, assetId]);

  const requestSrc = isForgeMedia ? mediaUrl : raw;
  // 素材还在拉取中：给骨架而不是破图
  if (isForgeMedia && !failed && !requestSrc) {
    return (
      <span className="my-3 flex items-center gap-2 rounded-lg border border-dashed border-border bg-muted/30 px-3 py-6 text-[12px] text-muted-foreground">
        <ImageOff className="h-3.5 w-3.5 shrink-0 opacity-50" aria-hidden />
        <span className="truncate">图片加载中…{alt ? `（${alt}）` : ""}</span>
      </span>
    );
  }
  if (failed) {
    // 用 span 而非 div：react-markdown 会把独占一行的图片包进 <p>，块级元素嵌在 <p> 里
    // 会触发出错（DOM 非法）。display:flex 让 span 表现为块级，排版效果一致。
    return (
      <span
        title={raw ? `原始地址：${raw}` : "文档未给出图片地址"}
        className="my-2 flex items-center gap-2 rounded-lg border border-dashed border-border bg-muted/40 px-3 py-1.5 text-[12px] leading-5 text-muted-foreground"
      >
        <ImageOff className="h-3.5 w-3.5 shrink-0" aria-hidden />
        <span className="shrink-0 font-medium text-foreground">图片不可用</span>
        <span className="truncate">{alt || "未命名图片"}</span>
        {raw && (
          <span className="ml-auto hidden shrink-0 truncate font-mono text-[11px] opacity-70 sm:inline">
            {raw}
          </span>
        )}
      </span>
    );
  }
  const img = (
    <img
      src={requestSrc ?? undefined}
      alt={alt || ""}
      title={title}
      loading="lazy"
      onError={() => setFailed(true)}
      className="max-w-full rounded-lg border border-border"
    />
  );
  if (!isForgeMedia) return <span className="my-3 block">{img}</span>;
  // 素材必须带出处：来源域名由系统注入的 alt 承载（不是模型自由发挥）
  return (
    <span className="my-3 block">
      {img}
      {alt && (
        <span className="mt-1 block text-[11px] leading-4 text-muted-foreground">{alt}</span>
      )}
    </span>
  );
}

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
  onMermaidSave,
}: {
  content: string;
  className?: string;
  references?: RequirementReference[];
  // 正文「待确认事项 / 已确认事项」章节内联采纳入口：未确认且含建议的事项，一键采纳（沿用建议原文确认）。
  // 不传则不渲染采纳按钮（如需求文档 / 全屏预览等只读场景）。
  onAdoptPending?: (text: string, input?: string) => void | Promise<void>;
  // 后端结构化的待确认 / 已确认事项（含评审范围 4 要素等不在文档正文里的独立事实源）。
  // 传入后，正文「待确认事项 / 已确认事项」章节统一以该权威列表渲染交互卡片（待确认 + 已确认合并到文档正文，
  // 不再另设下方卡片区重复展示）；不传（只读场景）则退回章节内 checkbox 解析渲染。
  pendingItems?: PendingItem[];
  confirmedItems?: PendingItem[];
  // mermaid 图手工纠正的保存链路：oldBlock 是正文里该图的完整围栏块，nextChart 是
  // 修正后的源码。调用方负责「替换 + 落库」（如 StageCard → saveDraft，走版本链 /
  // 反思过期等既有语义）；不传则 Mermaid 编辑器仅支持本地预览修正（只读场景）。
  onMermaidSave?: (oldBlock: string, nextChart: string) => void;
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

  // mermaid 围栏块索引（块内源码 → 围栏块全文）：手工纠正保存时据此在原文档定位替换。
  // onMermaidSave 是调用方每次渲染可能新建的函数，走 ref 同步最新引用——若进 mdComponents
  // 依赖会触发整篇文档重新 parse（SSE 高频刷新下的性能红线，见顶部注释）。
  const mermaidMap = useMemo(() => buildMermaidBlockMap(content), [content]);
  const mermaidSaveRef = useRef(onMermaidSave);
  mermaidSaveRef.current = onMermaidSave;

  // components 对象同样不能每次渲染新建：只在引用列表 / 复制态变化时重建
  const mdComponents = useMemo(() => ({
    pre({ children }: any) {
      return <>{children}</>;
    },
    img({ src, alt, title }: any) {
      return <DocImage src={src} alt={alt} title={title} />;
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
      // Mermaid 代码块：渲染为可视化图表；有保存链路时支持图内手工纠正
      if ((c || "").includes("language-mermaid")) {
        const chart = String(children).replace(/\n$/, "");
        const block = mermaidMap.get(chart);
        const save = block && mermaidSaveRef.current
          ? (next: string) => mermaidSaveRef.current!(block, next)
          : undefined;
        return <Mermaid chart={chart} onSave={save} />;
      }
      // 代码块默认软换行：AI 产出的长命令行 / 长路径常超过容器宽度，横向滚动条在 2x 屏上
      // 细到几乎看不见，读者会以为内容被裁掉了。pre-wrap 保留缩进与换行，break-words 让
      // 超长 token（URL / 路径）也能断开；代价是长代码视觉折行——比「看不到右边一半」可接受。
      return (
        <pre className={cn("my-3 overflow-x-auto whitespace-pre-wrap break-words rounded-lg border border-border bg-slate-950 p-4 text-[13px] leading-5 text-slate-100 shadow-sm", c || "")}>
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
      return <th className="min-w-[72px] border-b border-border px-3 py-2 font-semibold">{children}</th>;
    },
    td({ children }: any) {
      return <td className="min-w-[72px] border-b border-border px-3 py-2 align-top">{children}</td>;
    },
  }), [references, copiedId, mermaidMap]);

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
        <ReactMarkdown key={idx} remarkPlugins={REMARK_PLUGINS} components={mdComponents}
          urlTransform={urlTransform}>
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
        // 两端列表都传入：互斥兜底需要「另一端」的权威文案做反向排除，
        // 否则后端过滤后空数组回落文档解析时，模型自述条目会再次冒出来。
        pendingItems={pendingItems}
        confirmedItems={confirmedItems}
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
    <div className={cn("prose-forge dark:prose-invert text-[13px] leading-relaxed", className)}>
      {rendered}
    </div>
  );
});

// 与后端 stage_constants.normalize_decision_text 同口径（NFKC → CJK 标点统一 → 去空白 → 小写）。
// 仅用于两区条目互斥比对，不另造一套确认判据——确认状态仍以后端 pending_items 为唯一权威。
const DECISION_PUNCT_TRANS: Record<string, string> = {
  "，": ",", "。": ".", "：": ":", "；": ";", "、": ",",
  "！": "!", "？": "?", "“": '"', "”": '"', "‘": "'", "’": "'",
  "「": '"', "」": '"', "『": '"', "』": '"',
  "—": "-", "－": "-", "～": "~", "｜": "|", "　": " ",
};
function normalizeDecisionText(s: string): string {
  return (s || "").normalize("NFKC")
    .split("").map((ch) => DECISION_PUNCT_TRANS[ch] ?? ch).join("")
    .replace(/\s+/g, "").toLowerCase();
}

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
  onAdoptPending?: (text: string, input?: string) => void | Promise<void>;
}) {
  // 批量采纳：把「N 项待确认」从 N 次逐条阅读+点击压缩成一次点击。
  // 只采纳「有建议且不需要用户输入」的项——needs_input 需要用户填真实资料，绝不代劳。
  const [adoptingAll, setAdoptingAll] = useState(false);
  // 已确认事项常驻几十条决策卡片，占屏远大于待确认区；默认折叠，点标题行展开
  // （「重新确认」入口仍在展开后的卡片里，不丢功能）。
  const [confirmedOpen, setConfirmedOpen] = useState(false);
  const resolvedMode: "pending" | "confirmed" = mode || seg?.mode || "pending";
  const isConfirmed = resolvedMode === "confirmed";
  const title = isConfirmed ? "已确认事项" : "待确认事项";
  // 组装分组：优先用后端权威列表；后端列表为空（如阶段内容暂未就绪 / 解析遗漏）时，
  // 回落到章节内 checkbox 文档解析——否则会显示「0 项」并让所有「采纳」入口凭空消失。
  // 仅当后端列表非空时才以它为准（它仍按 suggestion / needs_input 决定每条是否带「采纳」按钮）。
  // 两区互斥兜底：后端已用 derive_confirmed_items 把「仍待人工确认」的条目从
  // confirmed_items 中剔除；但后端返回空数组时，下方仍会回落到文档解析。若不加这道
  // 过滤，被剔除的模型自述条目会从「已确认事项」章节重新解析出来，与上方待确认区
  // 重复显示（2026-12-23 截图实测）。待确认优先：已确认区排除 pending 命中的条目。
  const pendingTexts = new Set(
    (pendingItems || []).map((p) => normalizeDecisionText(p.text || "")).filter(Boolean),
  );
  const confirmedTexts = new Set(
    (confirmedItems || []).map((p) => normalizeDecisionText(p.text || "")).filter(Boolean),
  );
  type RenderedItem = { item: PendingItem; checked: boolean };
  let groups: { label: string; entries: RenderedItem[] }[] = [];
  if (resolvedMode === "pending" && pendingItems && pendingItems.length > 0) {
    const entries = pendingItems.map((p) => ({ item: p, checked: false }));
    groups = [{ label: `仍待确认（${entries.length} 项）`, entries }];
  } else if (resolvedMode === "confirmed" && confirmedItems && confirmedItems.length > 0) {
    const entries = confirmedItems
      .filter((p) => !pendingTexts.has(normalizeDecisionText(p.text || "")))
      .map((p) => ({ item: p, checked: true }));
    if (entries.length) {
      groups = [{ label: `已确认（${entries.length} 项，可重新确认）`, entries }];
    }
  } else if (seg) {
    groups = seg.groups.map((g) => ({
      label: g.label,
      entries: g.entries
        // 待确认区回落时排除已在 confirmed 权威列表中的条目；已确认区回落时排除 pending 权威列表
        .filter((e) => {
          const key = normalizeDecisionText(e.text || "");
          return resolvedMode === "confirmed"
            ? !pendingTexts.has(key)
            : !confirmedTexts.has(key);
        })
        .map((e) => ({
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
    })).filter((g) => g.entries.length > 0);
  }
  // 批量采纳范围：待确认组里所有「非 needs_input」项。needs_input 需用户提供真实资料，
  // 不在此代劳——这是「自述不算证据」纪律在交互层的体现。
  const batchItems = resolvedMode === "pending" && groups.length > 0
    ? groups[0].entries.filter((e) => !e.checked && !e.item.needs_input).map((e) => e.item)
    : [];
  const adoptAll = async () => {
    if (!onAdoptPending || adoptingAll || batchItems.length === 0) return;
    setAdoptingAll(true);
    try {
      // 顺序调用现有单条确认逻辑：乐观更新 / 权威同步 / 台账路由 / 反思重验全部复用，
      // 不另造一套「批量确认」后端路径，避免两条链路语义漂移。
      for (const item of batchItems) {
        await onAdoptPending(item.text);
      }
    } finally {
      setAdoptingAll(false);
    }
  };

  const headingText = (seg?.heading || `## ${title}`).replace(/^#+\s*/, "").trim() || title;
  const totalEntries = groups.reduce((sum, g) => sum + g.entries.length, 0);
  const body = (
    <>
      {seg && seg.preamble.length > 0 && (
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={mdComponentsPlain}>
          {seg.preamble.join("\n")}
        </ReactMarkdown>
      )}
      {groups.map((g, gi) => (
        <div key={gi} className="mt-2">
          <div className="flex items-center justify-between gap-2">
            <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={mdComponentsPlain}>
              {`**${g.label}**`}
            </ReactMarkdown>
            {gi === 0 && batchItems.length > 1 && onAdoptPending && (
              <Button
                size="sm"
                disabled={adoptingAll}
                title={`一键采纳 ${batchItems.length} 项带建议的事项；需输入项与逐条自定义意见请单独处理`}
                onClick={() => void adoptAll()}
              >
                {adoptingAll ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Check className="h-3.5 w-3.5" />
                )}
                {adoptingAll ? "采纳中…" : `全部采纳（${batchItems.length}）`}
              </Button>
            )}
          </div>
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
    </>
  );

  return (
    // data-pending-section：门禁拦截时「去逐项确认」的滚动锚点。只有待确认模式打标，
    // 已确认章节不打——否则同一份正文里两个锚点，querySelector 可能命中错的那个。
    <div className="my-3" data-pending-section={!isConfirmed ? "" : undefined}>
      {isConfirmed ? (
        <button
          type="button"
          onClick={() => setConfirmedOpen((v) => !v)}
          aria-expanded={confirmedOpen}
          className="flex w-full items-center gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-left text-[13px] font-semibold text-foreground transition-colors hover:bg-muted/70"
        >
          <ChevronRight
            className={cn("h-3.5 w-3.5 shrink-0 text-muted-foreground transition-transform",
              confirmedOpen && "rotate-90")}
            aria-hidden="true"
          />
          <span>{headingText}</span>
          <span className="ml-auto text-[12px] font-normal text-muted-foreground">
            {totalEntries > 0 ? `已确认（${totalEntries} 项）` : "无已确认项"}
            {confirmedOpen ? " · 收起 ⌃" : " · 展开查看/重新确认 ⌄"}
          </span>
        </button>
      ) : (
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={mdComponentsPlain}>
          {seg?.heading || `## ${title}`}
        </ReactMarkdown>
      )}
      {!isConfirmed || confirmedOpen ? body : null}
    </div>
  );
}

// 独立挂载的「待确认事项」区：供默认不展示正文的视图（如构建阶段的「变更文件」清单）使用。
// 否则待确认项只存在于正文 MarkdownView（藏在「构建文档」页签里）→ 门禁拦住后
// 「去逐项确认」找不到 [data-pending-section] 锚点，用户看不到任何确认入口。
export function PendingItemsPanel({
  pendingItems,
  onAdoptPending,
}: {
  pendingItems: PendingItem[];
  onAdoptPending?: (text: string, input?: string) => void | Promise<void>;
}) {
  if (!pendingItems || pendingItems.length === 0) return null;
  return <PendingSectionView mode="pending" pendingItems={pendingItems} onAdoptPending={onAdoptPending} />;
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
    return <th className="min-w-[72px] border-b border-border px-3 py-2 font-semibold">{children}</th>;
  },
  td({ children }: any) {
    return <td className="min-w-[72px] border-b border-border px-3 py-2 align-top">{children}</td>;
  },
};

// 单条待确认项：已迁移至文档正文「待确认事项」章节，由 PendingItemCard 统一渲染
// （同时支持「采纳建议」与「自主决策填写意见」两种确认方式，合并原两处展示）。

