// A6：全局 fetch 拦截器的契约。api.ts 在**模块加载期**替换 window.fetch，
// 故这里用 resetModules + 动态 import，并在每个用例后恢复被 patch 的全局。
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { DEFAULT_API_TIMEOUT_MS, type ForgeRequestInit } from "./requestTimeout";

const ORIG_KEY = Symbol.for("forge.origFetch");

function makeResponse(status = 200): Response {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => ({}),
  } as unknown as Response;
}

describe("api.ts · 全局 fetch 拦截（超时 / 取消 / 认证）", () => {
  let originalFetch: typeof fetch;

  beforeEach(() => {
    vi.resetModules();
    originalFetch = window.fetch;
    delete (window as any)[ORIG_KEY];
    vi.stubGlobal("fetch", vi.fn(async () => makeResponse()));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.fetch = originalFetch;
    delete (window as any)[ORIG_KEY];
    vi.useRealTimers();
  });

  it("/api 请求注入 Authorization，非 /api 请求不注入", async () => {
    const orig = vi.fn(async () => makeResponse());
    vi.stubGlobal("fetch", orig);
    const mod = await import("./api");
    mod.setToken("tok-123");

    await window.fetch("/api/requirements");
    const init = orig.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer tok-123");

    await window.fetch("/other");
    expect((orig.mock.calls[1][1] as RequestInit | undefined)?.headers).toBeUndefined();
    mod.setToken(null);
  });

  it("普通 /api 请求超过阈值 → 抛 ApiTimeoutError，底层 fetch 拿到 signal", async () => {
    vi.useFakeTimers();
    const orig = vi.fn((_input: unknown, init: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener("abort", () => {
          const e = new Error("aborted");
          e.name = "AbortError";
          reject(e);
        });
      })
    );
    vi.stubGlobal("fetch", orig);
    await import("./api");

    // 立即挂 catch，避免假定时器推进期间出现 unhandled rejection。
    // 用错误特征而非 instanceof：resetModules 会让 api.ts 重新加载一份 requestTimeout，
    // 与本文件顶层的类不是同一实例。
    let caught: unknown;
    const pending = window.fetch("/api/slow").catch((e) => { caught = e; });
    await vi.advanceTimersByTimeAsync(DEFAULT_API_TIMEOUT_MS);
    await pending;
    expect(caught).toMatchObject({
      name: "TimeoutError",
      timeoutMs: DEFAULT_API_TIMEOUT_MS,
      url: "/api/slow",
    });
    expect(orig.mock.calls[0][1]).toHaveProperty("signal");
  });

  it("forgeTimeoutMs=0 的长流豁免超时，内部字段不透传且保留外部 signal", async () => {
    const orig = vi.fn(async () => makeResponse());
    vi.stubGlobal("fetch", orig);
    await import("./api");
    const ctrl = new AbortController();

    await window.fetch("/api/stage/run/research", {
      forgeTimeoutMs: 0,
      signal: ctrl.signal,
    } as ForgeRequestInit);

    const init = orig.mock.calls[0][1] as ForgeRequestInit;
    expect(init.forgeTimeoutMs).toBeUndefined();
    expect(init.signal).toBe(ctrl.signal);
  });

  it("401 仍触发未授权回调（超时改造不破坏既有认证链路）", async () => {
    const orig = vi.fn(async () => makeResponse(401));
    vi.stubGlobal("fetch", orig);
    const mod = await import("./api");
    const handler = vi.fn();
    mod.setUnauthorizedHandler(handler);

    await window.fetch("/api/requirements");
    expect(handler).toHaveBeenCalledTimes(1);
  });
});
