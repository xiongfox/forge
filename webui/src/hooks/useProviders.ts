import { useCallback, useRef, useState } from "react";
import {
  api,
  type ExecutorInfo,
  type ExecutorModels,
  type ProviderInfo,
  type RequirementSummary,
} from "../lib/api";
import { usePlane } from "../lib/plane";

/**
 * 过滤「可用模型名」：LLM 配置（providers.yaml）里各供应商的 models 清单本身就是裸模型名
 * （如 chat、qwen3:14b），按「供应商 → 模型清单」的关系驱动下拉。这里只保留不含 "/" 的项，
 * 作为兜底（防止配置里误混入 LiteLLM 路由别名 `<供应商key>/<模型>` 这类噪声）。正常配置下
 * 此过滤为 no-op。
 */
function filterUsableModels(models: string[] | undefined): string[] {
  return (models || []).filter((m) => typeof m === "string" && !m.includes("/"));
}

/**
 * useProviders：从 App 上帝组件中抽出的「LLM 供应商 / 模型 / 需求侧栏摘要」hook（P1-4）。
 *
 * 负责：供应商清单、全局默认供应商/模型、各供应商模型清单（modelsByProvider）、
 * 需求侧栏摘要（summaries），以及初始化拉取 refreshMeta。
 * provider 通过 ref 读取（避免把 provider 放进 effect 依赖导致反复重建）。
 * 抽出后 App 不再持有供应商/模型相关状态与刷新逻辑。
 *
 * 顶栏已无「全局默认供应商 / 模型」切换入口：全局默认值在 providers.yaml / LLM 配置里维护，
 * 换模型走各阶段卡片的逐阶段覆盖。因此这里不再维护顶栏专用的 models 清单与 onProviderChange；
 * modelsByProvider 仍供阶段卡片下拉使用，model 仍作为执行与卡片展示的全局回落值。
 */
export interface ProvidersDeps {
  push: (m: string, k?: "ok" | "err" | "info") => void;
}

