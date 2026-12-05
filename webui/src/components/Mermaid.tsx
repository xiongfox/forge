import { useCallback, useEffect, useRef, useState } from "react";
import { Maximize2, Pencil } from "lucide-react";
import { configureMermaid, sanitizeMermaid, stripMermaidDecorations } from "../lib/mermaidSetup";
import { useIsDark } from "../hooks/useIsDark";
import { MermaidFullscreenDialog } from "./dialogs/MermaidFullscreenDialog";

let seq = 0;

const EDITOR_DEBOUNCE_MS = 300;

/** 去掉 LLM 偶尔自带的 init 指令（避免覆盖我们注入的主题）。 */
function stripInit(chart: string): string {
  return chart.replace(/^\s*%%\{init:[\s\S]*?\}%%\s*/i, "");
}

function errMsg(e: unknown): string {
  return typeof e === "string" ? e : String((e as Error)?.message || e);
}

/**
 * 渲染一个图表源码（注入主题指令），返回 SVG 或抛错。
 * mermaid 渲染失败时会把错误占位元素遗留在 body 上，这里一并清理。
 * 主题随界面明暗切换，由调用方把 dark 传进来。
 */
async function renderChart(id: string, body: string, dark: boolean): Promise<string> {
  const { default: mermaid } = await import("mermaid");
  configureMermaid(mermaid);
  const source = `%%{init: {"theme": "${dark ? "dark" : "default"}"}}%%\n${body}`;
  try {
    const res = await mermaid.render(id, source);
    return res.svg;
  } catch (e) {
    document.getElementById(`d${id}`)?.remove();
    throw e;
  }
}

/**
 * 将 Mermaid 源码渲染为 SVG（组件级）：
 * - 先按 sanitizeMermaid 修正（LLM 常见语法错误，只改渲染输入、不改写原文档）；
 * - 仍失败则降级：stripMermaidDecorations 剥掉全部配色/样式语句再渲染一次，
 *   结构图保住（提示条明确说明「配色已忽略」，不只靠颜色）；
 * - 依旧失败才显示错误块，并给出「修正此图」入口进入内置编辑器。
 * - onSave 存在时，编辑面板可「保存回文档」（由 MarkdownView/上层负责定位替换与落库）。
 */
