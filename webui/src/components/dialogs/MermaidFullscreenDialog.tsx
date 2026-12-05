import { useCallback, useEffect, useRef, useState } from "react";
import { Maximize2, Minus, Plus, Scan } from "lucide-react";
import { Button, Modal } from "../ui";

const MIN_SCALE = 0.25;
const MAX_SCALE = 4;
const ZOOM_STEP = 1.25;

const clamp = (n: number) => Math.min(MAX_SCALE, Math.max(MIN_SCALE, n));

/**
 * Mermaid 图全屏查看层。
 *
 * 直接复用卡片里已渲染好的 SVG（同一份源码、同一套主题 / 降级结果），不在弹窗里
 * 二次调用 mermaid.render——避免 id 冲突、主题竞争，也保证「看到的就是文档里的图」。
 *
 * 交互：滚轮以指针为锚点缩放、按住拖拽平移、双击 /「适应窗口」回到整图可见、Esc 关闭。
 * 缩放状态全部是查看层本地状态，不影响文档；关闭后卡片视图原样保留。
 */
export function MermaidFullscreenDialog({ svgHtml, onClose }: {
  /** 卡片里 Mermaid 渲染完成后的 SVG HTML；null = 关闭 */
  svgHtml: string | null;
  onClose: () => void;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const [scale, setScale] = useState(1);
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);
  // 事件监听只挂一次，用 ref 读最新视图状态，避免 scale/offset 变化反复重绑 wheel
  const viewRef = useRef({ scale, offset });
  viewRef.current = { scale, offset };
  const autoFitRef = useRef(true);
  const dragRef = useRef<{ x: number; y: number; ox: number; oy: number } | null>(null);

  const fit = useCallback((manual = false) => {
    // 打开弹窗时的 rAF 自动适应可能被用户抢先的缩放/拖拽改变：这时不能再把
    // 手动缩放覆盖回 1。手动点击「适应窗口」/ 双击则总是执行（manual=true）。
    if (!manual && !autoFitRef.current) return;
    const vp = viewportRef.current;
    const svg = vp?.querySelector("svg");
    if (!vp || !svg) return;
    const box = vp.getBoundingClientRect();
    const vb = (svg as SVGSVGElement).viewBox?.baseVal;
    const w = vb?.width || svg.getBoundingClientRect().width;
    const h = vb?.height || svg.getBoundingClientRect().height;
    autoFitRef.current = true;
    if (!box.width || !box.height || !w || !h) {
      setScale(1);
      setOffset({ x: 0, y: 0 });
      return;
    }
    // 留 48px 呼吸区：整图贴边不好读，也不方便看清连线端点
    setScale(clamp(Math.min((box.width - 48) / w, (box.height - 48) / h)));
    setOffset({ x: 0, y: 0 });
  }, []);

  useEffect(() => {
    if (!svgHtml) return;
    // mermaid 输出常带 width="100%" + max-width：在查看层里会撑满容器，导致按 viewBox
    // 算出的适应比例失真。固定成 viewBox 的原始尺寸，缩放/平移才有确定的坐标系。
    const svg = viewportRef.current?.querySelector("svg");
    const vb = (svg as SVGSVGElement | undefined)?.viewBox?.baseVal;
    if (svg && vb?.width && vb?.height) {
      svg.setAttribute("width", String(vb.width));
      svg.setAttribute("height", String(vb.height));
      (svg as SVGSVGElement).style.maxWidth = "none";
    }
    setScale(1);
    setOffset({ x: 0, y: 0 });
    autoFitRef.current = true;
    const raf = requestAnimationFrame(() => fit());
    return () => cancelAnimationFrame(raf);
  }, [svgHtml, fit]);

  // 弹窗尺寸变化（窗口缩放 / 侧栏展开）时，若用户还没手动缩放过就重新适应
  useEffect(() => {
    if (!svgHtml || typeof ResizeObserver === "undefined") return;
    const vp = viewportRef.current;
    if (!vp) return;
    const ro = new ResizeObserver(() => { if (autoFitRef.current) fit(); });
    ro.observe(vp);
    return () => ro.disconnect();
  }, [svgHtml, fit]);

  const zoomAt = useCallback((nextScale: number, px = 0, py = 0) => {
    autoFitRef.current = false;
    const { scale: prev, offset: cur } = viewRef.current;
    const next = clamp(nextScale);
    const k = next / prev;
    setScale(next);
    setOffset({ x: px - (px - cur.x) * k, y: py - (py - cur.y) * k });
  }, []);

  const zoomBy = useCallback((factor: number) => {
    zoomAt(viewRef.current.scale * factor);
  }, [zoomAt]);

  const reset = useCallback(() => {
    autoFitRef.current = false;
    setScale(1);
    setOffset({ x: 0, y: 0 });
  }, []);

  // React 的 onWheel 是被动监听，preventDefault 无效——必须原生挂 { passive: false }，
  // 否则滚轮会先滚动页面 / 弹窗内容，图反而没放大。
  useEffect(() => {
    const vp = viewportRef.current;
    if (!vp || !svgHtml) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const box = vp.getBoundingClientRect();
      zoomAt(
        viewRef.current.scale * Math.exp(-e.deltaY * 0.0015),
        e.clientX - box.left - box.width / 2,
        e.clientY - box.top - box.height / 2,
      );
    };
    vp.addEventListener("wheel", onWheel, { passive: false });
    return () => vp.removeEventListener("wheel", onWheel);
  }, [svgHtml, zoomAt]);

  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    autoFitRef.current = false;
    dragRef.current = { x: e.clientX, y: e.clientY, ox: offset.x, oy: offset.y };
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
  };
  const onPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const d = dragRef.current;
    if (!d) return;
    setOffset({ x: d.ox + e.clientX - d.x, y: d.oy + e.clientY - d.y });
  };
  const endDrag = () => { dragRef.current = null; setDragging(false); };

  return (
    <Modal
      open={!!svgHtml}
      onClose={onClose}
      title="图表全屏查看"
      description="滚轮缩放 · 按住拖拽平移 · 双击适应窗口 · Esc 关闭"
      width="max-w-[96vw]"
      actions={
        <div className="flex items-center gap-1">
          <Button size="sm" variant="ghost" title="缩小" aria-label="缩小图表"
            onClick={() => zoomBy(1 / ZOOM_STEP)}>
            <Minus className="h-4 w-4" />
          </Button>
          <button type="button" title="点击恢复 100%" onClick={reset}
            className="min-w-[52px] rounded-md px-1 text-xs tabular-nums text-muted-foreground hover:bg-muted hover:text-foreground">
            {Math.round(scale * 100)}%
          </button>
          <Button size="sm" variant="ghost" title="放大" aria-label="放大图表"
            onClick={() => zoomBy(ZOOM_STEP)}>
            <Plus className="h-4 w-4" />
          </Button>
          <Button size="sm" variant="ghost" title="适应窗口" aria-label="适应窗口"
            onClick={() => fit(true)}>
            <Scan className="h-4 w-4" />
          </Button>
        </div>
      }
    >
      <div
        ref={viewportRef}
        data-testid="mermaid-zoom-viewport"
        className="relative h-[70vh] w-full select-none overflow-hidden rounded-xl border border-border bg-muted/30"
        style={{ cursor: dragging ? "grabbing" : "grab" }}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onDoubleClick={() => fit(true)}
      >
        <div
          data-testid="mermaid-zoom-content"
          className="flex h-full w-max min-w-full items-center justify-center"
          style={{ transform: `translate(${offset.x}px, ${offset.y}px) scale(${scale})`, transformOrigin: "center center" }}
          dangerouslySetInnerHTML={{ __html: svgHtml || "" }}
        />
      </div>
      <p className="mt-2 flex items-center gap-1.5 text-[11px] text-muted-foreground">
        <Maximize2 className="h-3 w-3 shrink-0" aria-hidden />
        查看层仅调整显示比例，不会修改阶段产出；如需改图请关闭后使用卡片内的「编辑」。</p>
    </Modal>
  );
}
