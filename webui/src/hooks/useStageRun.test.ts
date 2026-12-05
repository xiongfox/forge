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

// 多阶段并行执行：工作台视图固定在当前阶段，不随运行中的阶段来回切换。
// 并行流各自写入自己的缓冲桶，不串进固定视图；一个阶段结束不牵连另一个的运行态。
describe("useStageRun · 多阶段并行（视图固定）", () => {
  it("两阶段并行时各自归桶互不串显，工作台不切视角，结束一个不影响另一个", async () => {
    const options: any[] = [];
    const resolvers: Record<string, () => void> = {};
    const connect = vi.fn((opts: any) => {
      options.push(opts);
      return new Promise<void>((resolve) => { resolvers[opts.stage] = resolve; });
    });

    // viewingStage 固定为 research：即便 plan 同时在跑，主视图也不许跳过去
    const { result } = renderHook(() =>
      useStageRun(makeDeps({ viewingStage: "research", connectStageRun: connect })));

    await act(async () => { void result.current.followStage("research", false); });
    act(() => { options[0].handlers.onChunk("研究正文", 1); });
    expect(result.current.streamText).toBe("研究正文");

    await act(async () => { void result.current.followStage("plan", false); });
    act(() => { options[1].handlers.onChunk("方案正文", 1); });
    expect(connect).toHaveBeenCalledTimes(2);
    expect([...result.current.runningStageIds].sort()).toEqual(["plan", "research"]);

    // 工作台视图固定：plan 的输出只进 plan 桶，主视图仍显示 research
    expect(result.current.streamText).toBe("研究正文");

    await act(async () => { resolvers.research(); await Promise.resolve(); });
    expect(result.current.runningStageIds).toEqual(["plan"]);
    expect(result.current.streamText).toBe("研究正文");

    await act(async () => { resolvers.plan(); await Promise.resolve(); });
    expect(result.current.runningStageIds).toEqual([]);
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

// 回归：阶段跑完后「文档没即时展现，必须手工刷新页面」。
// 根因是收尾刷新只挂在 done 事件上——服务端事件缓冲被截断（推理模型 thought+content
// 双流，长跑必超上限）时 done 会丢，前端于是一直停在旧看板。
describe("useStageRun · 运行收尾刷新", () => {
  it("流结束但没收到 done → 仍刷新阶段总览与产出", async () => {
    // 真的开出过流（onOpen）才算「本轮运行结束」，否则见下一条用例
    const connect = vi.fn(async (opts: any) => { opts.onOpen?.(); });   // 全程不调 onDone
    const refreshStages = vi.fn().mockResolvedValue([]);
    const { result } = renderHook(() =>
      useStageRun(makeDeps({ connectStageRun: connect, refreshStages })));

    await act(async () => { await result.current.followStage("plan", false); });

    expect(refreshStages).toHaveBeenCalledWith("r1", "cb1");
  });

  // 回归：自激刷新环。订阅续看时若「探测不到活跃任务」（什么都没连上就返回），
  // 却仍触发收尾刷新，刷新会产生新的 stages 数组 → followStage 身份变化 →
  // 上层「后端还在跑吗」的探测 effect 重跑 → 再次订阅续看 → 再刷新……
  // 真实现象是整页持续闪烁、后端被 /stages + /stage/output/* + /status 打成刷屏。
  it("没连上任何流（探测不到活跃任务）→ 不触发收尾刷新", async () => {
    const connect = vi.fn(async () => { /* 既不 onOpen，也不 done：等价于 404 早退 */ });
    const refreshStages = vi.fn().mockResolvedValue([]);
    const { result } = renderHook(() =>
      useStageRun(makeDeps({ connectStageRun: connect, refreshStages })));

    await act(async () => { await result.current.followStage("plan", true); });

    expect(connect).toHaveBeenCalledTimes(1);
    expect(refreshStages).not.toHaveBeenCalled();
  });

  it("收到 done → 刷新且只刷一次（兜底不重复触发）", async () => {
    const connect = vi.fn(async (opts: any) => { await opts.handlers.onDone?.(); });
    const refreshStages = vi.fn().mockResolvedValue([]);
    const { result } = renderHook(() =>
      useStageRun(makeDeps({ connectStageRun: connect, refreshStages })));

    await act(async () => { await result.current.followStage("plan", false); });

    expect(refreshStages).toHaveBeenCalledTimes(1);
  });

  it("用户取消（切需求 abort）不触发兜底刷新", async () => {
    const connect = vi.fn((opts: any) => new Promise<void>((_, reject) => {
      opts.signal.addEventListener("abort", () => reject(new Error("aborted")));
    }));
    const refreshStages = vi.fn().mockResolvedValue([]);
    const { result, rerender } = renderHook(
      ({ id }: { id: string }) =>
        useStageRun(makeDeps({ selectedId: id, connectStageRun: connect, refreshStages })),
      { initialProps: { id: "r1" } }
    );

    act(() => { void result.current.followStage("plan", false); });
    await act(async () => { rerender({ id: "r2" }); });

    expect(refreshStages).not.toHaveBeenCalled();
  });
});

// 需求占用（requirement_locks）：运行被锁拒绝时，必须留下**可解释的常驻凭据**，
// 而不只是 3 秒 toast —— 用户没有操作痕迹可循，toast 消失后他无从回答「为什么没反应」。
describe("useStageRun · 需求占用", () => {
  const HOLDER = {
    requirement_id: "r1", holder_task_id: "t1", holder_user: "user-b",
    holder_node: "MacBook-A", holder_stage: "plan", status: "active",
  };

  it("启动被 409 拒绝 → 记下占用凭据（阶段名 + 后端文案 + 持有者）", async () => {
    const connect = vi.fn(async (opts: any) => {
      opts.handlers.onLocked?.({
        code: "requirement_locked",
        message: "该需求正在执行：张三 于 2026-11-19 14:00:00 发起「plan」，当前在 MacBook-A。",
        holder: HOLDER,
      });
    });
    const { result } = renderHook(() => useStageRun(makeDeps({
      connectStageRun: connect,
      stages: [{ id: "plan", name: "研发计划" } as any],
    })));

    await act(async () => { await result.current.handleRun("plan"); });

    const block = result.current.runBlock!;
    expect(block.stageId).toBe("plan");
    expect(block.stageName).toBe("研发计划");
    expect(block.message).toContain("张三");
    expect(block.holder?.holder_user).toBe("user-b");
    // 被拒 ≠ 在跑：运行态必须复位，否则卡片永远转圈
    expect(result.current.runningStage).toBeNull();
  });

  it("重新发起运行时先清掉上一轮的占用条（避免与本次运行态同屏矛盾）", async () => {
    const connect = vi.fn(async (opts: any) => {
      opts.handlers.onLocked?.({ code: "requirement_locked", message: "上一次被拒", holder: HOLDER });
    });
    const { result } = renderHook(() => useStageRun(makeDeps({ connectStageRun: connect })));

    await act(async () => { await result.current.handleRun("plan"); });
    expect(result.current.runBlock).not.toBeNull();

    connect.mockImplementationOnce(async () => { /* 这次正常起跑，不再被拒 */ });
    await act(async () => { await result.current.handleRun("plan"); });
    expect(result.current.runBlock).toBeNull();
  });

  it("切需求清空占用凭据（不能把「张工在跑」挂到另一个需求上）", async () => {
    const connect = vi.fn(async (opts: any) => {
      opts.handlers.onLocked?.({ code: "requirement_locked", message: "被占用", holder: HOLDER });
    });
    const { result, rerender } = renderHook(
      ({ id }: { id: string }) => useStageRun(makeDeps({ selectedId: id, connectStageRun: connect })),
      { initialProps: { id: "r1" } }
    );

    await act(async () => { await result.current.handleRun("plan"); });
    expect(result.current.runBlock).not.toBeNull();

    await act(async () => { rerender({ id: "r2" }); });
    expect(result.current.runBlock).toBeNull();
  });
});
