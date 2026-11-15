import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { StageStepper } from "./StageStepper";
import type { StageInfo } from "../lib/api";

// 右侧步骤条的状态统一回归：这里锁住过去最容易自相矛盾的三处——
// stale 仍计入 confirmed/total、连接线仍画绿、运行时文案与步骤条各说各话。
function mkStage(over: Partial<StageInfo> & { id: string }): StageInfo {
  return {
    order: 1,
    name: over.id,
    label: over.id,
    kind: "doc",
    roles: [],
    acceptance: [],
    input_doc_types: [],
    status: "pending",
    has_draft: false,
    runnable: true,
    gate_missing: [],
    ...over,
  } as StageInfo;
}

function renderStepper(stages: StageInfo[], extra: Record<string, unknown> = {}) {
  return render(
    <StageStepper
      stages={stages}
      currentId={stages[0]?.id ?? null}
      viewingId={null}
      activeStage={stages[0] ?? null}
      onSwitch={() => {}}
      {...extra}
    />,
  );
}

describe("StageStepper · 8 态统一", () => {
  it("stale 的已确认阶段：不计入 n/total、不画绿线、节点不显示对勾", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed", stale: true, stale_reason: "需求已变更。请重跑" }),
      mkStage({ id: "plan", order: 2, status: "pending" }),
    ];
    const { container } = renderStepper(stages);
    expect(screen.getByText("0/2")).toBeInTheDocument();
    expect(screen.getByText("需重跑")).toBeInTheDocument();
    expect(screen.getByText("1 个阶段需重跑")).toBeInTheDocument();
    expect(container.innerHTML).not.toContain("bg-ok/40");
    expect(container.innerHTML).not.toContain("bg-ok text-white");
    expect(container.querySelector("svg.lucide-check")).toBeNull();
  });

  it("SSE 运行态由 runningStageId 命中：只有该阶段显示运行中", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "pending" }),
      mkStage({ id: "plan", order: 2, status: "confirmed" }),
    ];
    const { container } = renderStepper(stages, { runningStageId: "research" });
    expect(screen.getByText("运行中")).toBeInTheDocument();
    expect(screen.getByText("已确认")).toBeInTheDocument();
    expect(screen.getByText("1/2")).toBeInTheDocument();
    // 运行节点用品牌蓝；已确认节点仍用绿色
    expect(container.innerHTML).toContain("bg-brand text-brand-foreground");
    expect(container.innerHTML).toContain("bg-ok text-white");
  });

  it("六种可同时出现的状态各有唯一短标签，且口径与 STATUS_META / SHORT_LABEL 旧值不再混用", () => {
    const stages = [
      mkStage({ id: "s1", order: 1, status: "pending" }),
      mkStage({ id: "s2", order: 2, status: "pending", runnable: false, gate_missing: ["s1"] }),
      mkStage({ id: "s3", order: 3, status: "draft" }),
      mkStage({ id: "s4", order: 4, status: "confirmed" }),
      mkStage({ id: "s5", order: 5, status: "rejected" }),
      mkStage({ id: "s6", order: 6, status: "confirmed", stale: true }),
    ];
    renderStepper(stages);
    for (const label of ["待运行", "待上游", "待确认", "已确认", "驳回", "需重跑"]) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    // 旧口径里「草稿」「已驳回」与 STATUS_META 的「草稿待确认」「已驳回」并存，现统一
    expect(screen.queryByText("草稿")).toBeNull();
    expect(screen.getByText("1/6")).toBeInTheDocument();
  });

  it("只有「已确认」阶段的连接线画绿", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed" }),
      mkStage({ id: "plan", order: 2, status: "pending" }),
    ];
    const { container } = renderStepper(stages);
    expect(container.innerHTML).toContain("bg-ok/40");
    expect(screen.getByText("1/2")).toBeInTheDocument();
  });
});