export function Mermaid({ chart, onSave }: { chart: string; onSave?: (nextChart: string) => Promise<void> | void }) {
  const ref = useRef<HTMLDivElement>(null);
  const [err, setErr] = useState<string | null>(null);
  const [degraded, setDegraded] = useState(false);
  // 全屏查看：直接把卡片里已渲染好的 SVG 交给查看层，不二次渲染（主题 / 降级结果一致）。
  const [zoomSvg, setZoomSvg] = useState<string | null>(null);
  // 编辑态：渲染失败给出入口；成功图右上角「编辑」按钮手动进入。
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(chart);
  const [previewErr, setPreviewErr] = useState<string | null>(null);
  const [previewOk, setPreviewOk] = useState(false);
  const [saving, setSaving] = useState(false);
  // 编辑保存后立即以新源码渲染，不等父级 content 回流（避免闪烁）；props 变化时重新同步。
  const [applied, setApplied] = useState(chart);
  const dark = useIsDark();

  useEffect(() => {
    setApplied(chart);
    setText(chart);
    setEditing(false);
    // 正文刷新 / 图表被改：旧 SVG 已失效，全屏层跟着关掉，避免看到上一版图
    setZoomSvg(null);
    setErr(null);
    setDegraded(false);
  }, [chart]);

  // 主渲染：sanitize → 失败降级（剥装饰语句）→ 仍失败报错
  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const svg = await renderChart(`mermaid-${seq++}`, stripInit(sanitizeMermaid(applied)), dark);
        if (!alive || !ref.current) return;
        ref.current.innerHTML = svg;
        setErr(null);
        setDegraded(false);
      } catch (e1) {
        try {
          const stripped = stripInit(sanitizeMermaid(stripMermaidDecorations(applied)));
          const svg = await renderChart(`mermaid-dg-${seq++}`, stripped, dark);
          if (!alive || !ref.current) return;
          ref.current.innerHTML = svg;
          setErr(errMsg(e1));
          setDegraded(true);
        } catch (e2) {
          if (!alive) return;
          setDegraded(false);
          setErr(errMsg(e2));
        }
      }
    })();
    return () => {
      alive = false;
    };
  }, [applied, dark]);

  // 编辑预览（防抖）：编辑值能解析 → 允许保存
  useEffect(() => {
    if (!editing) return;
    const t = window.setTimeout(async () => {
      try {
        await renderChart(`mermaid-edit-${seq++}`, stripInit(sanitizeMermaid(text)), dark);
        setPreviewErr(null);
        setPreviewOk(true);
      } catch (e) {
        setPreviewOk(false);
        setPreviewErr(errMsg(e));
      }
    }, EDITOR_DEBOUNCE_MS);
    return () => window.clearTimeout(t);
  }, [text, editing, dark]);

  // 进入编辑态：以当前生效源码为编辑初值
  const startEdit = useCallback(() => {
    setText(applied);
    setEditing(true);
  }, [applied]);

  // 保存回文档：上层负责在原文档定位替换并落库（版本链 / 反思过期由后端统一处理）。
  const saveToDoc = useCallback(async () => {
    if (!onSave || !previewOk) return;
    setSaving(true);
    try {
      await onSave(text);
      setApplied(text);
      setEditing(false);
      setErr(null);
      setDegraded(false);
    } finally {
      setSaving(false);
    }
  }, [onSave, previewOk, text]);

  // 仅本地应用（无保存链路时的出口，如只读场景）：以编辑值重渲染，不写文档。
  const applyLocally = useCallback(() => {
    setApplied(text);
    setEditing(false);
    setErr(null);
    setDegraded(false);
  }, [text]);

  if (editing) {
    return (
      <div className="my-3 overflow-hidden rounded-lg border border-border bg-card" data-testid="mermaid-editor">
        <div className="flex flex-wrap items-center justify-between gap-1 border-b border-border bg-muted/50 px-3 py-2">
          <p className="text-[12px] font-medium text-foreground">
            {err ? "图表渲染失败，请修正源码" : "编辑图表源码"}
          </p>
          {onSave && (
            <p className="text-[11px] text-muted-foreground">
              保存会写回阶段产出并进版本链（下游将标记「上游已变更」）
            </p>
          )}
        </div>
        <div className="grid gap-3 p-3 md:grid-cols-2">
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            spellCheck={false}
            rows={12}
            className="w-full rounded-md border border-border bg-muted/30 p-3 font-mono text-[12px] leading-5 text-foreground outline-none focus:border-brand"
          />
          <div className="min-h-[120px] rounded-md border border-border bg-muted/30 p-2">
            {previewOk ? (
              <p className="mb-1 text-[11px] font-medium text-emerald-600">✓ 预览正常，可保存回文档</p>
            ) : previewErr ? (
              <p className="mb-1 break-all text-[11px] font-medium text-red-600">✗ 预览失败：{previewErr}</p>
            ) : (
              <p className="mb-1 text-[11px] text-muted-foreground">输入源码后自动预览…</p>
            )}
            {previewOk && (
              <div className="flex justify-center overflow-auto">
                <EditPreview text={text} dark={dark} />
              </div>
            )}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 border-t border-border bg-muted/30 px-3 py-2">
          {onSave && (
            <button
              type="button"
              onClick={saveToDoc}
              disabled={!previewOk || saving}
              className={cnBtn(previewOk && !saving)}
            >
              {saving ? "保存中…" : "保存回文档"}
            </button>
          )}
          <button type="button" onClick={applyLocally} className={cnBtn(true)}>
            仅更新预览
          </button>
          <button
            type="button"
            onClick={() => { setEditing(false); setText(applied); }}
            className="rounded-md px-3 py-1.5 text-[12px] text-muted-foreground hover:text-foreground"
          >
            取消
          </button>
        </div>
      </div>
    );
  }

  if (err) {
    // 渲染失败（降级也失败）：错误块 + 修正入口
    return (
      <div className="my-3">
        <div className="overflow-auto rounded-lg border border-red-200 bg-red-50 p-3 text-[12px] leading-5 text-red-700">
          <p className="mb-1 font-semibold">⚠️ Mermaid 渲染失败（源码已保留，可手工修正）</p>
          <pre className="whitespace-pre-wrap"><code>{chart}</code></pre>
          <p className="mt-1 break-all text-[11px] text-red-500">错误：{err}</p>
        </div>
        <div className="mt-2 flex items-center gap-2">
          <button type="button" onClick={startEdit} className={cnBtn(true)}>
            修正此图
          </button>
          {!onSave && (
            <span className="text-[11px] text-muted-foreground">当前为只读场景，仅支持本地预览修正</span>
          )}
        </div>
      </div>
    );
  }

  // 渲染成功（含降级成功）：图 + 放大/编辑入口 + 降级提示（文字说明，不只靠颜色）
  return (
    <div className="relative my-3">
      <div
        ref={ref}
        data-testid="mermaid-canvas"
        className="flex justify-center overflow-auto rounded-lg border border-border bg-card p-3"
      />
      <div className="absolute right-2 top-2 flex items-center gap-1">
        <button
          type="button"
          onClick={() => setZoomSvg(ref.current?.innerHTML ?? null)}
          title="放大全屏查看（滚轮缩放 / 拖拽平移）"
          className="flex items-center gap-1 rounded-md border border-border bg-card px-2 py-1 text-[11px] text-muted-foreground shadow-sm hover:text-foreground"
        >
          <Maximize2 className="h-3 w-3" aria-hidden /> 放大
        </button>
        <button
          type="button"
          onClick={startEdit}
          className="flex items-center gap-1 rounded-md border border-border bg-card px-2 py-1 text-[11px] text-muted-foreground shadow-sm hover:text-foreground"
        >
          <Pencil className="h-3 w-3" aria-hidden /> 编辑
        </button>
      </div>
      {degraded && (
        <p className="mt-1 text-[11px] text-amber-600">
          已降级渲染：本图样式语句无法解析，配色 / 状态标注被忽略，仅保留结构与连线；可点「编辑」修正源码。
        </p>
      )}
      <MermaidFullscreenDialog svgHtml={zoomSvg} onClose={() => setZoomSvg(null)} />
    </div>
  );
}

// 编辑面板右侧实时预览：独立小组件，避免与主渲染 effect 互相干扰
function EditPreview({ text, dark }: { text: string; dark: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let alive = true;
    renderChart(`mermaid-pv-${seq++}`, stripInit(sanitizeMermaid(text)), dark)
      .then((svg) => {
        if (alive && ref.current) ref.current.innerHTML = svg;
      })
      .catch(() => { /* 解析失败由上层状态行提示 */ });
    return () => { alive = false; };
  }, [text, dark]);
  return <div ref={ref} />;
}

function cnBtn(enabled: boolean): string {
  return [
    "rounded-md border px-3 py-1.5 text-[12px] font-medium transition",
    enabled
      ? "border-brand/40 bg-brand/10 text-brand hover:bg-brand/20"
      : "border-border bg-muted/40 text-muted-foreground opacity-50",
  ].join(" ");
}
