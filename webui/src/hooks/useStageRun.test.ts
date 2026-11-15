// SSE 续看集成测试：验证「后台运行自动订阅事件流」的核心契约。
//  - 订阅续看（subscribeOnly=true）不清空已显示的实时内容，且按 (需求, 阶段, 系统) 订阅；
//  - 启动运行（subscribeOnly=false）先清空旧实时内容再订阅；
//  - 同一阶段重复订阅续看去重（followingRef 互斥键），只发起一次连接。
// api / sse 均 mock：sse 的 connectStageRun 由 deps 注入，网络不触发。
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../lib/api", () => ({
  api: new Proxy({}, { get: () => vi.fn() }),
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

describe("useStageRun · SSE 续看 followStage", () => {
  it("订阅续看（subscribeOnly=true）：不清空已有实时内容，并按 (需求,阶段,系统) 订阅", async () => {
    const connect = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));
    act(() => result.current.setStreamText("已经滚动的实时输出"));

    await act(async () => {
      await result.current.followStage("review", true);
    });

    expect(connect).toHaveBeenCalledTimes(1);
    const opts = connect.mock.calls[0][0];
    expect(opts.subscribeOnly).toBe(true);
    expect(opts.stage).toBe("review");
    expect(opts.requirementId).toBe("r1");
    expect(opts.codebaseId).toBe("cb1");
    // 续看必须保留已显示的实时内容，否则表现为「实时输出不展示内容」
    expect(result.current.streamText).toBe("已经滚动的实时输出");
  });

  it("启动运行（subscribeOnly=false）：先清空旧实时内容再订阅", async () => {
    const connect = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));
    act(() => result.current.setStreamText("上一轮的旧内容"));

    await act(async () => {
      await result.current.followStage("research", false);
    });

    expect(connect).toHaveBeenCalledTimes(1);
    const opts = connect.mock.calls[0][0];
    expect(opts.subscribeOnly).toBe(false);
    expect(result.current.streamText).toBe(""); // 启动运行清空旧内容
  });

  it("同一阶段重复订阅续看去重：只发起一次连接", async () => {
    let resolve!: () => void;
    const connect = vi.fn(
      () => new Promise<void>((r) => { resolve = r; })
    );
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));

    // 两次同步调用：第一次占用 subKey，第二次应短路返回
    act(() => {
      void result.current.followStage("review", true);
      void result.current.followStage("review", true);
    });
    expect(connect).toHaveBeenCalledTimes(1);

    await act(async () => { resolve(); });
  });

  it("运行结束（finally）清理运行态：runningStage 复位", async () => {
    const connect = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));
    await act(async () => {
      await result.current.followStage("review", false);
    });
    // 启动实例收尾后，本阶段 runningStage 复位（除非其它阶段在跑）
    expect(result.current.runningStage).toBeNull();
  });
});

// A6：连接必须有可取消的生命周期，且同一 (需求, 阶段, 系统) 不允许双流并存。
describe("useStageRun · 连接取消与去重（A6）", () => {
  it("切需求会 abort 上一需求的活跃流，避免旧输出串显", () => {
    const connect = vi.fn(() => new Promise<void>(() => {}));
    const { result, rerender } = renderHook(
      ({ id }: { id: string }) =>
        useStageRun(makeDeps({ selectedId: id, connectStageRun: connect })),
      { initialProps: { id: "r1" } }
    );

    act(() => { void result.current.followStage("review", true); });
    const signal = connect.mock.calls[0][0].signal as AbortSignal;
    expect(signal.aborted).toBe(false);

    rerender({ id: "r2" });
    expect(signal.aborted).toBe(true);
  });

  it("主动重新运行前先取消已有订阅流，避免两条流把正文翻倍", () => {
    const connect = vi.fn(() => new Promise<void>(() => {}));
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));

    act(() => { void result.current.followStage("review", true); });
    const subSignal = connect.mock.calls[0][0].signal as AbortSignal;

    act(() => { void result.current.followStage("review", false); });

    expect(subSignal.aborted).toBe(true);
    expect(connect).toHaveBeenCalledTimes(2);
    expect(connect.mock.calls[1][0].subscribeOnly).toBe(false);
  });

  it("同一标签页内所有连接共享稳定 clientId（供服务端替换旧订阅）", () => {
    const connect = vi.fn(() => new Promise<void>(() => {}));
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));

    act(() => { void result.current.followStage("research", false); });
    act(() => { void result.current.followStage("review", false); });

    const first = connect.mock.calls[0][0].clientId;
    expect(first).toBeTruthy();
    expect(connect.mock.calls[1][0].clientId).toBe(first);
  });
});

// 回归：订阅续看曾因不传 cursor 而从 0 全量补发缓冲事件，正文/思考直接翻倍。
describe("useStageRun · 续看进度与事件幂等", () => {
  it("续看透传上次缓存的 cursor；启动运行重置为 0", async () => {
    const connect = vi.fn(async (opts: any) => { opts.onCursor?.(9); });
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));

    await act(async () => { await result.current.followStage("review", true); });
    expect(connect.mock.calls[0][0].cursor).toBe(0);
    expect(connect.mock.calls[0][0].subscribeOnly).toBe(true);

    // 连接结束后重新续看：必须从缓存的 9 接着消费，而不是从 0 重放
    await act(async () => { await result.current.followStage("review", true); });
    expect(connect.mock.calls[1][0].cursor).toBe(9);

    // 主动重新运行是新一轮会话，序号归零
    await act(async () => { await result.current.followStage("review", false); });
    expect(connect.mock.calls[2][0].cursor).toBe(0);
  });

  it("重复 seq 的补发事件只追加一次正文/思考", async () => {
    const connect = vi.fn(async (opts: any) => {
      const h = opts.handlers;
      h.onChunk("A", 1);
      h.onChunk("A", 1);     // 服务端边界补发
      h.onThought("T", 2);
      h.onThought("T", 2);
      h.onChunk("B", 3);
    });
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));

    await act(async () => { await result.current.followStage("research", false); });

    expect(result.current.streamText).toBe("AB");
    expect(result.current.streamThought).toBe("T");
  });
});
