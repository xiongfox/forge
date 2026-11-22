import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { InteractionLedgerPanel } from "./InteractionLedgerPanel";
import type { InteractionLedger, LedgerEntry, StageInfo } from "../lib/api";

/**
 * 台账「合并接口」入口：把同一条交互的两条记录并成一条。
 *
 * 用户反馈「合并功能不可用」——入口是一个只带图标的幽灵按钮，提示文案又说「请用行内
 * 『合并接口』」，界面上根本没有这几个字；即使点开，面板渲染在表格之后的深处且不自动
 * 滚动，用户看不到，观感就是「点了没反应」。这里锁住：入口可被文本定位、面板可见、
 * 提交的参数顺序是 (保留的主条目, 被并的条目)。
 */

function entry(over: Partial<LedgerEntry> = {}): LedgerEntry {
  return {
    id: "C-1",
    iface: "POST /pay/pos",
    detail: "字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/PayClient.java",
    source: "订单系统",
    source_id: "cb-order",
    peer: "支付系统",
    peer_id: "cb-pay",
    systems: ["cb-order", "cb-pay"],
    status: "draft",
    version: 1,
    caller: "订单系统",
    caller_id: "cb-order",
    callee: "支付系统",
    callee_id: "cb-pay",
    evidence: ["order-core/PayClient.java"],
    ...over,
  };
}

function ledger(entries: LedgerEntry[], over: Partial<InteractionLedger> = {}): InteractionLedger {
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
    ...over,
  };
}

function mount(entries: LedgerEntry[], dataOver: Partial<InteractionLedger> = {}) {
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
  };
  render(
    <InteractionLedgerPanel
      data={ledger(entries, dataOver)}
      stages={[] as StageInfo[]}
      {...handlers}
    />,
  );
  return handlers;
}

const pair = [
  entry({ id: "C-1", iface: "POST /pay/pos", evidence: ["order-core/PayClient.java"] }),
  entry({
    id: "C-2", iface: "PosPayController.posPay",
    evidence: ["pay-core/PayController.java"], source: "支付系统", source_id: "cb-pay",
  }),
];

describe("InteractionLedgerPanel 合并接口", () => {
  it("行内合并入口可按「合并」文本定位（不再只有图标 + 提示）", () => {
    mount(pair);
    // 两条都应有可见文本「合并」（同一行一个），保证用户能照着提示找到入口
    expect(screen.getAllByRole("button", { name: /合并/ }).length).toBeGreaterThanOrEqual(2);
  });

  it("点开后出现合并面板，选定主条目后提交 (主条目, 被并条目)", async () => {
    const h = mount(pair);
    fireEvent.click(screen.getByRole("button", { name: "合并 C-1" }));

    const select = screen.getByRole("combobox") as HTMLSelectElement;
    expect(select).toBeTruthy();
    // 主条目候选里不含自己
    const values = Array.from(select.options).map((o) => o.value).filter(Boolean);
    expect(values).toEqual(["C-2"]);

    const confirm = screen.getByRole("button", { name: "确认合并" }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);           // 未选主条目时不可提交

    fireEvent.change(select, { target: { value: "C-2" } });
    fireEvent.click(screen.getByRole("button", { name: "确认合并" }));

    await waitFor(() => expect(h.onMergeEntry).toHaveBeenCalledWith("C-2", "C-1"));
  });

  it("疑似重复提示里可直接发起合并（预置保留方，再确认）", async () => {
    const h = mount(pair, {
      suspects: [{
        a: "C-1", b: "C-2",
        a_iface: "POST /pay/pos", b_iface: "PosPayController.posPay",
        shared: ["pos"], reason: "同一系统对、同一调用方向",
      }],
    });
    // 疑似重复属于「诊断」（默认收起）：先展开，再点合并
    fireEvent.click(screen.getByRole("button", { name: /诊断/ }));
    fireEvent.click(screen.getByRole("button", { name: "合并这两条·保留 C-1" }));

    // 预置：保留 C-1、把 C-2 并入（面板直接给出结果预览）
    expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("C-1");
    expect(screen.getByText(/结果：保留/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "确认合并" }));
    await waitFor(() => expect(h.onMergeEntry).toHaveBeenCalledWith("C-1", "C-2"));
  });
});
