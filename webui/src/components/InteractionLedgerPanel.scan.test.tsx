import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { InteractionLedgerPanel } from "./InteractionLedgerPanel";
import type { InteractionLedger, LedgerUnregistered } from "../lib/api";

/**
 * 代码反查漏写交互（诊断区）。
 *
 * 现有核验是单向的（写了 → 核真不真），漏写的没人发现。这里断言两件事：
 *   1. 它是一次**显式动作**：诊断收起时不出现，点「开始反查」才调用后端；
 *   2. 结果里「方向记反」与「台账未记」是两种处置，文案不能混。
 */

function ledger(over: Partial<InteractionLedger> = {}): InteractionLedger {
  return {
    enabled: true,
    stage: "interaction_ledger",
    virtual: true,
    status: "draft",
    revision: 1,
    content: "",
    entries: [],
    candidates: [],
    systems: [],
    total: 0,
    unclosed: 0,
    pending_items: [],
    confirmed_items: [],
    gate: true,
    consumers: ["plan"],
    ...over,
  };
}

const SCAN: LedgerUnregistered = {
  items: [
    {
      kind: "rest",
      iface: "POST /pay/deduct",
      file: "src/main/java/com/x/order/PayClient.java:4",
      caller: "订单系统", caller_id: "cb:a",
      callee: "支付系统", callee_id: "cb:b",
      evidence: "`src/main/java/com/x/order/PayClient.java:4` 的 @FeignClient(name=\"t-payment\") 声明了 POST /pay/deduct",
      status: "missing",
    },
    {
      kind: "mq",
      iface: "topic: order.created",
      caller: "订单系统", caller_id: "cb:a",
      callee: "支付系统", callee_id: "cb:b",
      evidence: "生产 order.created，消费同一 topic",
      status: "reversed",
      reverse_entry: "C-7",
    },
  ],
  total: 2,
  truncated: 0,
  scanned: ["订单系统", "支付系统"],
  skipped: ["库存系统"],
  unresolved_peer: 3,
  generated_at: "2026-11-30T11:00:00",
};

function mount(onScanUnregistered = vi.fn(async () => SCAN)) {
  render(
    <InteractionLedgerPanel
      data={ledger()}
      onConfirm={vi.fn()}
      onReingest={vi.fn()}
      onRebuild={vi.fn()}
      onClear={vi.fn()}
      onDeleteEntry={vi.fn()}
      onConfirmEntry={vi.fn()}
      onResolveEntry={vi.fn(async () => true)}
      onMergeEntry={vi.fn(async () => true)}
      onEditEntry={vi.fn(async () => true)}
      onScanUnregistered={onScanUnregistered}
    />,
  );
  return onScanUnregistered;
}

describe("InteractionLedgerPanel 代码反查漏写", () => {
  it("诊断收起时不渲染反查入口（它是显式动作，不是打开就扫）", () => {
    mount();
    expect(screen.queryByText("开始反查")).toBeNull();
    expect(screen.queryByText(/代码反查/)).toBeNull();
  });

  it("展开诊断 → 点开始反查 → 调用后端并渲染统计与两类问题", async () => {
    const scan = mount();
    fireEvent.click(screen.getByRole("button", { name: /诊断/ }));
    fireEvent.click(screen.getByRole("button", { name: /开始反查/ }));

    await waitFor(() => expect(scan).toHaveBeenCalledWith(true));
    await waitFor(() => expect(screen.getByText(/发现 2 条/)).toBeTruthy());

    // 扫描范围必须可见：0 条不等于「代码里也没有交互」，可能只是库没 clone
    expect(screen.getByText(/已扫 2 个库/)).toBeTruthy();
    expect(screen.getByText(/库存系统/)).toBeTruthy();
    expect(screen.getByText(/3 条调用的服务名落不到绑定系统/)).toBeTruthy();

    // 两种处置分开：未记要补写 research，记反要在原条目上改方向
    expect(screen.getByText("台账未记")).toBeTruthy();
    expect(screen.getByText("方向记反")).toBeTruthy();
    expect(screen.getByText("C-7")).toBeTruthy();
    expect(screen.getByText(/补写这条交互后点「重新归并」/)).toBeTruthy();
  });

  it("没有提供反查能力（控制面 / 无执行权限）时不渲染该区块", () => {
    render(
      <InteractionLedgerPanel
        data={ledger()}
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
    fireEvent.click(screen.getByRole("button", { name: /诊断/ }));
    expect(screen.queryByText(/代码反查/)).toBeNull();
  });
});
