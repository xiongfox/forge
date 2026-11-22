// 编辑态守卫集成测试：验证「脏数据切阶段拦截」契约。
// useStages 在模块加载期不触发任何网络请求（api 仅在其 loadRequirement / refreshStages
// 内被调用，本测试不触发），这里仍 mock api 以避开其模块级 side-effect（重写 window.fetch）。
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

const { apiMock } = vi.hoisted(() => ({
  apiMock: {
    listCodebases: vi.fn(),
    listStages: vi.fn(),
    getOutput: vi.fn(),
    getReviewScope: vi.fn(),
  },
}));

vi.mock("../lib/api", () => ({ api: apiMock }));

import { useStages } from "./useStages";

type StageViewDeps = Parameters<typeof useStages>[0];

function makeDeps(): StageViewDeps {
  return {
    setSelectedId: vi.fn(),
    currentCodebaseId: null,
    setCurrentCodebaseId: vi.fn(),
    setCodebases: vi.fn(),
    push: vi.fn(),
  };
}

describe("useStages · 编辑态守卫 handleSwitch", () => {
  beforeEach(() => {
    vi.stubGlobal("confirm", vi.fn(() => true));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("无未保存编辑时直接切换，不弹确认框、不清编辑态", () => {
    const { result } = renderHook(() => useStages(makeDeps()));
    act(() => result.current.handleSwitch("design"));
    expect(window.confirm).not.toHaveBeenCalled();
    expect(result.current.viewingStage).toBe("design");
    expect(result.current.editingStage).toBe(false);
    expect(result.current.editingDirty).toBe(false);
  });

  it("有未保存编辑且用户取消 → 不切换、保留编辑态、弹一次确认框", () => {
    vi.stubGlobal("confirm", vi.fn(() => false));
    const { result } = renderHook(() => useStages(makeDeps()));
    // 进入编辑态并产生未保存改动（editingStateRef 在 re-render 时同步最新值）
    act(() => {
      result.current.setEditingStage(true);
      result.current.setEditingDirty(true);
    });
    act(() => result.current.handleSwitch("design"));
    expect(window.confirm).toHaveBeenCalledTimes(1);
    expect(window.confirm).toHaveBeenCalledWith(
      "当前阶段有未保存的编辑，切换环节将丢失这些修改。确定离开吗？"
    );
    expect(result.current.viewingStage).toBeNull(); // 未切换
    expect(result.current.editingStage).toBe(true);
    expect(result.current.editingDirty).toBe(true);
  });

  it("有未保存编辑且用户确认 → 切换并清空编辑态", () => {
    vi.stubGlobal("confirm", vi.fn(() => true));
    const { result } = renderHook(() => useStages(makeDeps()));
    act(() => {
      result.current.setEditingStage(true);
      result.current.setEditingDirty(true);
    });
    act(() => result.current.handleSwitch("design"));
    expect(window.confirm).toHaveBeenCalledTimes(1);
    expect(result.current.viewingStage).toBe("design");
    expect(result.current.editingStage).toBe(false);
    expect(result.current.editingDirty).toBe(false);
  });

  it("仅进入编辑态但未改动 → 不弹确认框直接切换", () => {
    vi.stubGlobal("confirm", vi.fn(() => true));
    const { result } = renderHook(() => useStages(makeDeps()));
    act(() => result.current.setEditingStage(true)); // editingDirty 仍为 false
    act(() => result.current.handleSwitch("design"));
    expect(window.confirm).not.toHaveBeenCalled();
    expect(result.current.viewingStage).toBe("design");
  });
});

// A5：切需求的防丢失守卫必须排在**任何状态写入之前**。旧实现先 setSelectedId /
// setViewingStage 再弹 confirm，用户点「取消」后 selectedId 指向新需求，而 stages /
// content / ledger 仍是旧需求数据，后续确认 / 保存 / 运行会把旧内容写进新需求。
describe("useStages · 切需求守卫（A5）", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.listCodebases.mockResolvedValue([]);
    apiMock.listStages.mockResolvedValue({ stages: [], codebase_statuses: {} });
    apiMock.getOutput.mockResolvedValue({ status: "draft", content: null });
    apiMock.getReviewScope.mockResolvedValue(null);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("有未保存编辑且取消 → 零副作用：不切需求、不复位环节、不发任何请求", async () => {
    vi.stubGlobal("confirm", vi.fn(() => false));
    const deps = makeDeps();
    const { result } = renderHook(() => useStages(deps));
    act(() => {
      result.current.setEditingStage(true);
      result.current.setEditingDirty(true);
      result.current.setViewingStage("design");
    });

    await act(async () => { await result.current.loadRequirement("r-new"); });

    expect(window.confirm).toHaveBeenCalledTimes(1);
    expect(deps.setSelectedId).not.toHaveBeenCalled();
    expect(deps.setCurrentCodebaseId).not.toHaveBeenCalled();
    expect(deps.setCodebases).not.toHaveBeenCalled();
    expect(apiMock.listCodebases).not.toHaveBeenCalled();
    expect(result.current.viewingStage).toBe("design");
    expect(result.current.editingStage).toBe(true);
    expect(result.current.editingDirty).toBe(true);
  });

  it("用户确认 → 先切 selectedId 再加载，并复位查看环节 / 编辑态", async () => {
    vi.stubGlobal("confirm", vi.fn(() => true));
    const deps = makeDeps();
    const { result } = renderHook(() => useStages(deps));
    act(() => {
      result.current.setEditingStage(true);
      result.current.setEditingDirty(true);
      result.current.setViewingStage("design");
    });

    await act(async () => { await result.current.loadRequirement("r-new"); });

    expect(deps.setSelectedId).toHaveBeenCalledWith("r-new");
    expect(apiMock.listCodebases).toHaveBeenCalledWith("r-new");
    expect(result.current.viewingStage).toBeNull();
    expect(result.current.editingStage).toBe(false);
    expect(result.current.editingDirty).toBe(false);
  });

  it("无未保存编辑 → 不弹确认框，直接切换并加载", async () => {
    const confirmSpy = vi.fn(() => true);
    vi.stubGlobal("confirm", confirmSpy);
    const deps = makeDeps();
    const { result } = renderHook(() => useStages(deps));

    await act(async () => { await result.current.loadRequirement("r2"); });

    expect(confirmSpy).not.toHaveBeenCalled();
    expect(deps.setSelectedId).toHaveBeenCalledWith("r2");
    expect(apiMock.listCodebases).toHaveBeenCalledWith("r2");
  });
});

// 回归：旧实现在 try 之前先 setSelectedId，catch 只弹 Toast 不回滚 →
// 「新需求 id + 旧需求 stages/content」会被拿去确认/运行；且无请求序号，快速连点会串数据。
describe("useStages · 事务性切换与竞态作废", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.listCodebases.mockResolvedValue([]);
  });

  it("listCodebases 失败 → 零状态写入，不指向失败的需求", async () => {
    apiMock.listCodebases.mockRejectedValueOnce(new Error("网络断开"));
    const deps = makeDeps();
    const { result } = renderHook(() => useStages(deps));

    await act(async () => { await result.current.loadRequirement("r-broken"); });

    expect(deps.setSelectedId).not.toHaveBeenCalled();
    expect(deps.setCurrentCodebaseId).not.toHaveBeenCalled();
    expect(deps.setCodebases).not.toHaveBeenCalled();
    expect(deps.push).toHaveBeenCalledWith(expect.stringContaining("已保留当前需求"), "err");
    expect(result.current.stages).toEqual([]);
  });

  it("快速连点两个需求：迟到的旧响应不得覆写已生效的新上下文", async () => {
    let resolveFirst!: (v: unknown[]) => void;
    const first = new Promise<unknown[]>((r) => { resolveFirst = r; });
    apiMock.listCodebases
      .mockImplementationOnce(() => first)
      .mockResolvedValueOnce([{ id: "cb2" }]);
    const deps = makeDeps();
    const { result } = renderHook(() => useStages(deps));

    let slow!: Promise<void>;
    await act(async () => {
      slow = result.current.loadRequirement("r-slow");
      await result.current.loadRequirement("r-fast");
    });

    expect(deps.setSelectedId).toHaveBeenCalledTimes(1);
    expect(deps.setSelectedId).toHaveBeenCalledWith("r-fast");

    // 旧请求迟到：seq 已过期，必须直接作废
    await act(async () => { resolveFirst([{ id: "cb1" }]); await slow; });
    expect(deps.setSelectedId).toHaveBeenCalledTimes(1);
    expect(deps.setSelectedId).toHaveBeenLastCalledWith("r-fast");
    expect(deps.setCurrentCodebaseId).toHaveBeenLastCalledWith("cb2");
  });
});

