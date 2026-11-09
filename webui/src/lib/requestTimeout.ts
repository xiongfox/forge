// 请求超时 / 取消原语（A6：请求与 SSE 无超时无取消）。
//
// 刻意不依赖 `AbortSignal.timeout()` / `AbortSignal.any()`：jsdom 与部分旧浏览器不提供，
// 单测也需要可控的假定时器。这里用 AbortController + setTimeout 把「外部取消信号」与
// 「超时」合成一个 signal，并在请求结束后显式 cleanup（避免定时器泄漏）。

/** 普通 /api 请求的默认超时。SSE 长流由调用方显式豁免。 */
export const DEFAULT_API_TIMEOUT_MS = 60_000;

/**
 * 请求 init 扩展：``forgeTimeoutMs`` 由全局 fetch 拦截器消费，不会发给浏览器/后端
 * （拦截器会先把它剔除）。设为 0 表示不超时，用于 SSE / 采纳修复等长流。
 */
export interface ForgeRequestInit extends RequestInit {
  forgeTimeoutMs?: number;
}

export interface RequestTimeout {
  /** 传给 fetch 的合成信号 */
  signal: AbortSignal;
  /** 是否由超时（而非外部 signal）触发中止 —— 用于区分错误文案 */
  timedOut: () => boolean;
  /** 释放定时器与外部监听器；请求结束（成功 / 失败 / 取消）后必须调用 */
  cleanup: () => void;
}

/**
 * 合成 signal：外部 signal 或定时器任一触发即 abort。
 * @param external 调用方传入的 AbortSignal（例如组件卸载 / 切需求时取消 SSE 流）
 * @param timeoutMs <= 0 表示不设超时（长连接场景）
 */
export function withRequestTimeout(
  external?: AbortSignal | null,
  timeoutMs: number = DEFAULT_API_TIMEOUT_MS
): RequestTimeout {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let didTimeout = false;
  let cleaned = false;

  const onExternalAbort = () => {
    if (!controller.signal.aborted) controller.abort();
  };

  if (external) {
    if (external.aborted) controller.abort();
    else external.addEventListener("abort", onExternalAbort, { once: true });
  }

  if (timeoutMs > 0 && !controller.signal.aborted) {
    timer = setTimeout(() => {
      didTimeout = true;
      controller.abort();
    }, timeoutMs);
  }

  return {
    signal: controller.signal,
    // 外部主动取消优先于超时：二者同时发生时按「用户取消」语义处理
    timedOut: () => didTimeout && !external?.aborted,
    cleanup: () => {
      if (cleaned) return;
      cleaned = true;
      if (timer !== undefined) clearTimeout(timer);
      if (external) external.removeEventListener("abort", onExternalAbort);
    },
  };
}

/** fetch 被 abort 时抛出的错误在各运行时（DOMException / Error）形态不一，按 name 统一判定。 */
export function isAbortError(e: unknown): boolean {
  if (!e || typeof e !== "object" || !("name" in e)) return false;
  const name = (e as { name?: unknown }).name;
  return name === "AbortError" || name === "TimeoutError";
}

/** 带明确文案与可判定 name 的超时错误，供上层 toast 展示而非「Failed to fetch」。 */
export class ApiTimeoutError extends Error {
  readonly timeoutMs: number;
  readonly url: string;
  constructor(url: string, timeoutMs: number) {
    super(`请求超时（${Math.round(timeoutMs / 1000)}s）：${url}`);
    this.name = "TimeoutError";
    this.timeoutMs = timeoutMs;
    this.url = url;
  }
}
