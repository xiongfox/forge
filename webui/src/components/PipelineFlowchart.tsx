import { useEffect, useRef, useState } from "react";
import { configureMermaid } from "../lib/mermaidSetup";

/**
 * 编排面板的流程图画布：直接把 mermaid 源码渲染出来，观感与文档里由 LLM 画出的
 * 流程图完全一致（同一套 dagre 布局 / 圆角节点 / 贝塞尔连线 / 箭头）。
 *
 * 与 MarkdownView 里的 `Mermaid` 组件的差别只在交互——这里把图当编辑画布用：
 * - **单击节点** → 展开下方该阶段的上游编辑面板（改依赖）；
 * - **从一个节点拖到另一个节点** → 连一条依赖边（谁依赖谁按执行顺序自动定）；
 * - **单击连线** → 断开这条依赖。
 *
 * 之所以能在 mermaid 的 SVG 上做这些：渲染结束后给 `g.node` 打上 `data-stage-id`
 * 并挂指针事件；边的 id 里带着两端节点 key（`L-n0-n1-0`），解析后映射回阶段 id。
 * 全局配置统一走 lib/mermaidSetup.ts（不再各自维护 initialized 单例）；主题由
 * buildPipelineFlowchart 生成的 %%{init}%% 单图指令决定，不抢 mermaid 的全局 config。
 */
// 每次 render 必须用全新 id：mermaid 会在 body 里短暂创建同名临时节点
let seq = 0;

/** 拖拽连线所需的 DOM 坐标换算：把屏幕坐标换成 mermaid SVG 的用户坐标。 */
function toUser(svg: SVGSVGElement, clientX: number, clientY: number) {
  const anySvg = svg as SVGSVGElement & {
    getScreenCTM?: () => DOMMatrix | null;
    createSVGPoint?: () => SVGPoint;
  };
  try {
    const ctm = anySvg.getScreenCTM?.();
    const pt = anySvg.createSVGPoint?.();
    // jsdom 里两者都不存在（或返回 null），静默回落到 box 比例换算
    if (ctm && pt) {
      pt.x = clientX;
      pt.y = clientY;
      const p = pt.matrixTransform(ctm.inverse());
      return { x: p.x, y: p.y };
    }
  } catch {
    /* 继续走兜底 */
  }
  const box = svg.getBoundingClientRect();
  const vb = svg.viewBox?.baseVal;
  const w = vb?.width || box.width || 1;
  const h = vb?.height || box.height || 1;
  return {
    x: ((clientX - box.left) / (box.width || w)) * w,
    y: ((clientY - box.top) / (box.height || h)) * h,
  };
}

/** 节点中心（用户坐标）：优先用屏幕矩形折算（已含祖先 transform），拿不到再用 bbox。 */
function nodeCenter(g: SVGGElement, svg: SVGSVGElement) {
  // getBBox 返回的是「元素自身坐标系」，不含父级 transform —— mermaid 把节点形状
  // 放在带 translate 的 g 里，直接用 bbox 会把起点算到画布左上角，所以先走屏幕矩形。
  const box = g.getBoundingClientRect();
  if (box.width || box.height) {
    return toUser(svg, box.left + box.width / 2, box.top + box.height / 2);
  }
  const shape = g.querySelector<SVGGraphicsElement>("rect, polygon, circle, ellipse, path");
  if (shape) {
    try {
      const b = shape.getBBox();
      if (b && (b.width || b.height)) {
        return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
      }
    } catch {
      /* jsdom 无 getBBox */
    }
  }
  return { x: 0, y: 0 };
}

/**
 * 从边 id 解出两端节点 key。mermaid 的边 id 形如 `L-n0-n1-0`（个别版本带
 * renderId 前缀）；解析失败时退回「在 id 里按出现顺序找两个已知 key」。
 */
