// A6：任务通道下的 SSE 连接生命周期。用可控的假流替代真实网络，验证
// 「建任务 → 订阅 → 断线续看 / 取消静默结束 / 两类 409 分流 / client_id 与豁免超时」。
//
// 契约（见 sse.ts 顶部）：POST /api/agent/tasks 建任务（只登记意图，不执行）→
// GET /api/agent/tasks/active 找该 (需求,阶段,系统) 的活跃任务 →
// GET /api/agent/tasks/{id}/stream?after_seq=N 按 seq 补发 →
// GET /api/agent/tasks/{id} 探测任务是否仍在跑（决定是否续订）。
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

function jsonRes(data: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => data } as unknown as Response;
}

function makeHandlers() {
  return {
    onChunk: vi.fn(), onDone: vi.fn(), onError: vi.fn(), onBlocked: vi.fn(),
  } satisfies RunHandlers;
}

/** 按任务通道的四类请求分发；未预期的请求直接抛错，避免测试假通过。 */
function taskFetch(opts: {
  taskId?: string;
  create?: () => Response;
  active?: () => Response;
  stream?: (callNo: number) => unknown[];
  status?: () => Response;
} = {}) {
  const taskId = opts.taskId || "t1";
  let streamCalls = 0;
  const mock = vi.fn(async (url: string, init?: any) => {
    const u = String(url);
    if (u === "/api/agent/tasks" && init?.method === "POST") {
      return opts.create ? opts.create() : jsonRes({ task_id: taskId, deduplicated: false });
    }
    if (u.startsWith("/api/agent/tasks/active")) {
      return opts.active ? opts.active() : jsonRes({ task_id: taskId });
    }
    if (u.includes("/stream?")) {
      const events = opts.stream ? opts.stream(streamCalls) : [{ done: true }];
      streamCalls += 1;
      return streamResponse(events);
    }
    if (/\/api\/agent\/tasks\/[^/?]+$/.test(u)) {
      return opts.status ? opts.status() : jsonRes({ status: "done" });
    }
    throw new Error(`未预期的 fetch：${init?.method || "GET"} ${u}`);
  });
  return mock;
}

/** 取某一类请求的 URL / init，便于精确断言，不受其它探测请求干扰。 */
function findCall(mock: ReturnType<typeof taskFetch>, match: (u: string) => boolean): [string, any] {
  const hit = mock.mock.calls.find(([u]: any[]) => match(String(u)));
  if (!hit) throw new Error(`没有匹配的请求：${mock.mock.calls.map((c: any[]) => c[0]).join(", ")}`);
  return [String(hit[0]), hit[1]];
}

