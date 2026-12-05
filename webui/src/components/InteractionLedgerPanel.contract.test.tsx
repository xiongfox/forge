import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { InteractionLedgerPanel } from "./InteractionLedgerPanel";
import type { InteractionLedger, LedgerEntry } from "../lib/api";

/**
 * 契约维度展示：后端把「字段 / 时机 / 幂等 / 补偿」从自由文本拆出来后，
 * 面板要让人一眼看到每维说了什么，并把**两侧说法不一致**的维度单独告警。
 * 不按维度写的老条目（structured=false）不展示维度、也不告警（不能凭空说它缺维度）。
 */

function entry(over: Partial<LedgerEntry> = {}): LedgerEntry {
  return {
    id: "C-1",
    iface: "POST /pay/deduct",
    detail: "字段：orderNo；时机：异步回调；幂等：orderNo 唯一键",
    source: "订单系统", source_id: "cb-order",
    peer: "支付系统", peer_id: "cb-pay",
    systems: ["cb-order", "cb-pay"],
    status: "draft", version: 1,
    caller: "订单系统", caller_id: "cb-order",
    callee: "支付系统", callee_id: "cb-pay",
    ...over,
  };
}

function ledger(entries: LedgerEntry[]): InteractionLedger {
  return {
    enabled: true, stage: "interaction_ledger", virtual: true, status: "draft",
    revision: 1, content: "", entries, candidates: [], systems: [],
    total: entries.length, unclosed: entries.length, pending_items: [], confirmed_items: [],
    gate: true, consumers: ["plan"],
  };
}

function mount(entries: LedgerEntry[]) {
  render(
    <InteractionLedgerPanel
      data={ledger(entries)}
      onConfirm={vi.fn()}
      onReingest={vi.fn()}
      onRebuild={vi.fn()}
      onClear={vi.fn()}
      onDeleteEntry={vi.fn()}
      onConfirmEntry={vi.fn()}
      onResolveEntry={vi.fn(async () => true)}
      onMergeEntry={vi.fn(async () => true)}
      onEditEntry={vi.fn(async () => true)}
    />,
  );
}

describe("InteractionLedgerPanel 契约维度", () => {
  it("结构化正文按维度展示，并单独告警两侧说法不一致的维度", () => {
    mount([entry({
      contract: {
        dims: { 字段: ["orderNo"], 时机: ["异步回调"], 幂等: ["orderNo 唯一键"] },
        divergent: [{ dim: "时机", values: ["订单系统：异步回调", "支付系统：同步返回"] }],
        missing: ["补偿"],
        structured: true,
      },
    })]);
    // 维度块与正文可能同时命中，只要维度块存在即可
    expect(screen.getAllByText(/字段：orderNo/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText(/幂等：orderNo 唯一键/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/两侧说法不一致/)).toBeTruthy();
    expect(screen.getByText(/时机（订单系统：异步回调 \/ 支付系统：同步返回）/)).toBeTruthy();
  });

  it("没按维度写的老条目不展示维度块，也不误报「不一致」", () => {
    mount([entry({
      detail: "订单系统调用支付系统完成扣款",
      contract: { dims: {}, divergent: [], missing: [], structured: false },
    })]);
    expect(screen.queryByText(/两侧说法不一致/)).toBeNull();
    expect(screen.queryByText(/^字段：/)).toBeNull();
  });
});