function edgeKeys(id: string, keys: string[]): [string, string] | null {
  const m = /(?:^|-)L[-_]([A-Za-z0-9_]+)[-_]([A-Za-z0-9_]+)[-_]\d+$/.exec(id);
  if (m && keys.includes(m[1]) && keys.includes(m[2])) return [m[1], m[2]];
  const hits = keys.filter((k) => new RegExp(`(^|[-_])${k}([-_]|$)`).test(id));
  if (hits.length !== 2) return null;
  hits.sort((a, b) => id.indexOf(a) - id.indexOf(b));
  return [hits[0], hits[1]];
}

/** 图上的鼠标语义样式：悬停节点加粗、悬停连线变红（提示可断开）。 */
const INTERACTION_CSS = `
  g.node { cursor: grab; }
  g.node.flow-node-hover > rect,
  g.node.flow-node-hover > polygon,
  g.node.flow-node-hover > path {
    stroke: var(--interactive) !important;
    stroke-width: 2.5px !important;
    filter: drop-shadow(0 0 3px color-mix(in srgb, var(--interactive) 55%, transparent));
  }
  /* 箭头跟着连线颜色走：linkStyle 只改 path 的 stroke，箭头是独立的 marker。
     context-stroke 从引用它的 path 取色（Chrome / 新版 Safari 支持）；不支持的
     浏览器会丢弃这条声明，回落到 mermaid 的深灰箭头，不影响可读性。 */
  .marker { fill: context-stroke !important; stroke: context-stroke !important; }
  path.flowchart-link { cursor: pointer; }
  /* 悬停用紫色而不是红色：线本身已按状态染色（红=需重跑），再用红色标交互会分不清
     「这条边是红色的」和「鼠标正指着这条边」。紫色与节点悬停高亮同一套。 */
  path.flowchart-link:hover {
    stroke: var(--interactive) !important;
    stroke-width: 2.5px !important;
  }
`;

