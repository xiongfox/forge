// A6：SSE 连接生命周期。用可控的假流替代真实网络，验证
// 「取消静默结束 / 409 改订阅 / 无运行状态不无限重连 / client_id 与豁免超时」。
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { connectStageRun, type RunHandlers } from "./sse";

function sseBody(events: unknown[]) {
  const enc = new TextEncoder();
  const chunks = events.map((e) => enc.encode(`data: ${JSON.stringify(e)}\n\n`));
  return {
    getReader() {
      let i = 0;
      return {
        read: async () =>
          i < chunks.length
            ? { done: false, value: chunks[i++] }
            : { done: true, value: undefined },
        releaseLock: () => {},
      };
    },
  } as unknown as ReadableStream<Uint8Array>;
}

function streamResponse(events: unknown[]): Response {
  return { ok: true, status: 200, body: sseBody(events) } as unknown as Response;
}

function makeHandlers() {
  return {
    onChunk: vi.fn(), onDone: vi.fn(), onError: vi.fn(), onBlocked: vi.fn(),
  } satisfies RunHandlers;
}

describe("connectStageRun · SSE 生命周期（A6）", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("消费正文直到 done，只建立一条连接", async () => {
    const fetchMock = vi.fn(async () => streamResponse([
      { content: "A" }, { content: "B" }, { done: true },
    ]));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(h.onChunk.mock.calls.map((c) => c[0]).join("")).toBe("AB");
    expect(h.onDone).toHaveBeenCalledTimes(1);
    expect(h.onError).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("订阅续看带 client_id / cursor / 系统，且豁免普通超时并透传 signal", async () => {
    const fetchMock = vi.fn(async () => streamResponse([{ done: true }]));
    vi.stubGlobal("fetch", fetchMock);
    const ctrl = new AbortController();

    await connectStageRun({
      stage: "research", requirementId: "r1", subscribeOnly: true, cursor: 7,
      clientId: "tab-A", codebaseId: "cb1", signal: ctrl.signal,
      handlers: makeHandlers(),
    });

    const [url, init] = fetchMock.mock.calls[0] as any[];
    expect(String(url)).toContain("/stream?");
    expect(String(url)).toContain("client_id=tab-A");
    expect(String(url)).toContain("cursor=7");
    expect(String(url)).toContain("codebase_id=cb1");
    expect(init.forgeTimeoutMs).toBe(0);
    expect(init.signal).toBe(ctrl.signal);
  });

  it("启动运行遇到 409 → 自动改订阅续看（cursor=0），不报错", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 409, body: null } as unknown as Response)
      .mockResolvedValueOnce(streamResponse([{ content: "补发" }, { done: true }]));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1][0])).toContain("/stream?");
    expect(String(fetchMock.mock.calls[1][0])).toContain("cursor=0");
    expect(h.onError).not.toHaveBeenCalled();
    expect(h.onDone).toHaveBeenCalledTimes(1);
  });

  it("非终态断开且后端已不在运行 → 探测一次即停，不无限重连", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(streamResponse([{ content: "A" }]))
      .mockResolvedValueOnce({
        ok: true, status: 200, json: async () => ({ running: false }),
      } as unknown as Response);
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1][0])).toContain("/status?");
    expect(h.onError).not.toHaveBeenCalled();
  });

  it("流中途被 signal 取消 → 静默结束，不报运行失败、不续订", async () => {
    const ctrl = new AbortController();
    let entered!: () => void;
    const reading = new Promise<void>((r) => { entered = r; });
    const fetchMock = vi.fn(async () => ({
      ok: true, status: 200,
      body: {
        getReader: () => ({
          read: () => {
            entered();
            return new Promise((_resolve, reject) => {
              ctrl.signal.addEventListener("abort", () => {
                const e = new Error("aborted");
                e.name = "AbortError";
                reject(e);
              });
            });
          },
          releaseLock: () => {},
        }),
      },
    } as unknown as Response));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    const pending = connectStageRun({
      stage: "research", requirementId: "r1", signal: ctrl.signal, handlers: h,
    });
    await reading;
    ctrl.abort();
    await pending;

    expect(h.onError).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  // 回归：订阅续看曾从不传 cursor（默认 0），服务端把缓冲全量补发导致正文翻倍。
  it("每个事件回传 onCursor，并把 seq 透传给正文/思考 handler", async () => {
    const fetchMock = vi.fn(async () => streamResponse([
      { content: "A" }, { type: "thought", text: "T" }, { content: "B" }, { done: true },
    ]));
    vi.stubGlobal("fetch", fetchMock);
    const onCursor = vi.fn();
    const h = makeHandlers();
    const onThought = vi.fn();

    await connectStageRun({
      stage: "research", requirementId: "r1", onCursor,
      handlers: { ...h, onThought },
    });

    expect(onCursor.mock.calls.map((c) => c[0])).toEqual([1, 2, 3, 4]);
    expect(h.onChunk.mock.calls.map((c) => c[1])).toEqual([1, 3]);
    expect(onThought.mock.calls.map((c) => c[1])).toEqual([2]);
  });

  it("启动撞上 409 时尊重调用方已缓存的 cursor，不强制从 0 全量补发", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 409, body: null } as unknown as Response)
      .mockResolvedValueOnce(streamResponse([{ content: "新事件" }, { done: true }]));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", cursor: 12, handlers: h });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1][0])).toContain("cursor=12");
    expect(h.onChunk.mock.calls.map((c) => c[0]).join("")).toBe("新事件");
  });

  // 回归：两类 409 曾被视为同一件事（一律「改订阅续看」）。跨用户 / 跨节点占用时
  // 本机根本没有会话，去订阅只会 404 静默 —— 表现为「点了运行什么也没发生」。
  it("409 = 需求被占用 → 上报 onLocked 并停手，绝不去订阅本机不存在的会话", async () => {
    const body = {
      detail: {
        code: "requirement_locked",
        message: "该需求正在执行：张三 于 2026-11-19 14:00:00 发起「product_design」，当前在 MacBook-A。",
        holder: { requirement_id: "r1", holder_task_id: "t1", holder_user: "u1", status: "active" },
      },
    };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 409, json: async () => body } as unknown as Response);
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();
    const onLocked = vi.fn();

    await connectStageRun({
      stage: "product_design", requirementId: "r1", handlers: { ...h, onLocked },
    });

    expect(onLocked).toHaveBeenCalledTimes(1);
    expect(onLocked.mock.calls[0][0].message).toContain("张三");
    expect(onLocked.mock.calls[0][0].holder.holder_user).toBe("u1");
    // 只有那一次 POST：没有再发 GET /stream，也没有把它当运行失败
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(h.onError).not.toHaveBeenCalled();
  });

  it("409 = 本机同阶段已在跑（code=stage_running）→ 仍改走订阅续看", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({
        ok: false, status: 409,
        json: async () => ({ detail: { code: "stage_running", message: "正在运行中" } }),
      } as unknown as Response)
      .mockResolvedValueOnce(streamResponse([{ content: "补发" }, { done: true }]));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();
    const onLocked = vi.fn();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: { ...h, onLocked } });

    expect(onLocked).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1][0])).toContain("/stream?");
  });

  it("断线重连从已消费 cursor 续订，不把上一段正文重复派发", async () => {    const fetchMock = vi.fn()
      .mockResolvedValueOnce(streamResponse([{ content: "A" }, { content: "B" }]))
      .mockResolvedValueOnce({
        ok: true, status: 200, json: async () => ({ running: true }),
      } as unknown as Response)
      .mockResolvedValueOnce(streamResponse([{ content: "C" }, { done: true }]));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(String(fetchMock.mock.calls[2][0])).toContain("cursor=2");
    expect(h.onChunk.mock.calls.map((c) => c[0]).join("")).toBe("ABC");
  });
});
