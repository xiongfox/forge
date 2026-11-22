// StageCard · 运行失败留痕常驻（P0）。
//
// 背景：此前运行失败只剩一枚 3 秒 toast（useStageRun → ui.tsx 的 setTimeout(3000)），
// 卡片上不留任何痕迹 → 事后无法回答「为什么失败 / 试了几次 / 是不是被打断」。
// 这里锁住：失败 / 中断 / 被拦截在卡片上有徽标 + 详情条，且**不改写**产出主状态
// （8 态仍由 stageState.ts 决定）。
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { StageCard } from "./StageCard";
import type { StageInfo, RunSummary } from "../lib/api";

function mkStage(over: Partial<StageInfo> = {}): StageInfo {
  return {
    id: "research",
    order: 1,
    name: "Research · 需求调研",
    label: "需求调研",
    kind: "doc",
    roles: ["产品经理"],
    acceptance: ["有可行性结论"],
    input_doc_types: [],
    status: "pending",
    has_draft: false,
    runnable: true,
    gate_missing: [],
    provider: "ollama",
    model: "chat",
    execution_mode: "self",
    ...over,
  } as StageInfo;
}

function mkRun(over: Partial<RunSummary> = {}): RunSummary {
  return {
    result: "failed",
    attempts: 2,
    failure_reason: "timeout",
    duration_ms: 134_000,
    started_at: "2026-11-18T12:00:00",
    finished_at: "2026-11-18T12:02:14",
    ...over,
  };
}

function renderCard(stage: StageInfo) {
  return render(
    <StageCard
      stage={stage}
      content={null}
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
      requirementId="run-failure-test"
    />,
  );
}

describe("StageCard · 运行失败留痕", () => {
  it("失败：标题栏挂徽标，产出区给详情条（原因 / 次数 / 耗时）", () => {
    renderCard(mkStage({ last_run: mkRun() }));
    expect(screen.getByText("运行失败")).toBeInTheDocument();
    expect(screen.getByText("运行失败：执行超时")).toBeInTheDocument();
    expect(screen.getByText(/第 2 次尝试/)).toBeInTheDocument();
    expect(screen.getByText(/耗时 2m14s/)).toBeInTheDocument();
  });

  it("失败不改写产出主状态（仍是「待运行」，不是「已驳回」）", () => {
    renderCard(mkStage({ last_run: mkRun() }));
    expect(screen.getByText("待运行")).toBeInTheDocument();
  });

  it("中断用琥珀色告警文案，不写成失败", () => {
    renderCard(mkStage({ last_run: mkRun({ result: "interrupted", reason_detail: "进程重启" }) }));
    expect(screen.getByText("已中断")).toBeInTheDocument();
    expect(screen.getByText("运行已中断")).toBeInTheDocument();
  });

  it("成功 / 无运行历史：卡片上不留任何失败痕迹", () => {
    renderCard(mkStage({ last_run: mkRun({ result: "success" }) }));
    expect(screen.queryByText("运行失败")).toBeNull();
    renderCard(mkStage());
    expect(screen.queryByText("运行失败")).toBeNull();
  });
});
