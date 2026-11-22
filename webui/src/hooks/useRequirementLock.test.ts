// useRequirementLock · 需求占用采集。
//
// 锁住三件事：
// 1. 选中需求就拉一次（不轮询就只能等用户点运行撞 409 才知道被占用）；
// 2. 强制释放**必须带锁自身的 scope_key**（锁按 (需求, scope) 生成 rid，漏传会去释放
//    一把不存在的锁并静默返回 false）；
// 3. 释放后以刷新结果为准，不做乐观更新。
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor, act } from "@testing-library/react";

vi.mock("../lib/api", () => ({
  locksApi: { list: vi.fn(), forceRelease: vi.fn() },
}));

import { locksApi, type RequirementLock } from "../lib/api";
import { useRequirementLock } from "./useRequirementLock";

const LOCK: RequirementLock = {
  requirement_id: "r1",
  scope_key: "cb1",
  holder_task_id: "task-9",
  holder_user: "user-b",
  holder_node: "MacBook-A",
  status: "active",
  message: "该需求正在执行：张三 …",
};

const listMock = locksApi.list as unknown as ReturnType<typeof vi.fn>;
const releaseMock = locksApi.forceRelease as unknown as ReturnType<typeof vi.fn>;

describe("useRequirementLock", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listMock.mockResolvedValue({ locks: [LOCK] });
    releaseMock.mockResolvedValue({ ok: true });
  });

  it("选中需求即采集一次占用", async () => {
    const { result } = renderHook(() => useRequirementLock("r1"));
    await waitFor(() => expect(result.current.lock?.holder_task_id).toBe("task-9"));
    expect(listMock).toHaveBeenCalledWith("r1");
    expect(result.current.locks).toHaveLength(1);
  });

  it("无需求时不发请求，状态为空", async () => {
    const { result } = renderHook(() => useRequirementLock(null));
    await waitFor(() => expect(result.current.lock).toBeNull());
    expect(listMock).not.toHaveBeenCalled();
  });

  it("采集失败保留上一次结果（不把「有人占着」抖没）", async () => {
    const { result } = renderHook(() => useRequirementLock("r1"));
    await waitFor(() => expect(result.current.lock).not.toBeNull());

    listMock.mockRejectedValueOnce(new Error("boom"));
    await act(async () => { await result.current.refresh(); });
    expect(result.current.lock?.holder_task_id).toBe("task-9");
  });

  it("强制释放带上锁自身的 scope_key，并在之后重新采集", async () => {
    const { result } = renderHook(() => useRequirementLock("r1"));
    await waitFor(() => expect(result.current.lock).not.toBeNull());

    listMock.mockResolvedValue({ locks: [] });
    let ok = false;
    await act(async () => { ok = await result.current.forceRelease("管理员强制释放"); });

    expect(ok).toBe(true);
    expect(releaseMock).toHaveBeenCalledWith("r1", { scopeKey: "cb1", reason: "管理员强制释放" });
    // 释放后刷新结果覆盖本地：锁消失
    await waitFor(() => expect(result.current.lock).toBeNull());
    expect(listMock).toHaveBeenCalledTimes(2);
  });
});

describe("useRequirementLock · loaded（区分「没问到」和「确实没人占」）", () => {
  it("成功采集后 loaded=true（调用方才能据「无锁」下结论）", async () => {
    listMock.mockResolvedValue({ locks: [] });
    const { result } = renderHook(() => useRequirementLock("r1"));
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.lock).toBeNull();
  });

  it("采集失败不置 loaded：空结果不代表没人占着", async () => {
    listMock.mockRejectedValue(new Error("boom"));
    const { result } = renderHook(() => useRequirementLock("r1"));
    await act(async () => { await result.current.refresh(); });
    expect(result.current.loaded).toBe(false);
  });
});
