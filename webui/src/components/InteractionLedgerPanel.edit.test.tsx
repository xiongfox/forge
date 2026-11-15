import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { InteractionLedgerPanel } from "./InteractionLedgerPanel";
import type { InteractionLedger, LedgerEntry } from "../lib/api";

/**
 * 台账行内「编辑」入口：用户要求「对跨系统契约进行编辑修改后（内容修改、删除不正确的
 * 契约）需要动态更新，以免影响阶段确认环节」。
 *
 * 这里锁的是编辑入口本身：已确认条目此前没有任何编辑入口（只有删除 / 合并），
 * 现在必须能改内容，且提交走的是「纯编辑」通道（onEditEntry），不是「改 + 确认」通道。
 */

function entry(over: Partial<LedgerEntry> = {}): LedgerEntry {
  return {
    id: "C-1",
    iface: "POST /api/pay/deduct",
    detail: "字段：orderNo/amount；方向：订单系统 → 支付系统；证据：pay-api/src/main/java/PayDeductReq.java",
    source: "订单系统",
    source_id: "cb-order",
    peer: "支付系统",
    peer_id: "cb-pay",
    systems: ["cb-order", "cb-pay"],
    status: "confirmed",
    version: 1,
    caller: "订单系统",
    caller_id: "cb-order",
    callee: "支付系统",
    callee_id: "cb-pay",
    evidence: ["pay-api/src/main/java/PayDeductReq.java"],
    ...over,
  };
}

function ledger(entries: LedgerEntry[]): InteractionLedger {
  return {
    enabled: true,
    stage: "interaction_ledger",
    virtual: true,
    status: "draft",
    revision: 1,
    content: "",
    entries,
    systems: [
      { id: "cb-order", name: "订单系统" },
      { id: "cb-pay", name: "支付系统" },
    ],
    total: entries.length,
    unclosed: 0,
    pending_items: [],
    confirmed_items: [],
    gate: true,
    consumers: ["plan"],
  };
}

function mount(entries: LedgerEntry[], onEditEntry = vi.fn(async () => true)) {
  const handlers = {
    onConfirm: vi.fn(),
    onReingest: vi.fn(),
    onRebuild: vi.fn(),
    onClear: vi.fn(),
    onDeleteEntry: vi.fn(),
    onConfirmEntry: vi.fn(),
    onResolveEntry: vi.fn(async () => true),
    onMergeEntry: vi.fn(async () => true),
    onEditEntry,
  };
  render(<InteractionLedgerPanel data={ledger(entries)} {...handlers} />);
  return { ...handlers, onEditEntry };
}

describe("InteractionLedgerPanel 条目编辑", () => {
  it("已确认条目也有编辑入口，且打开的是纯编辑器而非补正/裁决", () => {
    mount([entry()]);
    const btn = screen.getByTitle(/编辑契约内容/);
    expect(btn).toBeTruthy();
    fireEvent.click(btn);

    expect(screen.getByText(/编辑契约条目（接口\/事件名称/)).toBeTruthy();
    expect(screen.getByText(/保存修改（版本 \+1）/)).toBeTruthy();
    // 纯编辑不应出现「补正并确认」这类一步到位的按钮
    expect(screen.queryByText("补正并确认")).toBeNull();
  });

  it("保存时走 onEditEntry，并把方向单独回传（后端据此重算对端）", async () => {
    const { onEditEntry, onResolveEntry } = mount([entry()]);
    fireEvent.click(screen.getByTitle(/编辑契约内容/));
    fireEvent.click(screen.getByText(/保存修改（版本 \+1）/));

    expect(onResolveEntry).not.toHaveBeenCalled();
    expect(onEditEntry).toHaveBeenCalledTimes(1);
    const [id, patch] = onEditEntry.mock.calls[0] as unknown as [
      string,
      { iface?: string | null; detail?: string | null; direction?: string | null },
    ];
    expect(id).toBe("C-1");
    expect(patch.direction).toBe("订单系统 → 支付系统");
    // 方向在正文里只出现一次（前缀那一句），不重复塞（后端会用 direction 统一重写）
    expect((patch.detail || "").match(/方向：/g) || []).toHaveLength(1);
    expect(patch.detail).not.toContain("；；");
    expect(patch.detail).toContain("字段：orderNo/amount");
  });

  it("未确认条目同时保留「补正」与「编辑」两条路径", () => {
    // 缺证据的待确认条目 → 行内出现「补正」主按钮；「编辑」是另一条独立路径
    mount([entry({ status: "draft", evidence: [], detail: "字段：orderNo/amount" })]);
    expect(screen.getByText("补正")).toBeTruthy();
    expect(screen.getByTitle(/编辑契约内容/)).toBeTruthy();
  });
});
