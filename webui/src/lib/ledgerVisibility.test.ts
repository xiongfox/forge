import { describe, it, expect } from "vitest";
import { ledgerEntryVisible } from "./ledgerVisibility";
import type { InteractionLedger } from "./api";

function lg(patch: Partial<InteractionLedger> = {}): InteractionLedger {
  return {
    enabled: true,
    active_stages: 3,
    stage: "interaction_ledger",
    virtual: true,
    status: "pending",
    revision: 0,
    content: "",
    entries: [],
    systems: [],
    total: 0,
    unclosed: 0,
    pending_items: [],
    confirmed_items: [],
    gate: true,
    consumers: [],
    ...patch,
  } as InteractionLedger;
}

describe("ledgerEntryVisible", () => {
  it("有阶段消费台账时显示入口", () => {
    expect(ledgerEntryVisible(lg({ active_stages: 3 }))).toBe(true);
  });

  it("全部生效阶段都不涉及（active_stages=0）时隐藏入口", () => {
    expect(ledgerEntryVisible(lg({ active_stages: 0 }))).toBe(false);
  });

  it("全局关闭时隐藏，即使 active_stages 仍 >0", () => {
    expect(ledgerEntryVisible(lg({ enabled: false, active_stages: 2 }))).toBe(false);
  });

  it("台账数据未加载（null）时隐藏", () => {
    expect(ledgerEntryVisible(null)).toBe(false);
  });

  it("旧后端未下发 active_stages 时退回 enabled 判定（保持升级前行为）", () => {
    expect(ledgerEntryVisible(lg({ active_stages: undefined }))).toBe(true);
    expect(ledgerEntryVisible(lg({ enabled: false, active_stages: undefined }))).toBe(false);
  });
});
