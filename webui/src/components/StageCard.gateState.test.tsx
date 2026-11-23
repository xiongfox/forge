// StageCard · 节点门禁结论三态（B1 P3）。
//
// 锁住：只在 scope=confirm 时展示；fresh&&passed=通过、fresh&&阻塞=有 N 项阻塞、
// 指纹失配=已过期；无结论 / 运行前门禁结论不显示。且状态不只靠颜色（有文字 + 符号）。
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { StageCard } from "./StageCard";
import type { StageInfo, GateResult } from "../lib/api";

function mkStage(): StageInfo {
  return {
    id: "research",
    order: 1,
    name: "Research · 需求调研",
    label: "需求调研",
    kind: "doc",
    roles: ["产品经理"],
    acceptance: ["有可行性结论"],
    input_doc_types: [],
    status: "draft",
    has_draft: true,
    runnable: true,
    gate_missing: [],
    provider: "ollama",
    model: "chat",
    execution_mode: "self",
  } as StageInfo;
}

function renderCard(gateResult?: GateResult) {
  return render(
    <StageCard
      stage={mkStage()}
      content="正文"
      running={false}
      streamText=""
      streamThought=""
      editing={false}
      onEditingChange={() => {}}
      onRun={() => {}}
      onConfirm={() => {}}
      onReject={() => {}}
      onSave={() => {}}
      onFullscreen={() => {}}
      llm={{ provider: "ollama", model: "chat" }}
      providers={[]}
      modelsByProvider={{}}
      onLLMChange={() => {}}
      requirementId="gate-state-test"
      gateResult={gateResult}
    />,
  );
}

const base: GateResult = {
  scope: "confirm",
  passed: true,
  fresh: true,
  blockers: [],
  evaluated_at: "2026-11-23T12:00:00",
  node_id: "node-1",
};

describe("StageCard · 节点门禁三态", () => {
  it("无结论：不显示门禁徽章", () => {
    renderCard(undefined);
    expect(screen.queryByText(/节点门禁|门禁结论已过期/)).toBeNull();
  });

  it("scope 非 confirm（运行前门禁）：不显示", () => {
    renderCard({ ...base, scope: "pre_run" });
    expect(screen.queryByText(/节点门禁/)).toBeNull();
  });

  it("fresh + passed：显示「节点门禁·通过」", () => {
    renderCard(base);
    expect(screen.getByText(/节点门禁·通过/)).toBeTruthy();
  });

  it("fresh + 未通过：显示阻塞数量", () => {
    renderCard({ ...base, passed: false, blockers: [
      { code: "interaction_ledger", detail: "台账未闭环" },
      { code: "reflection_unmet", detail: "反思未达标" },
    ] });
    expect(screen.getByText(/节点门禁·2 项阻塞/)).toBeTruthy();
  });

  it("指纹失配：显示「已过期」，不渲染成通过", () => {
    renderCard({ ...base, fresh: false });
    expect(screen.getByText(/门禁结论已过期/)).toBeTruthy();
    expect(screen.queryByText(/节点门禁·通过/)).toBeNull();
  });
});
