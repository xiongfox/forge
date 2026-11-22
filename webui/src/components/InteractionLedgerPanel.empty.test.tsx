import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { InteractionLedgerPanel } from "./InteractionLedgerPanel";
import type { InteractionLedger } from "../lib/api";

/**
 * 空台账 / 重置后的面板口径（用户 2026-11-17 截图回归）。
 *
 * 现象：重置需求后在面板上同时看到「0 条跨系统契约」「已清空 · 待重建」「旧文档已归档
 * （6678 字符）」「台账待定稿 … plan/design 会被拦」——一次推倒重来却停在「待重建」中间态。
 * 现在的口径：
 *   - 重置需求 = 记录整阶段删除 → 接口返回 cleared_at=null、revision=0 → 「暂无契约 / 尚未归并」；
 *   - 「已清空 · 待重建」只属于「清空台账」这条独立路径（保留归档、拦住到重建），仍然要有；
 *   - 一条可交付契约都没有时，未定稿横幅不出现（空台账不该宣称会拦 plan/design）。
 */

function ledger(over: Partial<InteractionLedger> = {}): InteractionLedger {
  return {
    enabled: true,
    stage: "interaction_ledger",
    virtual: true,
    status: "pending",
    revision: 0,
    content: "",
    entries: [],
    candidates: [],
    systems: [
      { id: "cb-order", name: "订单系统" },
      { id: "cb-pay", name: "支付系统" },
    ],
    total: 0,
    unclosed: 0,
    pending_items: [],
    confirmed_items: [],
    gate: true,
    consumers: ["plan", "design"],
    ...over,
  };
}

function mount(dataOver: Partial<InteractionLedger> = {}) {
  render(<InteractionLedgerPanel data={ledger(dataOver)} />);
}

describe("InteractionLedgerPanel 空台账", () => {
  it("重置后（从未生成）显示暂无契约 / 尚未归并，不出现已清空与归档提示", () => {
    mount({ phase: "provisional" });
    expect(screen.getByText("暂无契约")).toBeTruthy();
    expect(screen.getByText("尚未归并")).toBeTruthy();
    expect(screen.queryByText(/已清空/)).toBeNull();
    expect(screen.queryByText(/旧文档已归档/)).toBeNull();
  });

  it("provisional 且零条目时不展示「待定稿」拦截横幅", () => {
    mount({ phase: "provisional" });
    expect(screen.queryByText(/台账待定稿/)).toBeNull();
    expect(screen.queryByText(/待定稿 · 单侧依据/)).toBeNull();
  });

  it("「清空台账」路径（cleared_at 有值）仍要显示已清空 · 待重建与归档提示", () => {
    mount({
      cleared_at: "2026-11-17T09:43:00",
      cleared_by: "human",
      archived_len: 6678,
    });
    expect(screen.getByText("已清空 · 待重建")).toBeTruthy();
    expect(screen.getByText(/旧文档已归档（6678 字符/)).toBeTruthy();
  });
});
