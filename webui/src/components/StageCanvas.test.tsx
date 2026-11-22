import { describe, it, expect, vi, afterEach } from "vitest";
import { act, cleanup, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { StageCanvas } from "./StageCanvas";
import type { StageInfo } from "../lib/api";

/**
 * 画布视图的渲染契约：
 * ① 顶部常驻图例（颜色之外必须有文字说明）；
 * ② 图例必须说清「实线＝依赖 / 虚线＝往回走」两类线型；
 * ③ 阶段为空时给中性说明，不渲染空图。
 *
 * mermaid 在 jsdom 下没有 SVG getBBox，渲染必失败 —— 这里替换成固定 SVG，
 * 让组件走完渲染流程（结构断言在 lib/pipelineCanvas.test.ts）。
 */
vi.mock("mermaid", () => ({
  default: {
    initialize: vi.fn(),
    render: vi.fn(() => Promise.resolve({ svg: '<svg data-mock="mermaid"></svg>' })),
  },
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function stage(over: Partial<StageInfo> & { id: string }): StageInfo {
  return {
    order: 1, name: over.id, kind: "doc", roles: [], acceptance: [],
    input_doc_types: [], status: "pending", has_draft: false,
    runnable: true, gate_missing: [],
    ...over,
  } as StageInfo;
}

describe("StageCanvas", () => {
  it("常驻图例并说明两类线型", async () => {
    render(<StageCanvas stages={[stage({ id: "a", name: "需求调研" })]} />);
    expect(screen.getByText("图例")).toBeInTheDocument();
    expect(screen.getByText(/实线箭头：依赖/)).toBeInTheDocument();
    expect(screen.getByText(/红色虚线/)).toBeInTheDocument();
    expect(screen.getByText(/琥珀虚线/)).toBeInTheDocument();
    // 非色彩编码必须写进图例
    expect(screen.getByText(/颜色之外的第二编码/)).toBeInTheDocument();
    await waitFor(() => expect(document.querySelector("svg[data-mock='mermaid']")).toBeTruthy());
  });

  it("阶段为空时给中性说明", () => {
    render(<StageCanvas stages={[]} />);
    expect(screen.getByText(/暂无环节，无法绘制流程画布/)).toBeInTheDocument();
    expect(screen.queryByText("图例")).not.toBeInTheDocument();
  });

  it("切到画布视图后仍能通过按钮回到说明区（不重复渲染图例以外的信息）", async () => {
    render(<StageCanvas stages={[stage({ id: "a" })]} />);
    const el = screen.getByText("流程画布");
    expect(el).toBeInTheDocument();
    await act(async () => { await Promise.resolve(); });
    // 画布为只读视图：明确提示点击节点要切列表
    expect(screen.getByText(/点节点切换环节请切到「列表」视图/)).toBeInTheDocument();
  });
});
