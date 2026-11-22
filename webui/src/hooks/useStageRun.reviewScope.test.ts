// 评审范围门禁（review 阶段运行前）的两个真实坑：
//
// 1. **缓存判门禁**：确认动作发生在评审卡片的「待确认事项」区，确认后阶段总览会重刷
//    （待确认项清空、运行按钮恢复可点），但 `reviewScope` 是另一份状态、不会跟着变。
//    旧实现优先用缓存 → 「卡片上已经没有待确认项、按钮亮着，点下去却被一句
//    『评审范围尚未确认』弹回来」，而且没有任何操作能把它变回已确认（死循环）。
// 2. **拦下时不可执行**：提示只写「请先确认 4 项」，没说还差哪几项、去哪确认。
//    自定义流程没有 build 阶段时这 4 项在看板上从不出现（后端注入判据写死 build 已确认），
//    用户被永久拦在评审之外。
//
// 这里锁住「现取为准」与「说清还差哪几项 + 重刷阶段总览」两条契约。
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const h = vi.hoisted(() => ({ getReviewScope: vi.fn() }));

vi.mock("../lib/api", () => ({
  api: { getReviewScope: (...args: unknown[]) => h.getReviewScope(...args) },
}));
vi.mock("../lib/sse", () => ({
  connectStageRun: vi.fn().mockResolvedValue(undefined),
}));

import { useStageRun } from "./useStageRun";

type StageRunDeps = Parameters<typeof useStageRun>[0];

function makeDeps(overrides: Partial<StageRunDeps> = {}): StageRunDeps {
  return {
    selectedId: "r1",
    currentCodebaseId: "cb1",
    stages: [],
    provider: "p",
    model: "m",
    reviewScope: null,
    setReviewScope: vi.fn(),
    openCodebaseSettings: vi.fn(),
    setLedgerOpen: vi.fn(),
    push: vi.fn(),
    connectStageRun: vi.fn().mockResolvedValue(undefined),
    refreshStages: vi.fn().mockResolvedValue([]),
    refreshMeta: vi.fn().mockResolvedValue({}),
    refreshLedger: vi.fn().mockResolvedValue(undefined),
    gateGuide: vi.fn(),
    ...overrides,
  };
}

const SCOPE_ITEMS = [
  { scope_key: "0:branch", text: "代码分支（订单系统）", suggestion: "yas-master", confirmed: false },
  { scope_key: "0:local_path", text: "本地代码库地址（订单系统）", suggestion: "/repo", confirmed: false },
  { scope_key: "0:time_range", text: "代码时间范围（订单系统）", suggestion: "2026-01-01 ~ 当前", confirmed: false },
  { scope_key: "0:keywords", text: "提交记录匹配关键字（订单系统）", suggestion: "支付", confirmed: false },
];

beforeEach(() => {
  h.getReviewScope.mockReset();
});

describe("useStageRun · 评审范围门禁", () => {
  it("缓存说未确认、现取说已确认：以现取为准放行，不许拿旧缓存拦人", async () => {
    const connect = vi.fn().mockResolvedValue(undefined);
    const setReviewScope = vi.fn();
    const push = vi.fn();
    h.getReviewScope.mockResolvedValue({ ok: true, confirmed: true, items: [] });
    const { result } = renderHook(() => useStageRun(makeDeps({
      connectStageRun: connect,
      setReviewScope,
      push,
      // 缓存是确认之前的旧快照——旧实现就是被它拦下的
      reviewScope: { ok: true, confirmed: false },
    })));

    await act(async () => { await result.current.handleRun("review"); });

    expect(h.getReviewScope).toHaveBeenCalledWith("r1", "cb1");
    expect(setReviewScope).toHaveBeenCalled();          // 新快照写回，避免下次再被旧缓存误导
    expect(connect).toHaveBeenCalledTimes(1);           // 真的跑起来了
    expect(push.mock.calls.some(([, k]) => k === "err")).toBe(false);
  });

  it("现取仍未确认：说清还差哪几项、去哪确认，并重刷阶段总览让它们出现", async () => {
    const connect = vi.fn().mockResolvedValue(undefined);
    const push = vi.fn();
    const refreshStages = vi.fn().mockResolvedValue([]);
    h.getReviewScope.mockResolvedValue({ ok: true, confirmed: false, items: SCOPE_ITEMS });
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect, push, refreshStages })));

    await act(async () => { await result.current.handleRun("review"); });

    expect(connect).not.toHaveBeenCalled();             // 拦住，不空跑
    const err = push.mock.calls.find(([, k]) => k === "err");
    expect(err?.[0]).toContain("4 项待确认");
    expect(err?.[0]).toContain("代码分支（订单系统）");   // 差哪几项：逐项点名
    expect(err?.[0]).toContain("待确认事项");             // 去哪确认：指出入口
    expect(refreshStages).toHaveBeenCalledWith("r1", "cb1");
  });

  it("只剩部分未确认时只点名剩余的，不把已确认的算进去", async () => {
    const push = vi.fn();
    h.getReviewScope.mockResolvedValue({
      ok: true,
      confirmed: false,
      items: [{ ...SCOPE_ITEMS[0], confirmed: true }, SCOPE_ITEMS[3]],
    });
    const { result } = renderHook(() => useStageRun(makeDeps({ push })));

    await act(async () => { await result.current.handleRun("review"); });

    const err = push.mock.calls.find(([, k]) => k === "err");
    expect(err?.[0]).toContain("尚有 1 项待确认");
    expect(err?.[0]).toContain("提交记录匹配关键字");
    expect(err?.[0]).not.toContain("代码分支");
  });

  it("现取失败时回落缓存：缓存已确认则照常运行（后端门禁兜底，不因一次网络抖动卡死）", async () => {
    const connect = vi.fn().mockResolvedValue(undefined);
    h.getReviewScope.mockRejectedValue(new Error("network down"));
    const { result } = renderHook(() => useStageRun(makeDeps({
      connectStageRun: connect,
      reviewScope: { ok: true, confirmed: true },
    })));

    await act(async () => { await result.current.handleRun("review"); });

    expect(connect).toHaveBeenCalledTimes(1);
  });
});