// 工作台顶部的「需求流程编排存在问题」横幅依赖这条数据链：
// listStages 下发 → useStages 保存 → refreshStages 覆盖 → 切需求清空。
describe("useStages · 流程编排健康度", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.listStages.mockResolvedValue({
      stages: [], codebaseStatuses: {},
      pipelineHealth: { ok: true, issues: [] },
    });
    apiMock.getOutput.mockResolvedValue({ content: null });
    apiMock.listCodebases.mockResolvedValue([]);
  });

  it("refreshStages 保存后端健康度，修复编排后再次刷新会覆盖旧结论", async () => {
    const { result } = renderHook(() => useStages(makeDeps()));
    apiMock.listStages.mockResolvedValueOnce({
      stages: [], codebaseStatuses: {},
      pipelineHealth: { ok: false, issues: [{ code: "empty_pipeline", message: "没有可运行阶段" }] },
    });
    await act(async () => { await result.current.refreshStages("r1", null); });
    expect(result.current.pipelineHealth?.ok).toBe(false);
    expect(result.current.pipelineHealth?.issues[0].code).toBe("empty_pipeline");

    await act(async () => { await result.current.refreshStages("r1", null); });
    expect(result.current.pipelineHealth).toEqual({ ok: true, issues: [] });
  });

  it("切换需求时清空上一需求的健康度，不残留旧横幅", async () => {
    const { result } = renderHook(() => useStages(makeDeps()));
    apiMock.listStages.mockResolvedValueOnce({
      stages: [], codebaseStatuses: {},
      pipelineHealth: { ok: false, issues: [{ code: "cycle", message: "成环" }] },
    });
    await act(async () => { await result.current.refreshStages("r1", null); });
    expect(result.current.pipelineHealth?.ok).toBe(false);

    await act(async () => { await result.current.loadRequirement("r2"); });
    expect(result.current.pipelineHealth).toBeNull();
  });
});
