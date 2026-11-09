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
});