export function PipelineFlowchart({
  chart,
  idByKey,
  onNodeClick,
  onConnect,
  onCutEdge,
  className,
}: {
  /** buildPipelineFlowchart 产出的 mermaid 源码 */
  chart: string;
  /** mermaid 节点 key（n0 / n1 …）→ 阶段 id */
  idByKey: Record<string, string>;
  /** 单击节点回调：参数为阶段 id */
  onNodeClick?: (stageId: string) => void;
  /** 拖拽连线：from / to 是两个阶段 id（谁依赖谁由父组件按执行顺序判定） */
  onConnect?: (from: string, to: string) => void;
  /** 单击连线：断开 from → to 这条依赖（from 是上游阶段 id） */
  onCutEdge?: (from: string, to: string) => void;
  className?: string;
}) {
  const host = useRef<HTMLDivElement | null>(null);
  const [err, setErr] = useState<string | null>(null);
  // 回调与映射放进 ref：父组件每次渲染都会重建对象，不应触发重新渲染
  const cbRef = useRef({ onNodeClick, onConnect, onCutEdge });
  cbRef.current = { onNodeClick, onConnect, onCutEdge };
  const mapRef = useRef(idByKey);
  mapRef.current = idByKey;

  useEffect(() => {
    let alive = true;
    setErr(null);
    // SVG 属性不支持 var()，从 :root 读当前主题的交互色；主题切换会改变 chart 并触发
    // 本 effect 重跑，因此暗色下的 --interactive 会随之生效（旧实现把亮色紫写死）。
    const interactive = getComputedStyle(document.documentElement)
      .getPropertyValue("--interactive").trim() || "#7c3aed";
    const cid = `pipeline-flow-${++seq}`;
    // 挂到 window 上的拖拽监听（指针离开 svg 也要能继续追踪 / 正确收尾）
    const disposers: (() => void)[] = [];

    // 动态 import：与文档内图表共用同一份按需 chunk，不进首屏 modulepreload
    import("mermaid")
      .then(({ default: mermaid }) => {
        if (!alive) return null;
        configureMermaid(mermaid);
        return mermaid.render(cid, chart);
      })
      .then((result) => {
        if (!result) return;
        const { svg } = result;
        if (!alive || !host.current) return;
        host.current.innerHTML = svg;
        const root = host.current.querySelector("svg") as SVGSVGElement | null;
        if (!root) return;
        // mermaid 自己会把 svg 的 style 写成 `max-width: <内容真实宽度>` + width:100%：
        // 容器窄时等比缩小、容器宽时保持原尺寸。**绝不能覆盖成 max-width:100%**——
        // 那样「全部断开」（所有阶段落在同一层、内容很窄）会被拉满整个容器，
        // 节点看着像一排巨型按钮，正是「节点太大」的来源。
        root.style.height = "auto";

        // 交互样式注入：节点悬停加粗、连线悬停变红
        const style = document.createElementNS("http://www.w3.org/2000/svg", "style");
        style.textContent = INTERACTION_CSS;
        root.insertBefore(style, root.firstChild);

        const map = mapRef.current;
        const keys = Object.keys(map);
        const nodeSid = new Map<SVGGElement, string>();
        root.querySelectorAll<SVGGElement>("g.node").forEach((g) => {
          // v11 的节点 id 形如 <renderId>-flowchart-n0-0（前缀是本组件传入的 render id）
          const m = /(?:^|-)flowchart-(.+?)-\d+$/.exec(g.id);
          const key = m ? m[1] : keys.find((k) => g.id.includes(`-${k}-`));
          const sid = key ? map[key] : undefined;
          if (!sid) return;
          nodeSid.set(g, sid);
          g.setAttribute("data-stage-id", sid);
          // 用 aria-label 而不是 <title> 子节点：后者会混进 textContent，干扰读屏与测试
          g.setAttribute("aria-label", "单击编辑上游依赖，拖到另一个阶段可连线");
          g.style.touchAction = "none";
        });
        if (!nodeSid.size) return;

        // ---- 拖拽连线：临时线画在同一个 svg 里（跟随缩放与横向滚动）----------
        const layer = document.createElementNS("http://www.w3.org/2000/svg", "g");
        layer.setAttribute("pointer-events", "none");
        const marker = document.createElementNS("http://www.w3.org/2000/svg", "marker");
        marker.setAttribute("id", "flow-drag-arrow");
        marker.setAttribute("viewBox", "0 0 6 6");
        marker.setAttribute("refX", "5.5");
        marker.setAttribute("refY", "3");
        marker.setAttribute("markerWidth", "5");
        marker.setAttribute("markerHeight", "5");
        marker.setAttribute("orient", "auto");
        const arrow = document.createElementNS("http://www.w3.org/2000/svg", "path");
        arrow.setAttribute("d", "M0,0 L6,3 L0,6 z");
        arrow.setAttribute("fill", interactive);
        marker.appendChild(arrow);
        const ghost = document.createElementNS("http://www.w3.org/2000/svg", "path");
        ghost.setAttribute("fill", "none");
        ghost.setAttribute("stroke", interactive);
        ghost.setAttribute("stroke-width", "2");
        ghost.setAttribute("stroke-dasharray", "5 3");
        ghost.setAttribute("marker-end", "url(#flow-drag-arrow)");
        ghost.setAttribute("visibility", "hidden");
        layer.appendChild(marker);
        layer.appendChild(ghost);
        root.appendChild(layer);

        type Drag = { sid: string; x0: number; y0: number; from: { x: number; y: number } };
        let drag: Drag | null = null;
        let moved = false;
        let hover: SVGGElement | null = null;

        const highlight = (g: SVGGElement | null, on: boolean) => {
          g?.classList.toggle("flow-node-hover", on);
        };
        const clearHover = () => {
          highlight(hover, false);
          hover = null;
        };
        const drawGhost = (clientX: number, clientY: number) => {
          if (!drag) return;
          const to = toUser(root, clientX, clientY);
          const { x, y } = drag.from;
          // 中点拉出一点弧度，接近 mermaid 的 basis 曲线手感
          const mx = (x + to.x) / 2;
          ghost.setAttribute(
            "d",
            `M ${x} ${y} C ${mx} ${y}, ${mx} ${to.y}, ${to.x} ${to.y}`,
          );
          ghost.setAttribute("visibility", "visible");
        };

        const onDown = (g: SVGGElement) => (ev: PointerEvent) => {
          const sid = nodeSid.get(g);
          if (!sid || ev.button !== 0) return;
          ev.preventDefault();
          drag = { sid, x0: ev.clientX, y0: ev.clientY, from: nodeCenter(g, root) };
          moved = false;
        };
        const onMove = (ev: PointerEvent) => {
          if (!drag) return;
          if (!moved && Math.hypot(ev.clientX - drag.x0, ev.clientY - drag.y0) > 4) {
            moved = true;
            root.style.cursor = "grabbing";
          }
          if (moved) drawGhost(ev.clientX, ev.clientY);
        };
        const onUp = () => {
          if (!drag) return;
          const d = drag;
          const target = moved && hover && nodeSid.get(hover) !== d.sid
            ? nodeSid.get(hover)
            : undefined;
          drag = null;
          root.style.cursor = "";
          ghost.setAttribute("visibility", "hidden");
          clearHover();
          if (moved) {
            if (target) cbRef.current.onConnect?.(d.sid, target);
            return;
          }
          // 没拖动 = 单击：展开该阶段的上游编辑面板
          cbRef.current.onNodeClick?.(d.sid);
        };
        const onOver = (ev: PointerEvent) => {
          const g = (ev.target as Element | null)?.closest?.("g.node") as SVGGElement | null;
          if (!g || !nodeSid.has(g) || g === hover) return;
          highlight(hover, false);
          hover = g;
          // 只在拖拽中高亮落点，普通悬停保持 mermaid 原样
          if (moved) highlight(g, true);
        };
        const onOut = (ev: PointerEvent) => {
          const g = (ev.target as Element | null)?.closest?.("g.node") as SVGGElement | null;
          if (!g || g !== hover) return;
          // 在节点内部从图形移到文字也会触发 pointerout，relatedTarget 仍在节点内则忽略
          if (ev.relatedTarget && g.contains(ev.relatedTarget as Node)) return;
          clearHover();
        };

        nodeSid.forEach((_sid, g) => {
          g.addEventListener("pointerdown", onDown(g));
          g.addEventListener("pointerover", onOver);
          g.addEventListener("pointerout", onOut);
        });

        // ---- 边：点击断开。端点从边 id 反解，解析不出来就只作装饰 ----------
        root.querySelectorAll<SVGPathElement>("path.flowchart-link").forEach((p) => {
          const pair = edgeKeys(p.id, keys);
          if (!pair) return;
          const from = map[pair[0]];
          const to = map[pair[1]];
          if (!from || !to) return;
          p.setAttribute("data-edge", `${from}>${to}`);
          const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
          title.textContent = "点击断开这条依赖";
          p.appendChild(title);
          const cut = (ev: Event) => {
            ev.stopPropagation();
            cbRef.current.onCutEdge?.(from, to);
          };
          p.addEventListener("click", cut);
          disposers.push(() => p.removeEventListener("click", cut));
        });

        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
        disposers.push(() => {
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
        });
      })
      .catch((e) => {
        if (alive) setErr(typeof e === "string" ? e : String(e?.message || e));
      });

    return () => {
      alive = false;
      disposers.forEach((fn) => fn());
    };
  }, [chart]);

  return (
    <div className={className}>
      <div
        ref={host}
        data-testid="pipeline-flowchart"
        data-chart={chart}
        className="flex justify-center overflow-x-auto rounded-lg bg-card px-2 py-1"
      />
      {err && (
        <div className="mt-1 rounded-lg border border-red-200 bg-red-50 p-2 text-[11px] text-red-700">
          <p className="font-semibold">流程图渲染失败（源码已保留，可复制到 mermaid 在线编辑器排查）</p>
          <pre className="mt-1 whitespace-pre-wrap font-mono text-[10.5px]">{chart}</pre>
          <p className="mt-1 text-red-500">错误：{err}</p>
        </div>
      )}
    </div>
  );
}
