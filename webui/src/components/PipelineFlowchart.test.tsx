import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, waitFor, cleanup } from "@testing-library/react";
import { PipelineFlowchart } from "./PipelineFlowchart";

/**
 * 流程图当编辑画布用：单击节点改上游、拖拽连线、单击连线断开。
 *
 * jsdom 没有 SVG 布局（getBBox / getScreenCTM 都缺），所以 mermaid 走 mock，返回一段
 * 与真实结构对齐的 SVG（节点 `g.node` + 边 `path.flowchart-link`，id 里带两端 key）。
 * 这里验证的是「事件 → 回调」的契约，图形本身由 mermaid 负责。
 */
vi.mock("mermaid", () => {
  const svg = [
    '<svg viewBox="0 0 300 60">',
    '<g class="node default" id="rk-1-flowchart-n0-0"><rect x="0" y="10" width="60" height="30" /></g>',
    '<g class="node default" id="rk-1-flowchart-n1-1"><rect x="120" y="10" width="60" height="30" /></g>',
    '<g class="node default" id="rk-1-flowchart-n2-2"><rect x="240" y="10" width="60" height="30" /></g>',
    '<path class="flowchart-link" id="rk-1-L_n0_n1_0" d="M 60 25 L 120 25" />',
    "</svg>",
  ].join("");
  return {
    default: {
      initialize: vi.fn(),
      render: vi.fn(() => Promise.resolve({ svg })),
    },
  };
});

const ID_BY_KEY = { n0: "research", n1: "design", n2: "build" };

/** 组件的拖拽监听挂在 window 上，用原生事件派发更贴近真实指针行为。 */
function pointer(type: string, opts: MouseEventInit = {}, target: EventTarget = window) {
  target.dispatchEvent(new MouseEvent(type, { bubbles: true, ...opts }));
}

function setup(handlers: {
  onNodeClick?: (id: string) => void;
  onConnect?: (a: string, b: string) => void;
  onCutEdge?: (a: string, b: string) => void;
}) {
  render(
    <PipelineFlowchart
      chart={'flowchart LR\n  n0("调研")\n  n1("设计")\n  n2("构建")\n'}
      idByKey={ID_BY_KEY}
      {...handlers}
    />,
  );
  return screen.getByTestId("pipeline-flowchart");
}

const node = (host: HTMLElement, key: string) =>
  host.querySelector<SVGGElement>(`[data-stage-id="${ID_BY_KEY[key as keyof typeof ID_BY_KEY]}"]`)!;

async function ready(host: HTMLElement) {
  await waitFor(() => expect(host.querySelector("g.node")).toBeTruthy());
  return host;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("PipelineFlowchart 的编辑交互", () => {
  it("渲染后给节点打上阶段 id，并从边 id 反解出依赖两端", async () => {
    const host = await ready(setup({}));
    expect(host.querySelectorAll("g.node[data-stage-id]")).toHaveLength(3);
    expect(node(host, "n0").getAttribute("data-stage-id")).toBe("research");
    // 边 id 形如 <renderId>-L_n0_n1_0：解析成阶段 id 后才可断开
    expect(host.querySelector("path.flowchart-link")!.getAttribute("data-edge"))
      .toBe("research>design");
  });

  it("单击节点（未拖动）= 打开该阶段的上游面板", async () => {
    const onNodeClick = vi.fn();
    const onConnect = vi.fn();
    const host = await ready(setup({ onNodeClick, onConnect }));

    const g = node(host, "n1");
    pointer("pointerdown", { clientX: 10, clientY: 10, button: 0 }, g);
    pointer("pointerup", { clientX: 10, clientY: 10 });
    expect(onNodeClick).toHaveBeenCalledWith("design");
    expect(onConnect).not.toHaveBeenCalled();
  });

  it("从节点拖到另一个节点 = 连一条依赖", async () => {
    const onNodeClick = vi.fn();
    const onConnect = vi.fn();
    const host = await ready(setup({ onNodeClick, onConnect }));

    const from = node(host, "n1");   // design
    const to = node(host, "n2");     // build
    pointer("pointerdown", { clientX: 10, clientY: 10, button: 0 }, from);
    pointer("pointermove", { clientX: 60, clientY: 40 });   // 超过 4px 阈值才算拖动
    pointer("pointerover", {}, to);
    pointer("pointerup", { clientX: 60, clientY: 40 });

    expect(onConnect).toHaveBeenCalledWith("design", "build");
    // 拖动不再触发「打开上游面板」，两种手势互不干扰
    expect(onNodeClick).not.toHaveBeenCalled();
  });

  it("拖到空白处 / 拖回自己 → 不产生连线", async () => {
    const onConnect = vi.fn();
    const onNodeClick = vi.fn();
    const host = await ready(setup({ onConnect, onNodeClick }));

    const g = node(host, "n0");
    pointer("pointerdown", { clientX: 10, clientY: 10, button: 0 }, g);
    pointer("pointermove", { clientX: 80, clientY: 60 });
    pointer("pointerup", { clientX: 80, clientY: 60 });
    expect(onConnect).not.toHaveBeenCalled();

    // 拖回自己同样不该连（自环无意义）
    pointer("pointerdown", { clientX: 10, clientY: 10, button: 0 }, g);
    pointer("pointermove", { clientX: 80, clientY: 60 });
    pointer("pointerover", {}, g);
    pointer("pointerup", { clientX: 80, clientY: 60 });
    expect(onConnect).not.toHaveBeenCalled();
  });

  it("拖拽中给落点节点加高亮类，松手即清除", async () => {
    const host = await ready(setup({ onConnect: vi.fn() }));

    const from = node(host, "n0");
    const to = node(host, "n1");
    pointer("pointerdown", { clientX: 10, clientY: 10, button: 0 }, from);
    pointer("pointermove", { clientX: 70, clientY: 30 });
    pointer("pointerover", {}, to);
    expect(to.classList.contains("flow-node-hover")).toBe(true);

    pointer("pointerup", { clientX: 70, clientY: 30 });
    expect(to.classList.contains("flow-node-hover")).toBe(false);
  });

  it("单击连线 = 断开这条依赖（参数为上游 / 下游阶段 id）", async () => {
    const onCutEdge = vi.fn();
    const host = await ready(setup({ onCutEdge }));
    host.querySelector<SVGPathElement>("path.flowchart-link")!
      .dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onCutEdge).toHaveBeenCalledWith("research", "design");
  });

  it("渲染失败时保留源码，便于复制到 mermaid 在线编辑器排查", async () => {
    const mermaid = (await import("mermaid")).default as unknown as {
      render: ReturnType<typeof vi.fn>;
    };
    mermaid.render.mockRejectedValueOnce(new Error("bad syntax"));
    render(<PipelineFlowchart chart={"flowchart LR\n  n0(("} idByKey={ID_BY_KEY} />);
    await waitFor(() =>
      expect(screen.getByText(/流程图渲染失败/)).toBeInTheDocument());
    expect(screen.getByText(/bad syntax/)).toBeInTheDocument();
  });
});
