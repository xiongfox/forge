// 认证令牌管理 + 全局 fetch 拦截 + 请求助手（由 api.ts 机械拆分而来，内容零改写）。

import {
  withRequestTimeout, isAbortError, ApiTimeoutError, DEFAULT_API_TIMEOUT_MS,
  type ForgeRequestInit,
} from "../requestTimeout";

// ============ 认证：令牌管理 + 全局请求拦截 ============
// 登录后后端下发 Bearer 令牌，存于 localStorage；所有 /api 请求自动带 Authorization，
// 并在收到 401 时回调未授权处理器（由 App 设置为跳转登录页）。
let _token: string | null =
  typeof localStorage !== "undefined" ? localStorage.getItem("forge_token") : null;

export function getToken(): string | null {
  return _token;
}

export function setToken(t: string | null): void {
  _token = t;
  if (typeof localStorage !== "undefined") {
    if (t) localStorage.setItem("forge_token", t);
    else localStorage.removeItem("forge_token");
  }
}

let _unauthorizedHandler: () => void = () => {};
export function setUnauthorizedHandler(fn: () => void): void {
  _unauthorizedHandler = fn;
}

// 幂等保护：HMR / 测试重复求值本模块时，不要把「已打补丁的 fetch」再当成原始 fetch，
// 否则会出现双重 Authorization 与双重超时定时器。
const _ORIG_FETCH_KEY = Symbol.for("forge.origFetch");
const _origFetch: typeof fetch =
  (window as any)[_ORIG_FETCH_KEY] ||
  ((window as any)[_ORIG_FETCH_KEY] = window.fetch.bind(window));

window.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
  const url =
    typeof input === "string"
      ? input
      : input instanceof URL
        ? input.href
        : (input as Request).url;
  const isApi = url.startsWith("/api");
  // 剔除内部字段，避免把非标准 init 属性透传给底层 fetch
  const { forgeTimeoutMs, ...rest } = init as ForgeRequestInit;
  let patched: RequestInit = rest;
  if (isApi) {
    const headers = (rest.headers || {}) as Record<string, string>;
    patched = { ...rest, headers: { ...headers, Authorization: `Bearer ${_token ?? ""}` } };
  }
  // A6：普通请求默认 60s 有界；SSE / 采纳修复等长流显式传 forgeTimeoutMs=0 豁免。
  // 合成信号同时尊重调用方传入的 signal（切需求 / 卸载时取消连接）。
  const timeoutMs = forgeTimeoutMs === undefined ? DEFAULT_API_TIMEOUT_MS : forgeTimeoutMs;
  const gate = isApi && timeoutMs > 0
    ? withRequestTimeout(patched.signal ?? null, timeoutMs)
    : null;
  if (gate) patched = { ...patched, signal: gate.signal };
  try {
    const res = await _origFetch(input as any, patched as any);
    if (res.status === 401 && isApi) {
      _unauthorizedHandler();
    }
    return res;
  } catch (e) {
    // 超时给出可诊断文案；外部主动取消（AbortController）保持 AbortError 原样上抛
    if (gate?.timedOut() && isAbortError(e)) {
      throw new ApiTimeoutError(url, timeoutMs);
    }
    throw e;
  } finally {
    gate?.cleanup();
  }
};

export async function jget(url: string, timeoutMs?: number) {
  // 少数 GET 会触发后端 LLM / 本地代码扫描，允许显著放宽超时而不退回「无限等待」
  const init = timeoutMs === undefined
    ? undefined
    : ({ forgeTimeoutMs: timeoutMs } as ForgeRequestInit);
  const r = await fetch(url, init);
  if (!r.ok) throw new Error(await errDetail(r, `GET ${url} -> ${r.status}`));
  return r.json();
}

/** 写请求通用封装（需求级管道定制用）：统一 JSON 头与错误文案提取。 */
export async function jreq(method: string, url: string, body?: unknown) {
  const r = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!r.ok) throw new Error(await errDetail(r, `${method} ${url} -> ${r.status}`));
  return r.json();
}

/** 需求级管道配置中的一个生效阶段（顺序 / 启停 / 自定义阶段共用）。 */

// 从错误响应中提取服务端 detail（FastAPI 的 {"detail": "..."}），让 401/403/404
// 等场景把明确原因透给用户（如「无权访问该需求：你不在该需求的协作人员中」）。
// 从错误响应中提取服务端 detail（FastAPI 的 {"detail": "..."}），让 401/403/404
// 等场景把明确原因透给用户（如「无权访问该需求：你不在该需求的协作人员中」）。
export async function errDetail(r: Response, fallback: string): Promise<string> {
  try {
    const d = await r.json();
    if (d && typeof d.detail === "string" && d.detail) return d.detail;
    // 结构化 detail（如构建副本无法快进 ff_failed 的 {message, blocked_by, details}）：
    // 透出其 message，否则界面只能显示「POST … -> 409」，用户看不出该怎么处理。
    if (d && d.detail && typeof d.detail === "object"
        && typeof (d.detail as { message?: unknown }).message === "string") {
      return (d.detail as { message: string }).message;
    }
  } catch {
    /* 非 JSON 响应用兜底文案 */
  }
  return fallback;
}
