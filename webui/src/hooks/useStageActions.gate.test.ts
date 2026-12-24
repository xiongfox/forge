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
    setGateFix: vi.fn(),
    exemption: null,
    setExemption: vi.fn(),
    push: vi.fn(),
    refreshStages: vi.fn().mockResolvedValue([]),
    refreshMeta: vi.fn().mockResolvedValue({}),
    refreshLedger: vi.fn().mockResolvedValue(undefined),
    gateGuide: vi.fn(),
    openLedger: vi.fn(),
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
    // 拦截提示与处理现场在一起：toast 之外必须直接打开台账面板（不只给一句报错）
    expect(deps.openLedger).toHaveBeenCalled();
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

  it("交互格式门禁拦下 → 弹确认门驳回反馈闭环（带反馈重跑入口），不只给一句报错", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "研究产出未达验收标准",
      blocked_by: "research_interaction_format",
      issues: ["缺少「跨代码库数据交互」专章", "交互表里 2 条接口引用核不到（疑似杜撰）"],
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    expect(deps.setGateFix).toHaveBeenCalledWith({
      stageId: "plan",
      blockedBy: "research_interaction_format",
      issues: ["缺少「跨代码库数据交互」专章", "交互表里 2 条接口引用核不到（疑似杜撰）"],
    });
  });

  it("章节形态不符（malformed，不可自动补章）→ 同样进入驳回反馈闭环", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "产出缺必备章节",
      blocked_by: "research_sections",
      entries: [{ section_id: "capability_gap", guidance: "有标题但缺对照表", kind: "malformed" }],
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    expect(deps.setSectionFill).not.toHaveBeenCalled();
    expect(deps.setGateFix).toHaveBeenCalledWith({
      stageId: "plan",
      blockedBy: "research_sections",
      issues: ["有标题但缺对照表"],
    });
  });

  // 代码引用完整性门禁（{code_facts} 判假）：blocked_by 与 pending 伪阶段 key 同名，
  // 既是「本阶段门禁」又要能带责放行（accept_refs → code_facts_ack）。
  it("代码引用核不到（code_fact_alignment）→ 弹带责放行框并逐条列出引用原文", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "阶段确认被拦截：代码引用完整性",
      blocked_by: "code_fact_alignment",
      refs: [
        { token: "RiskGateService.java:88", path: "RiskGateService.java", line: 88,
          reason: "仓库中找不到文件 RiskGateService.java" },
        { token: "OrderService.freezeStock():88", path: "svc/OrderService.java", line: 88,
          reason: "行 88 附近无引用符号（文件共 499 行）" },
      ],
      counts: { listed: 6, fresh_true: 2, fabricated: 2, suspect: 1 },
      coverage: 0.6,
      truncated: 0,
      items: [{ text: "RiskGateService.java:88：仓库中找不到文件" }],
      upstream_pending: {
        code_fact_alignment: { name: "代码引用完整性", items: [{ text: "x" }] },
      },
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("plan"); });

    // 伪阶段 key 不能进「上游待确认」引导：不存在叫 code_fact_alignment 的阶段卡片
    expect(deps.gateGuide).not.toHaveBeenCalled();
    const arg = vi.mocked(deps.setExemption).mock.calls[0]?.[0];
    expect(arg).toEqual(expect.objectContaining({
      stageId: "plan", blockedBy: "code_fact_alignment", kind: "refs",
    }));
    // 逐条给「引用原文 + 判假理由」，而不是只报一句「有 N 条」——否则用户不知道改哪一行
    expect(arg.items.map((i: any) => i.text)).toEqual([
      "RiskGateService.java:88", "OrderService.freezeStock():88",
    ]);
    expect(arg.items[1].comment).toContain("行 88 附近无引用符号");
    expect(arg.suggestions.join("\n")).toContain("真实行号定位表");
    expect(arg.suggestions.join("\n")).toContain("60%");
  });

  it("有外部依赖引用（各语言 stdlib / 第三方包）时提示条数，且不计入杜撰", async () => {
    const deps = harness();
    vi.mocked(api.confirm).mockRejectedValue(gateError({
      message: "阶段确认被拦截：代码引用完整性",
      blocked_by: "code_fact_alignment",
      refs: [
        { token: "GhostService.java:1", path: "GhostService.java", line: 1,
          reason: "路径在绑定的代码库中不存在" },
      ],
      counts: { listed: 4, fresh_true: 12, fabricated: 1, suspect: 0, external: 5 },
      coverage: 0.2353,
      truncated: 0,
      items: [{ text: "GhostService.java:1：路径在绑定的代码库中不存在" }],
    }));
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.handleConfirm("review"); });

    const arg = vi.mocked(deps.setExemption).mock.calls[0]?.[0];
    const text = arg.suggestions.join("\n");
    expect(text).toContain("杜撰 1 条");
    expect(text).toContain("外部依赖引用 5 条");
    expect(text).not.toContain("杜撰 5 条");
  });

  it("refs 放行走 accept_refs：不发 exempt_reason / accept_verdict", async () => {
    // 直接以「弹窗已打开」的形态挂载：exemption 是 App 持有的受控状态，
    // 渲染后再改 deps 不会进闭包（handleConfirm 那步上一个用例已单独验过）。
    const deps = harness();
    deps.exemption = {
      stageId: "plan", blockedBy: "code_fact_alignment", kind: "refs",
      items: [{ text: "Ghost.java:1", comment: "仓库中找不到文件" }],
      suggestions: [], reason: "该文件本次需求新建，绑定仓库还没同步",
    };
    vi.mocked(api.confirm).mockResolvedValue({ success: true } as any);
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.confirmWithExemption(); });

    // 参数位置即语义：第 4=exempt_reason、第 5=accept_verdict、第 6=accept_refs
    expect(api.confirm).toHaveBeenLastCalledWith(
      "r1", "plan", "cb1", null, null, "该文件本次需求新建，绑定仓库还没同步");
    expect(vi.mocked(deps.push).mock.calls.at(-1)?.[0]).toContain("已带责放行（代码引用未核到）");
  });

  it("refs 理由为空一律拒绝放行（留痕必须可追责）", async () => {
    const deps = harness();
    deps.exemption = {
      stageId: "plan", blockedBy: "code_fact_alignment", kind: "refs",
      items: [], suggestions: [], reason: "   ",
    };
    const { result } = renderHook(() => useStageActions(deps));

    await act(async () => { await result.current.confirmWithExemption(); });

    expect(api.confirm).not.toHaveBeenCalled();
    expect(vi.mocked(deps.push).mock.calls.at(-1)?.[0]).toContain("请填写放行理由");
    // 理由空 → 弹窗留着，不让用户白填一遍
    expect(deps.setExemption).not.toHaveBeenCalled();
  });
});