export function useProviders(deps: ProvidersDeps) {
  const { push } = deps;
  // 控制面实例没有 providers.yaml / 本机 CLI，这些元数据端点会返回 501。
  // 不请求、不弹错：保留初值（空清单），运行入口在别处已停用。
  const { executionAvailable } = usePlane();

  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [defaultProvider, setDefaultProvider] = useState("");
  const [provider, setProvider] = useState("");
  const [model, setModel] = useState("");
  // 各供应商模型清单（初始化时一次拉全，供每阶段下拉用）
  const [modelsByProvider, setModelsByProvider] = useState<Record<string, string[]>>({});
  const [summaries, setSummaries] = useState<RequirementSummary[]>([]);
  // 外部 CLI 执行器清单（含本机安装探测）：执行方式 / 验收方式下拉的唯一数据源。
  // 原来前端写死 `self / claude` 两项，每加一个执行器都要改前端，且无法提示「未安装」。
  const [executors, setExecutors] = useState<ExecutorInfo[]>([]);
  const [selfLabel, setSelfLabel] = useState("自研（内置模型）");
  // 各执行器的**内建模型**清单（懒加载：选中某个 CLI 时才去探测，见 loadExecutorModels）。
  // 与 modelsByProvider 完全不同：那是 LiteLLM 供应商目录，这里是 CLI 自己的模型 ID。
  const [executorModels, setExecutorModels] = useState<Record<string, ExecutorModels>>({});
  const executorModelsRef = useRef<Record<string, ExecutorModels>>({});
  // 同一次探测可能被执行侧 + 验收侧两个下拉同时触发，用 in-flight 表合并成一次请求
  const executorModelsInflight = useRef<Record<string, Promise<ExecutorModels | null>>>({});
  // 每次探测的请求序号（按执行器）：慢的旧响应回来时不得覆盖较新的结果
  const executorModelsSeq = useRef<Record<string, number>>({});
  // executionAvailable 通过 ref 读取：loadExecutorModels 是空依赖 useCallback，
  // 若直接闭包捕获初始值，部署角色切换后会拿到过期判据
  const execAvailRef = useRef(executionAvailable);
  execAvailRef.current = executionAvailable;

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
    // 执行器清单：失败不影响主流程（下拉会退化成只有「自研」+ 当前值）
    if (executionAvailable) {
      try {
        const ex = await api.listExecutors();
        setExecutors(ex.executors);
        setSelfLabel(ex.selfLabel);
      } catch {
        setExecutors([]);
      }
    }
    // 供应商 + 各供应商模型清单：listProviders 失败时模型清单无来源，一并提示
    if (!executionAvailable) return {};
    try {
      const prov = await api.listProviders();
      setProviders(prov.providers);
      setDefaultProvider(prov.default_provider);
      // 关键：各供应商模型清单直接取自 providers.yaml 的「供应商 → 模型清单」关系
      // （list_providers 已按供应商返回其 models 字段），作为下拉的唯一事实来源。
      // 不再调用 api.listModels：它会去查 LiteLLM 全局 /v1/models，把其它供应商的别名
      // 一并捞进来，导致每个下拉都变成「全目录」，厂商筛选形同虚设（执行器下拉混进
      // ollama/* 等其它供应商别名被一并捞进下拉正是此因）。配置本身就是 per-provider 的权威关系。
      const msMap: Record<string, string[]> = {};
      for (const p of prov.providers) {
        msMap[p.name] = filterUsableModels(p.models?.length ? p.models : [p.default_model]);
      }
      setModelsByProvider(msMap);
      if (!providerRef.current) {
        setProvider(prov.default_provider);
        const p = prov.providers.find((x) => x.name === prov.default_provider);
        if (p) setModel(p.default_model);
      }
      return msMap;
    } catch (e) {
      push("加载供应商配置失败：" + (e as Error).message + "（模型切换暂不可用，页面数据不受影响）", "err");
      return {};
    }
  }, [push, executionAvailable]);

  /**
   * 加载某执行器的内建模型清单（结果按 执行器 id 缓存）。
   *
   * 为什么懒加载而不是启动时全拉：5 个执行器里 codebuddy 要 fork 一次 `--help`、
   * trae 要跑 `models --json`，全拉会让首屏多等 1~2s，而这些清单只有用户真的
   * 把某阶段切到执行器模式时才用得上。失败返回 null（下拉退化成「手填 / 默认」），
   * 绝不因为探测失败阻塞卡片渲染。
   */
  const loadExecutorModels = useCallback(async (
    cli: string, refresh = false,
  ): Promise<ExecutorModels | null> => {
    if (!cli || !execAvailRef.current) return null;
    if (!refresh) {
      const cached = executorModelsRef.current[cli];
      if (cached) return cached;
      // 同执行器已有探测在飞：复用（执行侧 + 验收侧两个下拉同时打开只发一次）
      const pending = executorModelsInflight.current[cli];
      if (pending) return pending;
    }
    // refresh=true 刻意不复用在飞请求：那可能是登录前发出、注定返回未登录的旧探测；
    // 用序号裁决结果，旧响应回来时不会覆盖刷新后的新结果。
    const seq = (executorModelsSeq.current[cli] || 0) + 1;
    executorModelsSeq.current[cli] = seq;
    const p = api.listExecutorModels(cli, refresh)
      .then((d) => {
        if (executorModelsSeq.current[cli] === seq) {
          executorModelsRef.current = { ...executorModelsRef.current, [cli]: d };
          setExecutorModels(executorModelsRef.current);
        }
        return d;
      })
      .catch(() => null)
      .finally(() => {
        if (executorModelsInflight.current[cli] === p) delete executorModelsInflight.current[cli];
      });
    executorModelsInflight.current[cli] = p;
    return p;
  }, []);

  return {
    providers, setProviders,
    executors, setExecutors, selfLabel,
    executorModels, loadExecutorModels,
    defaultProvider, setDefaultProvider,
    provider, setProvider,
    model, setModel,
    modelsByProvider, setModelsByProvider,
    summaries, setSummaries,
    refreshMeta,
  };
}
