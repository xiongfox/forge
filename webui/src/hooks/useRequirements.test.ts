import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// 选中态持久化：刷新后能恢复上次需求，依赖这份本地记录；同时要保证清空选中不留脏指针。
const { apiMock } = vi.hoisted(() => ({
  apiMock: {
    listRequirements: vi.fn(async () => []),
    getRequirement: vi.fn(async () => ({ content: "" })),
  },
}));

vi.mock("../lib/api", () => ({ api: apiMock }));

import {
  useRequirements, readLastRequirementId, clearLastRequirementId,
} from "./useRequirements";

describe("useRequirements · 上次选中需求的本地记忆", () => {
  beforeEach(() => localStorage.clear());

  it("选中即落盘，清空选中同步清盘", () => {
    const { result } = renderHook(() => useRequirements());

    act(() => result.current.setSelectedId("r1"));
    expect(result.current.selectedId).toBe("r1");
    expect(readLastRequirementId()).toBe("r1");

    act(() => result.current.setSelectedId(null));
    expect(result.current.selectedId).toBeNull();
    expect(readLastRequirementId()).toBeNull();
  });

  it("clearLastRequirementId 可清除失效指针且幂等", () => {
    localStorage.setItem("forge:last-requirement:v1", "r9");
    expect(readLastRequirementId()).toBe("r9");

    clearLastRequirementId();
    expect(readLastRequirementId()).toBeNull();
    // 再次调用不抛错（需求已不存在时会被重复清理）
    expect(() => clearLastRequirementId()).not.toThrow();
  });
});
