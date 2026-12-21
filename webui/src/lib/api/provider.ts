// 供应商 / 执行器 / 模型 / LiteLLM（由 api.ts 机械拆分而来，方法体零改写）。

import type { ForgeRequestInit } from "../requestTimeout";
import { errDetail, jget } from "./http";
import type {
  ExecutorInfo,
  ExecutorModels,
  ProviderDetail,
  ProviderInfo,
  ProviderProbeResult,
} from "./types";

export const providerApi = {
  listProviders: () =>
    jget("/api/providers").then((d) => ({
      default_provider: d.default_provider as string,
      providers: d.providers as ProviderInfo[],
    })),

  /**
   * 执行器清单。传 nodeId 时 installed 取自该节点心跳上报的能力，
   * 不传则是服务端本机探测——控制面 / 执行面分离部署下这两者不是同一台机器。
   */
  listExecutors: (nodeId?: string) =>
    jget(`/api/executors${nodeId ? `?node_id=${encodeURIComponent(nodeId)}` : ""}`).then((d) => ({
      executors: (d.executors || []) as ExecutorInfo[],
      default: (d.default || "claude") as string,
      selfLabel: (d.self_label || "自研（内置模型）") as string,
      capabilitySource: (d.capability_source || "server") as string,
      capabilitiesReported: (d.capabilities_reported ?? null) as boolean | null,
    })),

  listModels: (name: string) =>
    jget(`/api/providers/${name}/models`).then((d) => d.models as string[]),

  /**
   * 某执行器的内建模型清单。`refresh` 绕过后端进程内缓存（换账号登录 / 改自定义模型后用）。
   * 后端探测失败时返回空清单 + error/hint，不会抛 500。
   */
  listExecutorModels: (cli: string, refresh = false) =>
    jget(`/api/executors/${encodeURIComponent(cli)}/models${refresh ? "?refresh=true" : ""}`)
      .then((d) => d as ExecutorModels),

  // ---- 供应商配置维护（base_url / api_key / default_model）----
  getProvider: (name: string) =>
    jget(`/api/providers/${encodeURIComponent(name)}`).then((d) => d as ProviderDetail),

  saveProvider: async (name: string, patch: { api_key?: string; default_model?: string; provider_url?: string; label?: string; category?: string; models?: string[]; context_limit?: number; max_tokens?: number; max_output_tokens?: number }) => {
    const r = await fetch(`/api/providers/${encodeURIComponent(name)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `保存供应商配置失败 ${r.status}`);
    return r.json();
  },

  // 新增供应商（写回 providers.yaml 并热生效；执行器后端不走此接口）
  addProvider: async (spec: {
    name: string;
    label?: string;
    category?: string;   // lan / cloud
    type?: string;
    provider_url?: string;
    api_key?: string;
    default_model: string;
    models?: string[];
    context_limit?: number;
    max_tokens?: number;
  }) => {
    const r = await fetch("/api/providers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(spec),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `新增供应商失败 ${r.status}`);
    return r.json();
  },

  // 删除供应商（不允许删当前默认供应商；写回 providers.yaml 并热生效）
  deleteProvider: async (name: string) => {
    const r = await fetch(`/api/providers/${encodeURIComponent(name)}`, {
      method: "DELETE",
    });
    if (!r.ok) throw new Error((await r.json()).detail || `删除供应商失败 ${r.status}`);
    return r.json();
  },

  /**
   * 手工探测某供应商的上游网关是否就绪（LLM 配置页「探测网关」按钮）。
   * 后端带该供应商密钥打最小 chat 请求，回报状态/延迟/原因，不回显密钥。
   * 探测本身有 8s 超时，这里给 12s 上限留出网络与序列化余量。
   */
  probeProvider: async (name: string): Promise<ProviderProbeResult> => {
    const r = await fetch(`/api/providers/${encodeURIComponent(name)}/probe`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
      forgeTimeoutMs: 12_000,
    } as ForgeRequestInit);
    if (!r.ok) throw new Error(await errDetail(r, `探测上游网关失败 ${r.status}`));
    return r.json();
  },

  // ---- LiteLLM 代理配置（litellm_config.yaml）----
  // 模型路由表 model_list 在前端以「展平条目」形态展示（只读，不含编辑）：
  //   { model_name, model, api_base, api_key, drop_params }
  // 其中 api_key 仅供只读展示（脱敏后）。路由已改为「请求级动态」——forge 按
  // 供应商+模型从 providers.yaml 取 api_base/api_key 随请求交给代理转发，本表
  // 仅服务执行器(Claude CLI)路径与回落场景，无需人工维护。
  getLitellmConfig: () =>
    jget("/api/litellm-config").then((d) => d as {
      raw: string;
      header: string;
      model_list: { model_name: string; model: string; api_base: string; api_key: string; drop_params: boolean }[];
    }),

  // 代理运行状态（在线探测 + 可用模型数 + 静态别名数）
  getLitellmStatus: () =>
    jget("/api/litellm-status").then((d) => d as {
      proxy_url: string;
      online: boolean;
      models_count: number;
      static_routes: number;
      error: string;
    }),

  // 注：litellm_config.yaml 不再提供页面保存入口（路由改为请求级动态，无需人工维护）；
  // 后端 PUT /api/litellm-config 保留作高级 API（脚本 / 排障时可直接调用）。
};
