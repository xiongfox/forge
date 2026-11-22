import { describe, it, expect, vi, afterEach } from "vitest";
import { cleanup, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { StageStepper } from "./StageStepper";
import type { StageInfo } from "../lib/api";

// mermaid 在 jsdom 下没有 SVG getBBox，渲染必失败 —— 替换成固定 SVG。
vi.mock("mermaid", () => ({
  default: {
    initialize: vi.fn(),
    render: vi.fn(() => Promise.resolve({ svg: '<svg data-mock="mermaid"></svg>' })),
  },
}));

afterEach(() => cleanup());

function mkStage(over: Partial<StageInfo> & { id: string }): StageInfo {
  return {
    order: 1, name: over.id, label: over.id, kind: "doc", roles: [],
    acceptance: [], input_doc_types: [], status: "pending", has_draft: false,
    runnable: true, gate_missing: [],
    ...over,
  } as StageInfo;
}

/**
 * 右栏双视图的行为契约：
 * ① 默认是列表（读单点状态）；
 * ② 可切到画布（读依赖拓扑 + 回流 / 打回）；
 * ③ 画布视图下画布加宽（212px 放不下拓扑图）；
 * ④ 两个视图的入口始终可见（别把切换器藏进某个视图里）。
 */
describe("StageStepper · 列表 / 画布双视图", () => {
  const stages = [
    mkStage({ id: "research", order: 1, label: "需求调研", status: "confirmed" }),
    mkStage({ id: "plan", order: 2, label: "方案设计", input_doc_types: ["research"], status: "draft" }),
  ];

  function renderStepper() {
    return render(
      <StageStepper
        stages={stages}
        currentId="plan"
        viewingId={null}
        activeStage={stages[1]}
        onSwitch={() => {}}
      />,
    );
  }

  it("默认列表视图：显示节点列表，不显示画布", () => {
    const { container } = renderStepper();
    expect(screen.getByRole("button", { name: /列表/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByText("流程画布")).not.toBeInTheDocument();
    expect(container.innerHTML).toContain("w-[212px]");
  });

  it("切到画布视图：出现画布与图例，右栏加宽", async () => {
    const { container } = renderStepper();
    fireEvent.click(screen.getByRole("button", { name: /画布/ }));
    expect(screen.getByText("流程画布")).toBeInTheDocument();
    expect(screen.getByText("图例")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /画布/ })).toHaveAttribute("aria-pressed", "true");
    expect(container.innerHTML).toContain("w-[360px]");
    await waitFor(() => expect(document.querySelector("svg[data-mock='mermaid']")).toBeTruthy());
  });

  it("切回列表：画布消失，宽度回到 212px", () => {
    const { container } = renderStepper();
    fireEvent.click(screen.getByRole("button", { name: /画布/ }));
    fireEvent.click(screen.getByRole("button", { name: /列表/ }));
    expect(screen.queryByText("流程画布")).not.toBeInTheDocument();
    expect(container.innerHTML).toContain("w-[212px]");
  });
});
