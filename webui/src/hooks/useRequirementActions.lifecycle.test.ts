import { renderHook, act, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Requirement } from "../lib/api";

const { apiMock } = vi.hoisted(() => ({
  apiMock: {
    setRequirementStatus: vi.fn(),
    archiveRequirement: vi.fn(),
    updateRequirement: vi.fn(),
    updateRequirementFields: vi.fn(),
    getRequirement: vi.fn(),
    resetRequirementOutputs: vi.fn(),
    uploadRequirementDoc: vi.fn(),
  },
}));

vi.mock("../lib/api", () => ({ api: apiMock }));
vi.mock("../lib/docConvert", () => ({ fileToMarkdown: vi.fn() }));

import { useRequirementActions } from "./useRequirementActions";

function req(id: string, status = "open"): Requirement {
  return { id, name: "需求标题", content: "需求正文", status } as Requirement;
}

function makeDeps(overrides: Record<string, unknown> = {}) {
  return {
    selectedId: "r1",
    clearSelection: vi.fn(),
    currentCodebaseId: null,
    requirements: [req("r1"), req("r2")],
    setRequirements: vi.fn(),
    setSummaries: vi.fn(),
    loadRequirement: vi.fn(async () => {}),
    refreshRequirements: vi.fn(async () => {}),
    refreshMeta: vi.fn(async () => {}),
    refreshStages: vi.fn(async () => {}),
    refreshLedger: vi.fn(async () => {}),
    refreshCodebases: vi.fn(async () => {}),
    push: vi.fn(),
    ...overrides,
  };
}

describe("需求生命周期动作：关闭可重开，归档才隐藏", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.setRequirementStatus.mockResolvedValue({ status: "closed", closed_reason: "完成" });
    apiMock.archiveRequirement.mockResolvedValue({ success: true });
  });

  it("关闭走 setRequirementStatus，本地列表仍保留该需求", async () => {
    const deps = makeDeps();
    const { result } = renderHook(() => useRequirementActions(deps as never));
    await act(async () => { await result.current.closeRequirement("r1", "完成"); });
    expect(apiMock.setRequirementStatus).toHaveBeenCalledWith("r1", {
      status: "closed", closed_reason: "完成",
    });
    const setter = deps.setRequirements as ReturnType<typeof vi.fn>;
    const next = setter.mock.calls[0][0](deps.requirements as Requirement[]);
    expect(next).toHaveLength(2);
    expect(next[0].status).toBe("closed");
    expect(deps.clearSelection).not.toHaveBeenCalled();
  });

  it("重开只改 status，不传标题正文（避免清空需求）", async () => {
    apiMock.setRequirementStatus.mockResolvedValue({ status: "open", closed_reason: null });
    const deps = makeDeps({ requirements: [req("r1", "closed")] });
    const { result } = renderHook(() => useRequirementActions(deps as never));
    await act(async () => { await result.current.reopenRequirement("r1"); });
    expect(apiMock.setRequirementStatus).toHaveBeenCalledWith("r1", { status: "open" });
    expect(apiMock.updateRequirement).not.toHaveBeenCalled();
  });

  it("归档当前需求后清选中态，防止看板停留在隐藏需求上", async () => {
    const deps = makeDeps();
    const { result } = renderHook(() => useRequirementActions(deps as never));
    await act(async () => { await result.current.archiveRequirement("r1", "误建"); });
    expect(apiMock.archiveRequirement).toHaveBeenCalledWith("r1", "误建");
    const setter = deps.setRequirements as ReturnType<typeof vi.fn>;
    expect(setter.mock.calls[0][0](deps.requirements as Requirement[]).map((r: Requirement) => r.id))
      .toEqual(["r2"]);
    expect(deps.clearSelection).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(deps.refreshMeta).toHaveBeenCalled());
  });

  it("归档非当前需求不动选中态", async () => {
    const deps = makeDeps();
    const { result } = renderHook(() => useRequirementActions(deps as never));
    await act(async () => { await result.current.archiveRequirement("r2"); });
    expect(deps.clearSelection).not.toHaveBeenCalled();
  });
});

describe("内容编辑与配置保存职责分离", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.updateRequirement.mockResolvedValue({ ...req("r1"), updated_at: "t1" });
    apiMock.updateRequirementFields.mockResolvedValue({ ...req("r1"), updated_at: "t2" });
  });

  it("保存内容只 PUT 标题 / 正文 / 引用，不传配置字段", async () => {
    const deps = makeDeps();
    const { result } = renderHook(() => useRequirementActions(deps as never));
    await act(async () => {
      await result.current.saveRequirementContent("r1", "新标题", "新正文", []);
    });
    expect(apiMock.updateRequirement).toHaveBeenCalledWith("r1", "新标题", "新正文", []);
    // 内容保存不刷 meta（配置由弹窗负责），但要刷阶段（正文变更标 stale）
    expect(deps.refreshStages).toHaveBeenCalledWith("r1");
    expect(deps.refreshMeta).not.toHaveBeenCalled();
  });

  it("保存配置只 PUT 配置字段，不碰标题 / 正文 / 引用，也不刷阶段", async () => {
    const deps = makeDeps();
    const { result } = renderHook(() => useRequirementActions(deps as never));
    await act(async () => {
      await result.current.saveRequirementConfig("r1", { owner: "users:fox", priority: "high" });
    });
    expect(apiMock.updateRequirementFields).toHaveBeenCalledWith("r1", {
      owner: "users:fox", priority: "high",
    });
    expect(apiMock.updateRequirement).not.toHaveBeenCalled();
    // 配置变更不标 stale，不刷阶段；但要刷 meta 让侧栏摘要 / 负责人即时更新
    expect(deps.refreshStages).not.toHaveBeenCalled();
    expect(deps.refreshMeta).toHaveBeenCalled();
  });
});