describe("connectStageRun · SSE 生命周期（A6）", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("消费正文直到 done，只建立一条流连接", async () => {
    const fetchMock = taskFetch({
      stream: () => [{ content: "A" }, { content: "B" }, { done: true }],
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(h.onChunk.mock.calls.map((c) => c[0]).join("")).toBe("AB");
    expect(h.onDone).toHaveBeenCalledTimes(1);
    expect(h.onError).not.toHaveBeenCalled();
    // 建任务 1 次 + 订阅流 1 次；只有一条流，没有重复建任务或重复订阅
    expect(fetchMock.mock.calls.filter(([u]: any[]) => String(u).includes("/stream?")).length).toBe(1);
    expect(fetchMock.mock.calls.filter(([u, i]: any[]) => String(u) === "/api/agent/tasks" && i?.method === "POST").length).toBe(1);
  });

  // onOpen 的用途：上层据此区分「流真的跑过」与「什么都没连上就返回」。
  // 后者（探测不到活跃任务 / 404）是稳态，不能触发收尾刷新——否则刷新会改掉
  // 上层的依赖，形成自激刷新环（真实现象：整页持续闪烁）。
  it("连上事件流 → onOpen 恰好回调一次", async () => {
    const fetchMock = taskFetch({ stream: () => [{ content: "A" }, { done: true }] });
    vi.stubGlobal("fetch", fetchMock);
    const onOpen = vi.fn();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: makeHandlers(), onOpen });

    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it("订阅续看找不到活跃任务 → 直接返回，且不回调 onOpen", async () => {
    const fetchMock = taskFetch({ active: () => jsonRes({ detail: "没有" }, 404) });
    vi.stubGlobal("fetch", fetchMock);
    const onOpen = vi.fn();
    const h = makeHandlers();

    await connectStageRun({
      stage: "research", requirementId: "r1", subscribeOnly: true,
      handlers: h, onOpen,
    });

    expect(onOpen).not.toHaveBeenCalled();
    expect(h.onError).not.toHaveBeenCalled();
    // 没有活跃任务时连流都不该提出去
    expect(fetchMock.mock.calls.filter(([u]: any[]) => String(u).includes("/stream?")).length).toBe(0);
  });

  it("订阅续看带 client_id / after_seq，且豁免普通超时并透传 signal", async () => {    const fetchMock = taskFetch();
    vi.stubGlobal("fetch", fetchMock);
    const ctrl = new AbortController();

    await connectStageRun({
      stage: "research", requirementId: "r1", subscribeOnly: true, taskId: "t1",
      cursor: 7, clientId: "tab-A", signal: ctrl.signal,
      handlers: makeHandlers(),
    });

    const [url, init] = findCall(fetchMock, (u) => u.includes("/stream?"));
    expect(url).toContain("/api/agent/tasks/t1/stream?");
    expect(url).toContain("client_id=tab-A");
    expect(url).toContain("after_seq=7");
    expect(url).not.toContain("cursor=");   // 新契约用 after_seq，不再叫 cursor
    expect(init.forgeTimeoutMs).toBe(0);
    expect(init.signal).toBe(ctrl.signal);
  });

  it("启动运行遇到 409 → 按 active 找到任务后订阅续看，不报错", async () => {
    const fetchMock = taskFetch({
      create: () => jsonRes({}, 409),        // 非 requirement_locked 的 409 = 已有在跑
      stream: () => [{ content: "补发" }, { done: true }],
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(findCall(fetchMock, (u) => u.includes("/stream?"))[0]).toContain("after_seq=0");
    expect(h.onError).not.toHaveBeenCalled();
    expect(h.onDone).toHaveBeenCalledTimes(1);
  });

  it("非终态断开且任务已不在运行 → 探测一次即停，不无限重连", async () => {
    const fetchMock = taskFetch({
      stream: () => [{ content: "A" }],      // 无终态：触发续订判定
      status: () => jsonRes({ status: "done" }),   // 任务已结束 → probeRunning=false
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    expect(findCall(fetchMock, (u) => /\/api\/agent\/tasks\/[^/?]+$/.test(u) && !u.includes("active"))[0])
      .toBe("/api/agent/tasks/t1");
    // 只有第二次订阅判定用了一次状态探测，没有继续订阅
    expect(fetchMock.mock.calls.filter(([u]: any[]) => String(u).includes("/stream?")).length).toBe(1);
    expect(h.onError).not.toHaveBeenCalled();
  });

  it("流中途被 signal 取消 → 静默结束，不报运行失败、不续订", async () => {
    const ctrl = new AbortController();
    let entered!: () => void;
    const reading = new Promise<void>((r) => { entered = r; });
    const hangingBody = {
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
    } as unknown as ReadableStream<Uint8Array>;
    const fetchMock = vi.fn(async (url: string, init?: any) => {
      const u = String(url);
      if (u === "/api/agent/tasks" && init?.method === "POST") return jsonRes({ task_id: "t1", deduplicated: false });
      if (u.includes("/stream?")) return { ok: true, status: 200, body: hangingBody } as unknown as Response;
      throw new Error(`未预期的 fetch：${u}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    const pending = connectStageRun({
      stage: "research", requirementId: "r1", signal: ctrl.signal, handlers: h,
    });
    await reading;
    ctrl.abort();
    await pending;

    expect(h.onError).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(2);   // 建任务 + 订阅，取消后不探测、不续订
  });

  // 回归：续看曾不传 after_seq（默认 0），服务端把缓冲全量补发导致正文翻倍。
  it("每个事件回传 onCursor，并把 seq 透传给正文/思考 handler", async () => {
    const fetchMock = taskFetch({
      stream: () => [
        { content: "A" }, { type: "thought", text: "T" }, { content: "B" }, { done: true },
      ],
    });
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
    const fetchMock = taskFetch({
      create: () => jsonRes({}, 409),
      stream: () => [{ content: "新事件" }, { done: true }],
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", cursor: 12, handlers: h });

    expect(findCall(fetchMock, (u) => u.includes("/stream?"))[0]).toContain("after_seq=12");
    expect(h.onChunk.mock.calls.map((c) => c[0]).join("")).toBe("新事件");
  });

  // 回归：两类 409 曾被视为同一件事。跨用户 / 跨节点占用时本机根本没有任务，
  // 去订阅只会 404 静默 —— 表现为「点了运行什么也没发生」。
  it("409 = 需求被占用 → 上报 onLocked 并停手，绝不去订阅本机不存在的任务", async () => {
    const body = {
      detail: {
        code: "requirement_locked",
        message: "该需求正在执行：张三 于 2026-11-19 14:00:00 发起「product_design」，当前在 MacBook-A。",
        holder: { requirement_id: "r1", holder_task_id: "t1", holder_user: "u1", status: "active" },
      },
    };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonRes(body, 409));
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();
    const onLocked = vi.fn();

    await connectStageRun({
      stage: "product_design", requirementId: "r1", handlers: { ...h, onLocked },
    });

    expect(onLocked).toHaveBeenCalledTimes(1);
    expect(onLocked.mock.calls[0][0].message).toContain("张三");
    expect(onLocked.mock.calls[0][0].holder.holder_user).toBe("u1");
    // 只有那一次 POST：没有再发 active 探测、也没有 GET /stream，更没当运行失败
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(h.onError).not.toHaveBeenCalled();
  });

  it("409 = 本机同阶段已在跑（code=stage_running）→ 仍按 active 订阅续看", async () => {
    const fetchMock = taskFetch({
      create: () => jsonRes({ detail: { code: "stage_running", message: "正在运行中" } }, 409),
      stream: () => [{ content: "补发" }, { done: true }],
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();
    const onLocked = vi.fn();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: { ...h, onLocked } });

    expect(onLocked).not.toHaveBeenCalled();
    expect(findCall(fetchMock, (u) => u.includes("/stream?"))[0]).toContain("/api/agent/tasks/t1/stream?");
  });

  it("断线重连从已消费 after_seq 续订，不把上一段正文重复派发", async () => {
    const fetchMock = taskFetch({
      stream: (n) => n === 0 ? [{ content: "A" }, { content: "B" }] : [{ content: "C" }, { done: true }],
      status: () => jsonRes({ status: "running" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const h = makeHandlers();

    await connectStageRun({ stage: "research", requirementId: "r1", handlers: h });

    const streamUrls = fetchMock.mock.calls
      .map(([u]: any[]) => String(u)).filter((u) => u.includes("/stream?"));
    expect(streamUrls.length).toBe(2);
    expect(streamUrls[1]).toContain("after_seq=2");
    expect(h.onChunk.mock.calls.map((c) => c[0]).join("")).toBe("ABC");
  });

  it("build_sandbox_pending：派发到 onBuildSandboxPending 并视为终态（不当失败）", async () => {
    const fetchMock = taskFetch({
      stream: () => [{
        type: "build_sandbox_pending",
        message: "⛔ 构建副本待处理：上次构建的隔离副本中还有未合入的改动（支付系统）",
        pending: [{ codebase_id: "codebase:pay", name: "支付系统", dirty: true }],
      }],
    });
    vi.stubGlobal("fetch", fetchMock);
    const onBuildSandboxPending = vi.fn();
    const h = makeHandlers();

    await connectStageRun({
      stage: "build", requirementId: "r1",
      handlers: { ...h, onBuildSandboxPending },
    });

    expect(onBuildSandboxPending).toHaveBeenCalledTimes(1);
    expect(onBuildSandboxPending.mock.calls[0][0]).toContain("构建副本待处理");
    expect(onBuildSandboxPending.mock.calls[0][1]).toEqual([
      { codebase_id: "codebase:pay", name: "支付系统", dirty: true },
    ]);
    // 拦截即终态：不报运行失败、不再续订
    expect(h.onError).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.filter(([u]: any[]) => String(u).includes("/stream?")).length).toBe(1);
  });
});
