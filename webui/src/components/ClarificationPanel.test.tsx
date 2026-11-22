// ClarificationPanel · intake 澄清轮面板。
//
// 锁定三件事：
// 1. pending 时渲染提示条，展开后逐题展示；
// 2. 提交走 api.updateClarification，成功后回调 onSaved；
// 3. answered / skipped / 无 clarification 时返回 null（不占版面）。
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ClarificationPanel } from "./ClarificationPanel";
import { api, type Requirement } from "../lib/api";

vi.mock("../lib/api", () => ({
  api: {
    updateClarification: vi.fn(),
  },
}));

const pendingReq: Requirement = {
  id: "requirements:r1",
  name: "订单导出",
  content: "优化性能",
  clarification: {
    questions: [
      { key: "acceptance", label: "验收标准", question: "验收标准是什么？" },
      { key: "scope", label: "边界范围", question: "边界在哪？" },
    ],
    answers: {},
    status: "pending",
  },
};

describe("ClarificationPanel", () => {
  beforeEach(() => {
    vi.mocked(api.updateClarification).mockReset();
  });

  it("pending 时渲染提示条，展开后逐题展示", () => {
    render(<ClarificationPanel requirement={pendingReq} onSaved={() => {}} />);
    expect(screen.getByText("需求信息待澄清")).toBeTruthy();
    // 未展开时题目不出现
    expect(screen.queryByText(/验收标准是什么/)).toBeNull();
    fireEvent.click(screen.getByText("需求信息待澄清"));
    expect(screen.getByText(/验收标准是什么/)).toBeTruthy();
    expect(screen.getByText(/边界在哪/)).toBeTruthy();
  });

  it("提交走 updateClarification 并回调 onSaved", async () => {
    const onSaved = vi.fn();
    const updated = { ...pendingReq, clarification: { ...pendingReq.clarification!, status: "answered" as const, answers: { acceptance: "x", scope: "y" } } };
    vi.mocked(api.updateClarification).mockResolvedValue(updated);
    render(<ClarificationPanel requirement={pendingReq} onSaved={onSaved} />);
    fireEvent.click(screen.getByText("需求信息待澄清"));
    fireEvent.click(screen.getByText("保存澄清"));
    await waitFor(() => expect(api.updateClarification).toHaveBeenCalledTimes(1));
    expect(onSaved).toHaveBeenCalledWith(updated);
  });

  it("跳过走 skip=true", async () => {
    const onSaved = vi.fn();
    vi.mocked(api.updateClarification).mockResolvedValue({ ...pendingReq, clarification: { ...pendingReq.clarification!, status: "skipped" as const } });
    render(<ClarificationPanel requirement={pendingReq} onSaved={onSaved} />);
    fireEvent.click(screen.getByText("需求信息待澄清"));
    fireEvent.click(screen.getByText(/跳过/));
    await waitFor(() => expect(api.updateClarification).toHaveBeenCalledWith("requirements:r1", null, true));
  });

  it("answered / skipped / 无 clarification 时返回 null", () => {
    const answered = { ...pendingReq, clarification: { ...pendingReq.clarification!, status: "answered" as const } };
    const { rerender } = render(<ClarificationPanel requirement={answered} onSaved={() => {}} />);
    expect(screen.queryByText("需求信息待澄清")).toBeNull();

    const skipped = { ...pendingReq, clarification: { ...pendingReq.clarification!, status: "skipped" as const } };
    rerender(<ClarificationPanel requirement={skipped} onSaved={() => {}} />);
    expect(screen.queryByText("需求信息待澄清")).toBeNull();

    const none = { ...pendingReq, clarification: undefined };
    rerender(<ClarificationPanel requirement={none} onSaved={() => {}} />);
    expect(screen.queryByText("需求信息待澄清")).toBeNull();
  });
});
