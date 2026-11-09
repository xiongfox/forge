// A6：请求超时 / 取消原语。用手写组合而非 AbortSignal.timeout / any，保证 jsdom 可用，
// 也让「请求结束后必须 cleanup」这条契约可被假定时器精确验证。
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  withRequestTimeout, isAbortError, ApiTimeoutError, DEFAULT_API_TIMEOUT_MS,
} from "./requestTimeout";

describe("withRequestTimeout", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("到达超时阈值后 abort，且 timedOut() 为 true", () => {
    const gate = withRequestTimeout(null, 1_000);
    expect(gate.signal.aborted).toBe(false);
    vi.advanceTimersByTime(999);
    expect(gate.signal.aborted).toBe(false);
    vi.advanceTimersByTime(1);
    expect(gate.signal.aborted).toBe(true);
    expect(gate.timedOut()).toBe(true);
    gate.cleanup();
  });

  it("timeoutMs=0 表示长流豁免，不设任何定时器", () => {
    const gate = withRequestTimeout(null, 0);
    vi.advanceTimersByTime(DEFAULT_API_TIMEOUT_MS * 10);
    expect(gate.signal.aborted).toBe(false);
    expect(gate.timedOut()).toBe(false);
    gate.cleanup();
  });

  it("外部 signal 取消会传导，且不误判成超时", () => {
    const external = new AbortController();
    const gate = withRequestTimeout(external.signal, 1_000);
    external.abort();
    expect(gate.signal.aborted).toBe(true);
    expect(gate.timedOut()).toBe(false);
    vi.advanceTimersByTime(5_000);
    expect(gate.timedOut()).toBe(false);
    gate.cleanup();
  });

  it("cleanup 后定时器不再触发，避免请求成功后误 abort", () => {
    const gate = withRequestTimeout(null, 1_000);
    gate.cleanup();
    vi.advanceTimersByTime(5_000);
    expect(gate.signal.aborted).toBe(false);
  });

  it("传入已 abort 的 signal 立即得到 aborted 结果且不设定时器", () => {
    const external = new AbortController();
    external.abort();
    const gate = withRequestTimeout(external.signal, 1_000);
    expect(gate.signal.aborted).toBe(true);
    vi.advanceTimersByTime(5_000);
    expect(gate.timedOut()).toBe(false);
    gate.cleanup();
  });
});

describe("错误判定与文案", () => {
  it("isAbortError 覆盖 Error 与 DOMException 形态", () => {
    const abort = new Error("aborted");
    abort.name = "AbortError";
    expect(isAbortError(abort)).toBe(true);
    expect(isAbortError({ name: "TimeoutError" })).toBe(true);
    expect(isAbortError(new Error("boom"))).toBe(false);
    expect(isAbortError(null)).toBe(false);
  });

  it("ApiTimeoutError 带可展示文案与可判定 name", () => {
    const err = new ApiTimeoutError("/api/stages", 60_000);
    expect(err.name).toBe("TimeoutError");
    expect(err.timeoutMs).toBe(60_000);
    expect(err.message).toContain("60s");
    expect(err.message).toContain("/api/stages");
  });
});
