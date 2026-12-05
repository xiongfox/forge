// 验收方案（谁判产出是否达标）需求级覆盖的交互契约回归。
//
// 历史缺陷（本组用例锁定修复）：验收此前只能整体跟随执行方案 —— 执行器的 provider/model
// 与验收的 provider/model 是同一份配置，没法「小模型写、大模型判」，也没法「产出走执行器、
// 验收走自研省开销」。
//
// 拆开后的关键契约：
// 1. 只写传入的维度（reviewer_*），不得顺手动到执行方案的 provider / model；
// 2. 切回自研时顺手清掉执行器 CLI 残留，避免 UI 上留一个不生效的 shell_cli；
// 3. 「跟随执行」发四个空串清除覆盖（后端约定：空串 = 清除该字段）。
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../lib/api", () => {
  const fns: Record<string, unknown> = {};
  return {
    api: new Proxy({}, { get: (_t, k: string) => (fns[k] ??= vi.fn()) }),
  };
});

import { api } from "../lib/api";
import { useStageActions } from "./useStageActions";
import type { StageInfo } from "../lib/api";

type Deps = Parameters<typeof useStageActions>[0];

function harness() {
  const stage = {
    id: "research", order: 1, name: "需求调研", kind: "doc",
    roles: [], acceptance: [], input_doc_types: [], status: "draft",
    has_draft: true, runnable: true, gate_missing: [],
  } as unknown as StageInfo;
  const push = vi.fn();
  const refreshStages = vi.fn().mockResolvedValue([]);
  const deps: Deps = {
    selectedId: "r1",
    currentCodebaseId: null,
    stages: [stage],
    setStages: vi.fn() as any,
    setCodebaseStatuses: vi.fn() as any,
    content: {} as Record<string, string | null>,
    setContent: vi.fn() as any,
    editingStateRef: { current: { stage: false, dirty: false } },
    setEditingStage: vi.fn(),
    setEditingDirty: vi.fn(),
    setViewingStage: vi.fn(),
    setSectionFill: vi.fn(),
    setGateFix: vi.fn(),
    exemption: null,
    setExemption: vi.fn(),
    push,
    refreshStages,
    refreshMeta: vi.fn().mockResolvedValue({}),
    refreshLedger: vi.fn().mockResolvedValue(undefined),
    gateGuide: vi.fn(),
  };
  return { deps, push, refreshStages };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("useStageActions · 验收方案覆盖", () => {
  it("只改验收模型：patch 里不得出现执行方案的 provider / model", async () => {
    vi.mocked(api.saveStageOverride).mockResolvedValue({ success: true } as any);
    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    await act(async () => {
      await result.current.handleReviewerChange("research", { model: "judge-32b" });
    });

    const patch = vi.mocked(api.saveStageOverride).mock.calls[0][2];
    expect(patch).toEqual({ reviewer_model: "judge-32b" });
    expect(patch).not.toHaveProperty("model");         // 执行方案不被误伤
    expect(patch).not.toHaveProperty("provider");
    expect(h.refreshStages).toHaveBeenCalledWith("r1");
  });

  it("切回自研：同时清掉执行器 CLI 残留", async () => {
    vi.mocked(api.saveStageOverride).mockResolvedValue({ success: true } as any);
    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    await act(async () => {
      await result.current.handleReviewerChange("research", { execution_mode: "self" });
    });

    expect(vi.mocked(api.saveStageOverride).mock.calls[0][2]).toEqual({
      reviewer_execution_mode: "self",
      reviewer_shell_cli: "",
    });
  });

  it("切换到执行器：写入 shell 与 CLI，不动供应商 / 模型", async () => {
    vi.mocked(api.saveStageOverride).mockResolvedValue({ success: true } as any);
    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    await act(async () => {
      await result.current.handleReviewerChange("research", {
        execution_mode: "shell", shell_cli: "claude",
      });
    });

    expect(vi.mocked(api.saveStageOverride).mock.calls[0][2]).toEqual({
      reviewer_execution_mode: "shell",
      reviewer_shell_cli: "claude",
    });
  });

  it("恢复跟随执行：全部 reviewer_* 字段发空串（后端按清除处理）", async () => {
    vi.mocked(api.saveStageOverride).mockResolvedValue({ success: true } as any);
    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    await act(async () => {
      await result.current.handleReviewerReset("research");
    });

    // reviewer_shell_model 也要清：它存的是「CLI 内建模型」，与 reviewer_model
    // （LiteLLM 别名）是两套命名空间，只清一边会留下一个静默生效的旧模型。
    expect(vi.mocked(api.saveStageOverride).mock.calls[0][2]).toEqual({
      reviewer_execution_mode: "",
      reviewer_shell_cli: "",
      reviewer_provider: "",
      reviewer_model: "",
      reviewer_shell_model: "",
    });
  });

  it("空 patch 不发请求（避免后端 400 无可保存字段）", async () => {
    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    await act(async () => {
      await result.current.handleReviewerChange("research", {});
    });

    expect(api.saveStageOverride).not.toHaveBeenCalled();
  });

  it("保存失败：提示错误且不刷新阶段（不制造成功的假象）", async () => {
    vi.mocked(api.saveStageOverride).mockRejectedValue(new Error("网络中断"));
    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    await act(async () => {
      await result.current.handleReviewerChange("research", { provider: "vllm" });
    });

    expect(h.push).toHaveBeenCalledWith(expect.stringContaining("保存验收方案失败"), "err");
    expect(h.refreshStages).not.toHaveBeenCalled();
  });
});
