// 右侧「流程进度」· 运行失败留痕（P0）。
//
// 窄栏（212px）放不下完整详情：面板头给总量，节点下给一行短文案，
// 完整原因进 tooltip——但**必须看得见**，不能只剩 3 秒 toast。
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { StageStepper } from "./StageStepper";
import type { StageInfo, RunSummary } from "../lib/api";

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

function mkRun(over: Partial<RunSummary> = {}): RunSummary {
  return {
    result: "failed",
    attempts: 3,
    failure_reason: "timeout",
    started_at: "2026-11-18T12:00:00",
    finished_at: "2026-11-18T12:02:14",
    ...over,
  };
}

function renderStepper(stages: StageInfo[]) {
  return render(
    <StageStepper
      stages={stages}
      currentId={stages[0]?.id ?? null}
      viewingId={null}
      activeStage={stages[0] ?? null}
      onSwitch={() => {}}
    />,
  );
}

describe("StageStepper · 运行失败留痕", () => {
  it("面板头给出失败阶段总数，节点下给出短文案与次数", () => {
    const stages = [
      mkStage({ id: "research", last_run: mkRun() }),
      mkStage({ id: "plan", last_run: mkRun({ result: "success" }) }),
    ];
    renderStepper(stages);
    expect(screen.getByText("1 个阶段运行异常")).toBeInTheDocument();
    expect(screen.getByText("运行失败 · 第 3 次")).toBeInTheDocument();
  });

  it("成功的阶段不产生失败标记", () => {
    const stages = [
      mkStage({ id: "research", last_run: mkRun({ result: "success" }) }),
      mkStage({ id: "plan" }),
    ];
    const { container } = renderStepper(stages);
    expect(screen.queryByText(/个阶段运行异常/)).toBeNull();
    expect(container.textContent).not.toContain("运行失败");
  });

  it("中断也计入异常数（它同样需要人处理）", () => {
    const stages = [mkStage({ id: "research", last_run: mkRun({ result: "interrupted" }) })];
    renderStepper(stages);
    expect(screen.getByText("1 个阶段运行异常")).toBeInTheDocument();
    expect(screen.getByText("已中断 · 第 3 次")).toBeInTheDocument();
  });
});
