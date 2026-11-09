import { useCallback, useRef, useState } from "react";
import { api, type ProviderInfo, type RequirementSummary } from "../lib/api";

/**
 * 过滤「可用模型名」：LLM 配置（providers.yaml）里各供应商的 models 清单本身就是裸模型名
 * （如 chat、qwen3:14b），按「供应商 → 模型清单」的关系驱动下拉。这里只保留不含 "/" 的项，
 * 作为兜底（防止配置里误混入 LiteLLM 路由别名 `<供应商key>/<模型>` 这类噪声）。正常配置下
 * 此过滤为 no-op。
 */
export function filterUsableModels(models: string[] | undefined): string[] {
  return (models || []).filter((m) => typeof m === "string" && !m.includes("/"));
}

/**
 * useProviders：从 App 上帝组件中抽出的「LLM 供应商 / 模型 / 需求侧栏摘要」hook（P1-4）。
 *
 * 负责：供应商与模型清单、全局默认供应商/模型、各供应商模型清单（modelsByProvider）、
 * 需求侧栏摘要（summaries），以及初始化拉取 refreshMeta 与切换供应商 onProviderChange。
 * provider 通过 ref 读取（避免把 provider 放进 effect 依赖导致反复重建）。
 * 抽出后 App 不再持有供应商/模型相关状态与刷新逻辑。
 */
export interface ProvidersDeps {
  push: (m: string, k?: "ok" | "err" | "info") => void;
}

export function useProviders(deps: ProvidersDeps) {
  const { push } = deps;

  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [defaultProvider, setDefaultProvider] = useState("");
  const [provider, setProvider] = useState("");
  const [model, setModel] = useState("");
  const [models, setModels] = useState<string[]>([]);
  // 各供应商模型清单（初始化时一次拉全，供每阶段下拉用）
  const [modelsByProvider, setModelsByProvider] = useState<Record<string, string[]>>({});
  const [summaries, setSummaries] = useState<RequirementSummary[]>([]);

  // provider 通过 ref 读取，避免把 provider 放进依赖导致 effect 反复重建
  // （依赖链: setState → render → 重建 → 再请求）
  const providerRef = useRef(provider);
  providerRef.current = provider;

  // 初始化：供应商 + 需求摘要（列表在 useRequirements 中单独拉取）。
  // 两个数据源刻意解耦（各自 try/catch）：任一失败只影响自身，绝不拖垮另一侧——
  // 例如 LiteLLM 代理异常导致供应商接口超时/报错时，页面已有需求摘要仍照常展示。
  const refreshMeta = useCallback(async (): Promise<Record<string, string[]>> => {
    // 侧栏需求摘要：失败仅提示，不影响供应商/模型
    try {
      setSummaries(await api.requirementsSummary());
    } catch (e) {
      push("加载需求摘要失败：" + (e as Error).message, "err");
    }
    // 供应商 + 各供应商模型清单：listProviders 失败时模型清单无来源，一并提示
    try {
      const prov = await api.listProviders();
      setProviders(prov.providers);
      setDefaultProvider(prov.default_provider);
      // 关键：各供应商模型清单直接取自 providers.yaml 的「供应商 → 模型清单」关系
      // （list_providers 已按供应商返回其 models 字段），作为下拉的唯一事实来源。
      // 不再调用 api.listModels：它会去查 LiteLLM 全局 /v1/models，把其它供应商的别名
      // 一并捞进来，导致每个下拉都变成「全目录」，厂商筛选形同虚设（执行器下拉混进
      // ollama/*、lan_gateway/* 正是此因）。配置本身就是 per-provider 的权威关系。
      const msMap: Record<string, string[]> = {};
      for (const p of prov.providers) {
        msMap[p.name] = filterUsableModels(p.models?.length ? p.models : [p.default_model]);
      }
      setModelsByProvider(msMap);
      if (!providerRef.current) {
        setProvider(prov.default_provider);
        const p = prov.providers.find((x) => x.name === prov.default_provider);
        if (p) { setModel(p.default_model); setModels(p.models || [p.default_model]); }
      }
      return msMap;
    } catch (e) {
      push("加载供应商配置失败：" + (e as Error).message + "（模型切换暂不可用，页面数据不受影响）", "err");
      return {};
    }
  }, [push]);

  // 切换供应商 → 模型清单取自本供应商在 LLM 配置中的 models（modelsByProvider 已是配置驱动）。
  // 状态尚未刷新时退化为直接读 providers 配置，保证下拉永远对齐「供应商 → 模型清单」关系。
  const onProviderChange = (name: string) => {
    setProvider(name);
    const ms =
      modelsByProvider[name] ??
      filterUsableModels((providers.find((x) => x.name === name)?.models) || []);
    setModels(ms);
    const p = providers.find((x) => x.name === name);
    setModel(p?.default_model || ms[0] || "");
  };

  return {
    providers, setProviders,
    defaultProvider, setDefaultProvider,
    provider, setProvider,
    model, setModel,
    models, setModels,
    modelsByProvider, setModelsByProvider,
    summaries, setSummaries,
    refreshMeta,
    onProviderChange,
  };
}
