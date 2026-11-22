import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { InteractionLedgerPanel } from "./InteractionLedgerPanel";
import type { InteractionLedger, LedgerCandidate, LedgerEntry } from "../lib/api";

/**
 * 候选池：解析出来了、但证据不足以称为「契约」的线索。
 *
 * 用户口径（2026-11-17）：「契约双方同时查到了，才能进入契约」。因此单侧命中 / 有库未 clone /
 * 双侧都查不到 的条目不能再混进契约表（它会以「待确认」身份卡住 plan/design 门禁，
 * 逼用户在不具备判断力的时点裁决）。候选池负责留痕 + 给人工「转正 / 忽略」两条出口。
 */

function entry(over: Partial<LedgerEntry> = {}): LedgerEntry {
  return {
    id: "C-1",
    iface: "POST /pos/pay",
    detail: "字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/PayClient.java",
    source: "订单系统", source_id: "cb-order",
    peer: "支付系统", peer_id: "cb-pay",
    systems: ["cb-order", "cb-pay"],
    status: "draft", version: 1,
    caller: "订单系统", caller_id: "cb-order",
    callee: "支付系统", callee_id: "cb-pay",
    evidence: ["order-core/PayClient.java"],
    ...over,
  };
}

function candidate(over: Partial<LedgerCandidate> = {}): LedgerCandidate {
  return {
    id: "K-1a2b3c4d",
    iface: "POST /pay/pos",
    detail: "字段：orderNo",
    admission: "single",
    admission_label: "单侧依据",
    admission_reason: "只有 支付系统 命中（或两侧同为一种角色），未形成「一侧调用、一侧提供」的双向佐证",
    source: "订单系统", source_id: "cb-order",
    peer: "支付系统", peer_id: "cb-pay",
    ...over,
  };
}

function ledger(over: Partial<InteractionLedger> = {}): InteractionLedger {
  return {
    enabled: true,
    stage: "interaction_ledger",
    virtual: true,
    status: "draft",
    revision: 1,
    content: "",
    entries: [entry()],
    candidates: [],
    systems: [
      { id: "cb-order", name: "订单系统" },
      { id: "cb-pay", name: "支付系统" },
    ],
    total: 1,
    unclosed: 1,
    pending_items: [],
    confirmed_items: [],
    gate: true,
    consumers: ["plan"],
    ...over,
  };
}

function mount(dataOver: Partial<InteractionLedger> = {}) {
  const handlers = {
    onConfirm: vi.fn(),
    onReingest: vi.fn(),
    onRebuild: vi.fn(),
    onClear: vi.fn(),
    onDeleteEntry: vi.fn(),
    onConfirmEntry: vi.fn(),
    onResolveEntry: vi.fn(async () => true),
    onMergeEntry: vi.fn(async () => true),
    onEditEntry: vi.fn(async () => true),
    onRejudge: vi.fn(),
    onPromoteCandidate: vi.fn(async () => true),
    onDismissCandidate: vi.fn(async () => true),
  };
  render(<InteractionLedgerPanel data={ledger(dataOver)} {...handlers} />);
  return handlers;
}

// 候选池默认收起（主表优先）：断言内容前先点开标题
function openCandidates() {
  fireEvent.click(screen.getByRole("button", { name: /候选池/ }));
}

describe("InteractionLedgerPanel 候选池", () => {
  it("候选不计入契约条数，单独一栏并写明为什么不算契约", () => {
    mount({ candidates: [candidate()] });
    expect(screen.getByText(/候选池 · 1 条/)).toBeTruthy();
    openCandidates();
    expect(screen.getByText("单侧依据")).toBeTruthy();
    expect(screen.getByText(/未形成「一侧调用、一侧提供」/)).toBeTruthy();
    // 契约总数仍是 1（候选项不进 total）
    expect(screen.getByText(/1 条跨系统契约/)).toBeTruthy();
  });

  it("三类候选各有标记：单侧 / 有库不可查 / 代码中查不到", () => {
    mount({
      candidates: [
        candidate({ id: "K-1", admission: "single", admission_label: "单侧依据" }),
        candidate({ id: "K-2", admission: "unreadable", admission_label: "有库不可查" }),
        candidate({ id: "K-3", admission: "absent", admission_label: "代码中查不到" }),
      ],
    });
    openCandidates();
    expect(screen.getByText("有库不可查")).toBeTruthy();
    expect(screen.getByText("代码中查不到")).toBeTruthy();
  });

  it("转正 / 忽略各自调用对应 handler，参数是候选 id", async () => {
    const h = mount({ candidates: [candidate()] });
    openCandidates();
    fireEvent.click(screen.getByRole("button", { name: "转正" }));
    await waitFor(() => expect(h.onPromoteCandidate).toHaveBeenCalledWith("K-1a2b3c4d"));

    fireEvent.click(screen.getByRole("button", { name: "忽略" }));
    await waitFor(() => expect(h.onDismissCandidate).toHaveBeenCalledWith("K-1a2b3c4d"));
  });

  it("没有候选时不渲染候选池（避免空栏目占位）", () => {
    mount({ candidates: [] });
    expect(screen.queryByText(/候选池/)).toBeNull();
  });


});
