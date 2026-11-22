// 确认阶段被 409 拦下时的「错误提示分流」回归测试。
//
// 历史缺陷（2026-11-15）：后端把「本阶段门禁」和「上游阶段待确认」一起塞进
// detail.upstream_pending，前端不看 blocked_by 就把整个字典当上游阶段弹引导：
//   - 台账条目被改脏 / 删掉后确认 plan → 弹「上游 跨系统交互契约（interaction_ledger）
//     尚有 1 项待确认」，点进去没有任何阶段卡片，用户不知道要去台账面板；
//   - 产出被人工编辑后确认（reflection_stale）→ 同样被当成上游，永远弹不出
//     「重新反思 / 带责豁免」对话框。
//
// 本组用例锁定：伪阶段 key（台账 / 反思 / 章节 / 交互格式）不得进入「上游待确认」引导，
// 而必须按 blocked_by 分流到台账提示 / 豁免对话框。
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../lib/api", () => {
  const fns: Record<string, unknown> = {};
  return {
    api: new Proxy({}, {
      get: (_t, k: string) => (fns[k] ??= vi.fn()),
    }),
  };
});

import { api } from "../lib/api";
import { useStageActions } from "./useStageActions";
import type { StageInfo } from "../lib/api";

type Deps = Parameters<typeof useStageActions>[0];

/** 构造一个带 status/detail 的 409（api.ts 把响应体挂在 error.detail 上） */
function gateError(detail: any) {
  const err = new Error(detail?.message || "409") as Error & { status: number; detail: any };
  err.status = 409;
  err.detail = detail;
  return err;
}

function makePlanStage(): StageInfo {
  return {
    id: "plan", order: 2, name: "规划", kind: "doc",
    roles: [], acceptance: [], input_doc_types: ["research"], status: "draft",
    has_draft: true, runnable: true, gate_missing: [],
    pending_items: [], confirmed_items: [],
  } as unknown as StageInfo;
}

function harness(stage: StageInfo = makePlanStage()) {
  const deps: Deps = {
    selectedId: "r1",
    currentCodebaseId: "cb1",
    stages: [stage],
    setStages: vi.fn() as any,
    setCodebaseStatuses: vi.fn() as any,
    content: {},
    setContent: vi.fn() as any,
    editingStateRef: { current: { stage: false, dirty: false } },
    setEditingStage: vi.fn(),
    setEditingDirty: vi.fn(),
    setViewingStage: vi.fn(),
    setSectionFill: vi.fn(),
    exemption: null,
    setExemption: vi.fn(),
    push: vi.fn(),
    refreshStages: vi.fn().mockResolvedValue([]),
    refreshMeta: vi.fn().mockResolvedValue({}),
    refreshLedger: vi.fn().mockResolvedValue(undefined),
    gateGuide: vi.fn(),
  };
  return deps;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("useStageActions · 确认 409 的分流", () => {
  it("台账条目未闭环 → 提示去台账面板，不当作上游阶段引导", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "本阶段规划（plan）门禁未通过：跨系统交互契约（interaction_ledger）尚有 1 项待确认",
      blocked_by: "interaction_ledger",
      upstream_pending: {
        interaction_ledger: { name: "跨系统交互契约", items: [{ text: "C-4 契约修订待确认" }] },
      },
      entries: [{ id: "C-4", iface: "Kafka topic: tpay_payment_syn_oms", status: "draft" }],
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    expect(deps.gateGuide).not.toHaveBeenCalled();
    expect(deps.refreshLedger).toHaveBeenCalledWith("r1", "cb1");
    expect(deps.push).toHaveBeenCalledWith(
      expect.stringContaining("跨系统交互契约台账尚有 1 条未闭环"), "err"
    );
    // 条目 ID 要带上，用户才能直接定位是哪条契约
    expect(vi.mocked(deps.push).mock.calls[0][0]).toContain("C-4");
  });

  it("反思已过期（reflection_stale）→ 自动重新反思并续做确认，不弹带责豁免框", async () => {
    const deps = harness();
    // 第一次确认被 stale 拦下；重判完的那次确认放行
    vi.mocked(api.confirm)
      .mockRejectedValueOnce(gateError({
        message: "本阶段规划（plan）门禁未通过：验收反思（reflection_gate）尚有 1 项待确认",
        blocked_by: "reflection_stale",
        stale: true,
        items: [{ text: "产出或验收标准已变更，反思结果过期" }],
        upstream_pending: {
          reflection_gate: { name: "验收反思", items: [{ text: "产出或验收标准已变更，反思结果过期" }] },
        },
      }))
      .mockResolvedValueOnce({ success: true, stage: "plan", status: "confirmed" } as any);
    vi.mocked(api.reReflect).mockResolvedValue({ reflection: {} } as any);
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    // 过期 ≠ 不达标：动作是重判，不是让用户为「跳过质量门禁」写理由
    expect(api.reReflect).toHaveBeenCalledWith("r1", "plan", "cb1");
    expect(deps.setExemption).not.toHaveBeenCalled();
    // 重判后必须真跑一遍确认，让后端按新结论裁决（不替用户放行）
    expect(api.confirm).toHaveBeenCalledTimes(2);
    expect(deps.push).toHaveBeenCalledWith(
      expect.stringContaining("正在按当前产出与验收标准重新反思"), "info"
    );
    expect(deps.gateGuide).not.toHaveBeenCalled();
  });

  it("重新反思失败 → 说明失败原因并给出重试 / 豁免两条退路", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      blocked_by: "reflection_stale", stale: true, items: [],
    }));
    vi.mocked(api.reReflect).mockRejectedValue(new Error("反思超时"));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    // 不能装作已判过，也不能把用户关死：提示里要给「重试」与「带责放行」两条路
    expect(vi.mocked(deps.push).mock.calls.at(-1)?.[0]).toContain("重新反思失败");
    expect(vi.mocked(deps.push).mock.calls.at(-1)?.[0]).toContain("带责放行");
  });

  it("反思未达标（reflection_unmet）→ 弹带责豁免对话框", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "本阶段规划（plan）门禁未通过：验收反思（reflection_gate）尚有 1 项待确认",
      blocked_by: "reflection_unmet",
      items: [{ text: "接口清单未覆盖退款回调" }],
      upstream_pending: {
        reflection_gate: { name: "验收反思", items: [{ text: "接口清单未覆盖退款回调" }] },
      },
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    // 真判过且确有未达标项才需要人决策，这时才弹
    expect(deps.setExemption).toHaveBeenCalledWith(
      expect.objectContaining({ stageId: "plan", blockedBy: "reflection_unmet" })
    );
    expect(api.reReflect).not.toHaveBeenCalled();
    expect(deps.gateGuide).not.toHaveBeenCalled();
  });

  it("上游阶段与反思门禁同时存在 → 优先引导上游，豁免对话框不弹", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "阶段确认被拦截",
      blocked_by: "reflection_unmet",
      upstream_pending: {
        research: { name: "需求调研", items: [{ text: "a" }] },
        reflection_gate: { name: "验收反思", items: [{ text: "x" }] },
      },
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    expect(deps.setExemption).not.toHaveBeenCalled();
    expect(deps.gateGuide).toHaveBeenCalledWith([
      { id: "research", name: "需求调研", count: 1 },
    ]);
  });
});
