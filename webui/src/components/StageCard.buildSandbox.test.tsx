// StageCard · 构建隔离副本卡片接入（P0，2026-12-19）。
// 阶段总览带回 build_sandbox 时渲染副本面板；没有时不渲染（不打扰旧数据/未隔离场景）。
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { StageCard } from "./StageCard";
import type { StageInfo } from "../lib/api";

vi.mock("../lib/api/http", () => ({
  jget: vi.fn(),
  jreq: vi.fn(),
}));

function mkStage(withSandbox: boolean): StageInfo {
  return {
    id: "build",
    order: 4,
    name: "Build · 构建",
    label: "构建",
    kind: "code",
    roles: ["开发工程师"],
    acceptance: ["代码落地"],
    input_doc_types: ["design"],
    status: "draft",
    has_draft: true,
    runnable: true,
    gate_missing: [],
    provider: "ollama",
    model: "chat",
    execution_mode: "self",
    writes_code: true,
    changed_files: { added: ["src/A.java"], modified: [], deleted: [] },
    build_sandbox: withSandbox
      ? {
          codebase_id: "codebase:order",
          name: "订单系统",
          path: "/tmp/forge_sandbox/req1/codebase-order",
          branch: "forge/req1-codebase-order",
          base_branch: "main",
          alive: true,
          dirty: true,
          dirty_files: 2,
          commits_ahead: 0,
          unapplied: true,
        }
      : null,
  } as unknown as StageInfo;
}

function renderCard(stage: StageInfo) {
  render(
    <StageCard
      stage={stage}
      content={"# 构建\n"}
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
      requirementId="sandbox-panel-test"
    />,
  );
}

describe("StageCard · 构建副本面板", () => {
  it("阶段带 build_sandbox 时渲染副本路径与未合入改动", () => {
    renderCard(mkStage(true));
    expect(screen.getByText("构建副本（隔离区）")).toBeInTheDocument();
    expect(screen.getByText("/tmp/forge_sandbox/req1/codebase-order")).toBeInTheDocument();
    expect(screen.getByText("有未合入改动")).toBeInTheDocument();
  });

  it("没有 build_sandbox 时不渲染副本面板", () => {
    renderCard(mkStage(false));
    expect(screen.queryByText("构建副本（隔离区）")).not.toBeInTheDocument();
  });

  it("构建副本待处理拦截：提示条标题说清原因，点「处理构建副本」滚动到副本面板", () => {
    const stage = mkStage(true);
    stage.last_run = {
      result: "blocked",
      blocked_type: "build_sandbox_pending",
      reason_detail: "⛔ 构建副本待处理：上次构建的隔离副本中还有未合入的改动（订单系统）",
      attempts: 3,
      duration_ms: 1200,
    } as unknown as StageInfo["last_run"];
    renderCard(stage);

    // 不再显示「上游阶段异常」那类兜底归因，标题直说构建副本待处理
    expect(screen.getByText("运行被拦截：构建副本待处理")).toBeInTheDocument();
    expect(screen.getByText("构建副本（隔离区）")).toBeInTheDocument();

    const btn = screen.getByRole("button", { name: /处理构建副本/ });
    // 面板外层是滚动锚点：handler 调 scrollIntoView（jsdom 未实现，这里补桩观测）
    const anchor = document.querySelector("[data-build-sandbox]")!.parentElement as HTMLElement;
    const spy = vi.fn();
    (anchor as any).scrollIntoView = spy;
    fireEvent.click(btn);
    expect(spy).toHaveBeenCalledTimes(1);
  });
});
