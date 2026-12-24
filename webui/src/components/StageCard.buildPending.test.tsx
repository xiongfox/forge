// StageCard · 构建阶段待确认事项的确认入口（2026-12-18 缺陷回归）。
//
// 背景：build 阶段有 changed_files 时默认停在「变更文件」视图，待确认事项此前只
// 渲染在「构建文档」页签的 MarkdownView 里 → 门禁弹窗「去逐项确认」找不到
// [data-pending-section] 锚点，用户看不到任何可确认的地方（点按钮也毫无反应）。
// 锁住：changes 视图下待确认区可见、带锚点、可提交确认，且变更文件清单仍在。
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { StageCard } from "./StageCard";
import type { StageInfo } from "../lib/api";

function mkBuildStage(): StageInfo {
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
    pending_items: [
      {
        text: "写权限被拒绝导致代码未落地，请决定放行方式",
        needs_input: true,
        input_hint: "确认采用哪种放行方式",
        suggestion: "重跑本阶段",
      },
      { text: "反向依赖不可行（pom 已核验）", suggestion: "" },
    ],
  } as unknown as StageInfo;
}

const DOC = "# 构建\n\n## 待确认事项\n\n- [ ] 反向依赖不可行（pom 已核验）\n";

function renderCard(onConfirmPending = vi.fn()) {
  render(
    <StageCard
      stage={mkBuildStage()}
      content={DOC}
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
      requirementId="build-pending-test"
      onConfirmPending={onConfirmPending}
    />,
  );
  return { onConfirmPending };
}

describe("StageCard · 构建阶段待确认事项不藏在正文页签", () => {
  it("默认「变更文件」视图下渲染待确认区并带定位锚点", () => {
    renderCard();
    // 仍是变更文件视图（变更清单在），而非被强行切到构建文档
    expect(screen.getByText("src/A.java")).toBeInTheDocument();
    // 待确认区可见且有锚点：门禁弹窗「去逐项确认」能滚到这里
    expect(screen.getByText("待确认事项")).toBeInTheDocument();
    expect(document.querySelector("[data-pending-section]")).not.toBeNull();
    expect(screen.getByText("写权限被拒绝导致代码未落地，请决定放行方式")).toBeInTheDocument();
  });

  it("待确认项可直接在变更文件视图提交确认", () => {
    const { onConfirmPending } = renderCard();
    expect(document.querySelector("[data-pending-section]")).not.toBeNull();
    // 非 needs_input 项：不填意见直接点「确认此项」（needs_input 项按钮禁用，排除）
    const btns = screen
      .getAllByRole("button", { name: /确认此项/ })
      .filter((b) => !(b as HTMLButtonElement).disabled);
    expect(btns).toHaveLength(1);
    fireEvent.click(btns[0]);
    expect(onConfirmPending).toHaveBeenCalledWith("反向依赖不可行（pom 已核验）", undefined);
  });
});
