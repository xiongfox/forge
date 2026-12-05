import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { PendingItemCard } from "./PendingItemCard";

const base = {
  text: "退款是走支付系统统一退款通道，还是订单系统单独对接治商退款API？",
  impact: "涉及支付系统退款接口契约对齐。",
};

describe("PendingItemCard 采纳建议", () => {
  it("非「需输入」事项：采纳直接按建议确认（onConfirm 收到 input=undefined）", () => {
    const onConfirm = vi.fn();
    render(<PendingItemCard item={{ ...base, suggestion: "优先复用支付系统统一退款能力" }} onConfirm={onConfirm} />);
    fireEvent.click(screen.getByRole("button", { name: /采纳/ }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onConfirm).toHaveBeenCalledWith(base.text, undefined);
  });

  it("「需输入」事项：采纳把建议填入输入框作草稿，确认按钮随之可用（可继续补充后提交）", () => {
    const onConfirm = vi.fn();
    const suggestion = "优先复用支付系统统一退款能力，订单系统仅负责退款单状态同步与回调接收";
    render(
      <PendingItemCard
        item={{ ...base, suggestion, needs_input: true, input_hint: "支付系统退款接口文档" }}
        onConfirm={onConfirm}
      />,
    );
    const textarea = screen.getByPlaceholderText(/请输入确认信息（必填）/) as HTMLTextAreaElement;
    expect(textarea.value).toBe("");
    // 必填未填：确认禁用
    expect(screen.getByRole("button", { name: /确认此项/ })).toBeDisabled();
    // 采纳 → 建议进草稿，按钮从禁用变可用
    fireEvent.click(screen.getByRole("button", { name: /采纳/ }));
    expect(textarea.value).toBe(suggestion);
    expect(screen.getByRole("button", { name: /确认并提交/ })).toBeEnabled();
  });
});

describe("PendingItemCard 需求级聚合来源徽章", () => {
  it("来自其它绑定的条目显示「来自绑定」徽章（换绑定绕不过门禁的可见性）", () => {
    render(
      <PendingItemCard
        item={{ ...base, codebase_id: "requirement_codebases:aa", codebase_name: "订单系统" }}
        onConfirm={vi.fn()}
      />,
    );
    expect(screen.getByText("来自绑定：订单系统")).toBeTruthy();
  });

  it("当前绑定 / 绑定级阶段的条目（无 codebase_id）不显示来源徽章", () => {
    render(<PendingItemCard item={{ ...base }} onConfirm={vi.fn()} />);
    expect(screen.queryByText(/来自绑定/)).toBeNull();
  });
});
