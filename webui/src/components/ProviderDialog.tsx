import { useEffect, useState, type ReactNode } from "react";
import { Loader2, KeyRound, Eye, EyeOff, Plus, Trash2, Check, X, Server, RefreshCw, Activity } from "lucide-react";
import { api, type ProviderDetail, type ProviderInfo, type ProviderProbeResult } from "../lib/api";
import { Button, Input } from "./ui";
import { cn } from "../lib/utils";

// 单一供应商维护表单：新增 / 编辑合并为同一编辑器，按 mode（add / edit）切换。
// 所有大模型请求统一经全局 LiteLLM 代理转发（默认 http://127.0.0.1:4000/v1，由
// litellm_config.yaml 维护）；本页维护每个供应商的「供应商名称 / 类型 / 供应商地址（真实后端，
// 元数据/路由参考）+ 密钥 + 模型（清单中点击任一模型即设为默认模型）+ 上下文窗口 / 输出上限」。
// 窗口大小会被两条预检直接使用：自研路径的 prompt 体量校验、执行器路径的 CLI 固有开销 + 输出预留。
// 窗口预算留空 = 未配置（上下文窗口不启用预检 / 输出上限走代码默认值，见 BUDGET_HINT）；写回 providers.yaml 后热生效，无需重启。
// 顶部「已配置供应商」列表支持查看 / 切换 / 新增 / 删除（执行器后端 claude_cli 不算供应商，不在此列）。
// 内部名（yaml 键）不在界面暴露：新增时由供应商名称自动派生，编辑时沿用既有键。
type FormState = {
  label: string;
  category: "lan" | "cloud";
  default_model: string;
  provider_url: string;
  api_key: string;
  models_text: string;
  // 输入框保持字符串态：允许留空（= 未配置），也允许用户正在输入非法中间值
  context_limit: string;
  max_tokens: string;
};

const blankForm = (): FormState => ({
  label: "", category: "cloud",
  default_model: "", provider_url: "", api_key: "", models_text: "",
  context_limit: "", max_tokens: "",
});

const formFromDetail = (d: ProviderDetail): FormState => ({
  label: d.label || "",
  category: (d.category as "lan" | "cloud") || "lan",
  default_model: d.default_model || "",
  provider_url: d.provider_url || "",
  api_key: "",
  models_text: (d.models || []).join(", "),
  context_limit: d.context_limit ? String(d.context_limit) : "",
  max_tokens: d.max_tokens ? String(d.max_tokens) : "",
});

const parseModels = (s: string) =>
  s.split(/[,，\n]/).map((x) => x.trim()).filter(Boolean);

// 预算字段：空串 = 未配置（保存时传 0 让后端删掉该字段）；非法值在提交前拦下。
const parseBudget = (s: string): number | null => {
  const v = s.trim();
  if (!v) return 0;
  if (!/^\d+$/.test(v)) return null;
  const n = Number(v);
  return n > 0 && n <= 10_000_000 ? n : null;
};
// 空值语义单一口径（提示 / 占位 / 报错共用，避免「不限制」「不配置」「用默认值」互相打架）：
//   上下文窗口留空 = 不启用提示词体量预检（即不限制提示词体量）；
//   输出上限留空   = 用代码默认值（自研路径 max_tokens、执行器路径 max_output_tokens）。
// 两者留空都可直接保存；把已填值清空则提交 0 让后端删除该字段。
const BUDGET_ERR = "窗口大小 / 输出上限必须是正整数（tokens）；留空即恢复未配置（不启用预检 / 用默认值），可直接保存";
const BUDGET_HINT = "上下文窗口留空 = 不启用提示词体量预检（不限制）；输出上限留空 = 用默认值。两者留空均可保存；执行器路径还会另扣 CLI 固有开销。";
const budgetSame = (form: string, detail?: number | null) =>
  parseBudget(form) === (detail ?? 0);
// 表格里把 262144 显示成 256k，比一串数字好扫读
const fmtBudget = (n?: number | null) =>
  n ? (n % 1024 === 0 ? `${n / 1024}k` : `${Math.round(n / 1024)}k`) : "未设置";

// 由供应商名称自动派生内部名（yaml 键）：小写 + 非字母数字转下划线；全非 ASCII 时回退 "provider"，
// 并与既有键去重。界面不暴露内部名，故此处自动生成即可。
const deriveInternalName = (label: string, existing: string[]): string => {
  let base = label.trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (!base) base = "provider";
  let name = base;
  let i = 2;
  while (existing.includes(name)) name = `${base}_${i++}`;
  return name;
};

export function ProviderDialog({
  providers,
  current,
  onSaved,
  onChanged,
}: {
  providers: ProviderInfo[];
  current: string;
  onSaved: (name: string) => void;
  onChanged?: () => void | Promise<void>;
}) {
  // 供应商类型（category）展示名与徽章色：局域网 / 云端
  const CAT_LABEL: Record<string, string> = { lan: "局域网", cloud: "云端", executor: "执行器" };
  const CAT_BADGE: Record<string, string> = {
    lan: "bg-sky-50 text-sky-600",
    cloud: "bg-violet-50 text-violet-600",
    executor: "bg-amber-50 text-amber-600",
  };
  const catLabel = (c?: string) => CAT_LABEL[c || "lan"] || c || "局域网";
  const catBadge = (c?: string) => CAT_BADGE[c || "lan"] || "bg-muted text-foreground/80";

  // 执行器后端（claude_cli）不算供应商：列表只含 type !== "claude_cli" 的条目
  const supplierList = providers.filter((p) => p.type !== "claude_cli");
  const supplierNames = supplierList.map((p) => p.name).join(",");
  // 执行器后端单独成块：它同样有 context_limit / max_output_tokens，但此前只能在
  // providers.yaml 里手改。这里给它们在弹窗内提供与供应商一致的窗口预算编辑体验。
  const execProviders = providers.filter((p) => p.type === "claude_cli");
  const [sel, setSel] = useState(() => {
    const list = providers.filter((p) => p.type !== "claude_cli");
    return list.some((p) => p.name === current) ? current : (list[0]?.name ?? "");
  });
  // 列表变化（删除 / 新增后）时纠正所选：选中的若已不存在则回退到第一个
  useEffect(() => {
    if (sel && !supplierList.some((p) => p.name === sel)) {
      setSel(supplierList[0]?.name ?? "");
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [supplierNames]);

  const [mode, setMode] = useState<"edit" | "add">("edit");
  const [detail, setDetail] = useState<ProviderDetail | null>(null);
  const [form, setForm] = useState<FormState>(blankForm());
  const setF = <K extends keyof FormState>(k: K, v: FormState[K]) =>
    setForm((f) => ({ ...f, [k]: v }));

  // 模型清单变更：同步写回 models_text，并自动把「默认模型」收敛到清单内第一个
  // （清单为空则清空默认；清单不含当前默认则默认改为第一个）。点击 chip 可单独改默认。
  const onModelsChange = (v: string) => {
    const list = parseModels(v);
    setForm((f) => ({
      ...f,
      models_text: v,
      default_model:
        list.length === 0
          ? ""
          : list.includes(f.default_model.trim())
          ? f.default_model.trim()
          : list[0],
    }));
  };

  const [showKey, setShowKey] = useState(false);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");         // 编辑保存错误
  const [formErr, setFormErr] = useState(""); // 新增校验错误

  // LiteLLM 代理状态（全局，与具体供应商无关）：顶部一行展示在线状态 + 可用模型数
  const [proxy, setProxy] = useState<{ online: boolean; models_count: number; error: string } | null>(null);
  const [proxyLoading, setProxyLoading] = useState(true);
  const loadProxy = () => {
    setProxyLoading(true);
    api
      .getLitellmStatus()
      .then(setProxy)
      .catch(() => setProxy(null))
      .finally(() => setProxyLoading(false));
  };
  useEffect(() => {
    loadProxy();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 上游网关手工探测：探测当前选中供应商（sel）的上游是否就绪。结果只保留一条
  // （同一屏只允许一条同类提示）；切换供应商时清掉上一次结果，避免张冠李戴。
  const [probe, setProbe] = useState<ProviderProbeResult | null>(null);
  const [probeLoading, setProbeLoading] = useState(false);
  const [probeErr, setProbeErr] = useState("");
  const runProbe = () => {
    const name = sel || current;
    if (!name) return;
    setProbeLoading(true);
    setProbeErr("");
    setProbe(null);
    api
      .probeProvider(name)
      .then(setProbe)
      .catch((e: Error) => setProbeErr(e.message || "探测失败"))
      .finally(() => setProbeLoading(false));
  };
  useEffect(() => {
    setProbe(null);
    setProbeErr("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sel]);

  // 切换供应商（点击列表行）→ 拉详情并切到编辑模式
  useEffect(() => {
    let alive = true;
    // 供应商清单为空（接口异常 / 尚未配置）时不要请求 /api/providers/，否则 404 报错会
    // 盖住唯一可用的「新增供应商」路径。直接落到新增表单，等清单刷新后再回编辑态。
    if (!sel) {
      setLoading(false);
      setDetail(null);
      setMode("add");
      setForm(blankForm());
      setErr("");
      setFormErr("");
      return () => { alive = false; };
    }
    setLoading(true);
    setErr("");
    setFormErr("");
    api
      .getProvider(sel)
      .then((d) => {
        if (!alive) return;
        setDetail(d);
        setMode("edit");
        setForm(formFromDetail(d));
        setShowKey(false);
      })
      .catch((e) => alive && setErr((e as Error).message))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sel]);

  // 当前编辑器「脏」判定（仅编辑模式用）
  const dirty =
    !!detail &&
    (form.provider_url.trim() !== (detail.provider_url || "") ||
      form.api_key.trim() !== "" ||
      form.label.trim() !== (detail.label || "") ||
      (form.category || "lan") !== (detail.category || "lan") ||
      form.default_model.trim() !== (detail.default_model || "") ||
      !budgetSame(form.context_limit, detail.context_limit) ||
      !budgetSame(form.max_tokens, detail.max_tokens) ||
      parseModels(form.models_text).join("\u0001") !== (detail.models || []).join("\u0001"));

  const startAdd = () => {
    setMode("add");
    setFormErr("");
    setErr("");
    setForm(blankForm());
  };
  const cancelAdd = () => {
    setMode("edit");
    if (detail) setForm(formFromDetail(detail));
  };

  const submit = async () => {
    setErr("");
    setFormErr("");
    if (mode === "add") {
      const label = form.label.trim();
      if (!label) {
        setFormErr("供应商名称不能为空");
        return;
      }
      const models = parseModels(form.models_text);
      if (models.length === 0) {
        setFormErr("请至少填写一个模型（清单中第一个将自动作为默认模型）");
        return;
      }
      const context_limit = parseBudget(form.context_limit);
      const max_tokens = parseBudget(form.max_tokens);
      if (context_limit === null || max_tokens === null) {
        setFormErr(BUDGET_ERR);
        return;
      }
      // 内部名（yaml 键）由供应商名称自动派生，不在界面暴露
      const name = deriveInternalName(label, supplierList.map((p) => p.name));
      setBusy(true);
      try {
        await api.addProvider({
          name,
          label,
          category: form.category,
          provider_url: form.provider_url.trim() || undefined,
          api_key: form.api_key.trim() || undefined,
          default_model: form.default_model.trim() || models[0],
          models,
          ...(context_limit ? { context_limit } : {}),
          ...(max_tokens ? { max_tokens } : {}),
        });
        setSel(name); // 触发详情加载 → 自动切回编辑模式
        await onChanged?.();
      } catch (e) {
        setFormErr((e as Error).message);
      } finally {
        setBusy(false);
      }
    } else if (detail) {
      const context_limit = parseBudget(form.context_limit);
      const max_tokens = parseBudget(form.max_tokens);
      if (context_limit === null || max_tokens === null) {
        setErr(BUDGET_ERR);
        return;
      }
      const patch: Record<string, unknown> = {};
      if (form.provider_url.trim() !== (detail.provider_url || ""))
        patch.provider_url = form.provider_url.trim();
      if (form.api_key.trim()) patch.api_key = form.api_key.trim();
      if (form.label.trim() !== (detail.label || "")) patch.label = form.label.trim();
      if ((form.category || "lan") !== (detail.category || "lan")) patch.category = form.category;
      if (form.default_model.trim() !== (detail.default_model || ""))
        patch.default_model = form.default_model.trim();
      const newModels = parseModels(form.models_text);
      if (newModels.join("\u0001") !== (detail.models || []).join("\u0001")) patch.models = newModels;
      // 0 = 显式清除该字段（后端删行，恢复「未配置 / 不预检」）
      if (!budgetSame(form.context_limit, detail.context_limit)) patch.context_limit = context_limit;
      if (!budgetSame(form.max_tokens, detail.max_tokens)) patch.max_tokens = max_tokens;
      if (Object.keys(patch).length === 0) return;
      setBusy(true);
      try {
        await api.saveProvider(sel, patch);
        // 以保存结果刷新本地详情，避免重复提交；密钥框清空（脱敏）
        setDetail((prev) =>
          prev
            ? {
                ...prev,
                provider_url: (patch.provider_url as string) ?? prev.provider_url,
                default_model: (patch.default_model as string) ?? prev.default_model,
                label: (patch.label as string) ?? prev.label,
                category: (patch.category as string) ?? prev.category,
                models: (patch.models as string[]) ?? prev.models,
                context_limit: "context_limit" in patch
                  ? ((patch.context_limit as number) || null) : prev.context_limit,
                max_tokens: "max_tokens" in patch
                  ? ((patch.max_tokens as number) || null) : prev.max_tokens,
              }
            : prev
        );
        setF("api_key", "");
        onSaved(sel);
      } catch (e) {
        setErr((e as Error).message);
      } finally {
        setBusy(false);
      }
    }
  };

  // ---- 删除供应商 ----
  const [delConfirm, setDelConfirm] = useState("");
  const doDelete = async (name: string) => {
    setErr("");
    try {
      await api.deleteProvider(name);
      setDelConfirm("");
      const rest = supplierList.filter((p) => p.name !== name);
      setSel(rest[0]?.name ?? "");
      await onChanged?.();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const modelsPreview = parseModels(form.models_text);

  return (
    <div className="space-y-3">
      {/* LiteLLM 代理状态（全局一行）：在线 + 可用模型数；离线时附错误提示 */}
      <div className="flex items-center gap-2 rounded-lg border border-border px-3 py-2">
        <Server className="h-4 w-4 text-muted-foreground shrink-0" />
        {proxyLoading ? (
          <span className="text-[12px] text-muted-foreground">检测代理状态…</span>
        ) : (
          <span
            className={cn(
              "inline-flex items-center gap-1.5 text-[12px] font-semibold",
              proxy?.online ? "text-ok" : "text-bad"
            )}
          >
            <span className={cn("h-2 w-2 rounded-full", proxy?.online ? "bg-ok" : "bg-bad")} />
            {proxy ? (proxy.online ? "代理在线" : "代理离线") : "状态未知"}
          </span>
        )}
        {!proxyLoading && proxy && !proxy.online && proxy.error && (
          <span className="text-[11px] text-muted-foreground truncate max-w-[220px]" title={proxy.error}>
            （{proxy.error}）
          </span>
        )}
        <button
          type="button"
          onClick={runProbe}
          disabled={probeLoading || !(sel || current)}
          className="ml-auto inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-foreground/80 hover:bg-muted disabled:opacity-50"
          title={`探测「${sel || current || "—"}」的上游网关是否就绪（地址 / 鉴权 / 模型推理）`}
          aria-label="探测上游网关"
        >
          {probeLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Activity className="h-3.5 w-3.5" />}
          探测网关
        </button>
        <button
          type="button"
          onClick={loadProxy}
          className="text-muted-foreground hover:text-foreground"
          title="刷新代理状态"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", proxyLoading && "animate-spin")} />
        </button>
      </div>

      {/* 上游探测结果（唯一一条）：显示就绪状态 / 延迟 / 目标地址 / 可操作原因 */}
      {(probe || probeErr) && (
        <div
          className={cn(
            "flex items-start gap-2 rounded-lg border px-3 py-2 text-[11px]",
            probeErr || (probe && !probe.ok)
              ? "border-bad/30 bg-bad/5 text-bad"
              : "border-ok/30 bg-ok/5 text-ok"
          )}
        >
          {probeErr ? (
            <span>{probeErr}</span>
          ) : probe ? (
            <>
              <span className={cn("mt-0.5 h-2 w-2 rounded-full shrink-0", probe.ok ? "bg-ok" : "bg-bad")} />
              <span className="flex-1">
                <span className="font-semibold">
                  {probe.ok ? "上游网关就绪" : "上游网关不可用"}
                </span>
                {" · "}{probe.label || (sel || current)}
                {probe.latency_ms != null && ` · ${probe.latency_ms}ms`}
                {probe.target && <span className="text-muted-foreground"> · {probe.target}</span>}
                <span className="block text-muted-foreground">{probe.hint}</span>
              </span>
            </>
          ) : null}
        </div>
      )}

      {/* 执行器后端预算（claude_cli）：不在供应商列表里，但窗口 / 输出上限同样要能页面校准 */}
      {execProviders.length > 0 && (
        <ExecutorBudgetSection execProviders={execProviders} onChanged={onChanged} />
      )}

      {/* 已配置供应商列表：执行器后端不算供应商，不在此列；支持切换 / 删除 / 新增 */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-2">
          <span className="text-[13px] font-bold text-foreground">已配置供应商（{supplierList.length}）</span>
          <span className="flex-1 h-px bg-border" />
          <span className="text-[11px] text-muted-foreground">点击行切换编辑</span>
          {(mode === "edit" || !!detail) && (
            <Button
              size="sm"
              variant={mode === "add" ? "primary" : "outline"}
              onClick={() => (mode === "add" ? cancelAdd() : startAdd())}
            >
              {mode === "add" ? <X className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />}
              {mode === "add" ? "取消新增" : "新增供应商"}
            </Button>
          )}
        </div>
        <div className="overflow-hidden rounded-lg border border-border">
          <table className="w-full text-[12px]">
            <thead className="bg-muted/60 text-muted-foreground">
              <tr className="text-left">
                <th className="px-2.5 py-1.5 font-semibold w-[22%]">供应商</th>
                <th className="px-2.5 py-1.5 font-semibold w-[10%]">类型</th>
                <th className="px-2.5 py-1.5 font-semibold w-[26%]">默认模型</th>
                <th className="px-2.5 py-1.5 font-semibold w-[10%] text-center" title="上下文窗口；未配置时不启用提示词预检">窗口</th>
                <th className="px-2.5 py-1.5 font-semibold w-[10%]">密钥</th>
                <th className="px-2.5 py-1.5 font-semibold w-[9%] text-center">模型数</th>
                <th className="px-2.5 py-1.5 font-semibold w-[13%] text-center">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {supplierList.map((p) => (
                <tr
                  key={p.name}
                  onClick={() => setSel(p.name)}
                  className={cn(
                    "cursor-pointer transition hover:bg-muted/50",
                    sel === p.name && mode === "edit" && "bg-brand/5"
                  )}
                >
                  <td className="px-2.5 py-2">
                    <div className="flex items-center gap-1.5">
                      <span className="font-semibold text-foreground">{p.label}</span>
                      {p.name === current && (
                        <span className="inline-flex items-center rounded-md bg-brand/10 text-brand px-1.5 py-0.5 text-[11px] font-semibold">
                          默认
                        </span>
                      )}
                    </div>
                  </td>
                  <td className="px-2.5 py-2">
                    <span
                      className={cn(
                        "inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold",
                        catBadge(p.category)
                      )}
                    >
                      {catLabel(p.category)}
                    </span>
                  </td>
                  <td className="px-2.5 py-2 font-mono text-foreground/80 truncate" title={p.default_model || ""}>
                    {p.default_model || "—"}
                  </td>
                  <td className="px-2.5 py-2 text-center" title={p.context_limit ? `${p.context_limit} tokens` : "未配置 → 不启用提示词体量预检"}>
                    <span className={cn(
                      "inline-flex items-center rounded-md px-1.5 py-0.5 text-[11px] font-semibold",
                      p.context_limit ? "bg-muted text-foreground/80" : "text-muted-foreground"
                    )}>
                      {fmtBudget(p.context_limit)}
                    </span>
                  </td>
                  <td className="px-2.5 py-2">
                    {p.has_api_key ? (
                      <span className="inline-flex items-center rounded-md bg-emerald-50 text-emerald-600 px-2 py-0.5 text-[11px] font-semibold">
                        已配置
                      </span>
                    ) : (
                      <span className="text-[11px] text-muted-foreground">未配置</span>
                    )}
                  </td>
                  <td className="px-2.5 py-2 text-center text-muted-foreground">{p.models.length} 个</td>
                  <td className="px-2.5 py-2 text-center" onClick={(e) => e.stopPropagation()}>
                    {delConfirm === p.name ? (
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[11px] font-semibold text-bad">确认删除？</span>
                        <button
                          type="button"
                          title="确认删除"
                          onClick={() => doDelete(p.name)}
                          className="rounded-md p-1 text-bad hover:bg-bad/10"
                        >
                          <Check className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          title="取消"
                          onClick={() => setDelConfirm("")}
                          className="rounded-md p-1 text-muted-foreground hover:bg-muted"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        title="删除供应商"
                        onClick={() => setDelConfirm(p.name)}
                        className="rounded-md p-1 text-muted-foreground hover:bg-bad/10 hover:text-bad"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </td>
                </tr>
              ))}
              {supplierList.length === 0 && (
                <tr>
                  <td colSpan={7} className="px-2 py-3 text-center text-muted-foreground">
                    暂无供应商，点右上角「新增供应商」添加
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* 统一编辑器：新增 / 编辑共用 */}
      {loading ? (
        <div className="flex items-center gap-2 text-muted-foreground py-4">
          <Loader2 className="h-4 w-4 animate-spin" /> 加载配置…
        </div>
      ) : mode === "add" ? (
        <div className="space-y-2.5 rounded-lg border border-brand/30 bg-brand/5 px-3 py-2.5">
          <span className="text-[13px] font-bold text-foreground">新增供应商</span>
          <div className="space-y-2">
            <Field label="供应商名称 *">
              <Input
                value={form.label}
                onChange={(e) => setF("label", e.target.value)}
                placeholder="如 DeepSeek / 本地 Ollama"
                className="h-8 flex-1 text-[12px]"
              />
            </Field>
            <Field label="类型">
              <select
                value={form.category}
                onChange={(e) => setF("category", e.target.value as "lan" | "cloud")}
                className="h-8 flex-1 rounded-lg border border-border bg-card px-2 text-[12px] text-foreground"
              >
                <option value="cloud">云端（云厂商 API）</option>
                <option value="lan">局域网（本地 / 内网）</option>
              </select>
            </Field>
          </div>
          <Field label="供应商地址">
            <Input
              value={form.provider_url}
              onChange={(e) => setF("provider_url", e.target.value)}
              placeholder="真实后端地址，如 https://api.deepseek.com/v1（供代理路由参考）"
              className="h-8 flex-1 text-[12px] font-mono"
            />
          </Field>
          <BudgetFields
            contextLimit={form.context_limit}
            maxTokens={form.max_tokens}
            onContextLimit={(v) => setF("context_limit", v)}
            onMaxTokens={(v) => setF("max_tokens", v)}
          />
          <Field label="API 密钥">
            <Input
              value={form.api_key}
              onChange={(e) => setF("api_key", e.target.value)}
              placeholder="直接粘贴密钥（保存到供应商配置，读取脱敏）；本地模型可留空，也支持 ${VAR} 引用"
              className="h-8 flex-1 text-[12px] font-mono"
            />
          </Field>
          <Field label="模型清单">
            <Input
              value={form.models_text}
              onChange={(e) => onModelsChange(e.target.value)}
              placeholder="多个用逗号 / 换行分隔"
              className="h-8 flex-1 text-[12px] font-mono"
            />
          </Field>
          {/* 模型 chip：清单内第一个默认高亮，点击任一模型即设为默认 */}
          {modelsPreview.length > 0 && (
            <div className="flex items-start gap-2">
              <span className="w-[72px] shrink-0 text-[11px] font-semibold text-foreground pt-1" title="点击模型设为默认模型">
                默认
              </span>
              <div className="flex-1 flex flex-wrap items-center gap-1.5">
                {modelsPreview.map((m) => {
                  const isDefault = m === (form.default_model.trim() || "");
                  return (
                    <button
                      type="button"
                      key={m}
                      onClick={() => setF("default_model", m)}
                      className={cn(
                        "inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-mono transition",
                        isDefault
                          ? "bg-brand/10 text-brand font-semibold"
                          : "bg-muted text-foreground/80 hover:bg-muted/70"
                      )}
                      title={isDefault ? "当前默认模型（点击可重选）" : "点击设为默认模型"}
                    >
                      {m}
                      {isDefault && <Check className="h-3 w-3 ml-1" />}
                    </button>
                  );
                })}
              </div>
            </div>
          )}
          {formErr && <p className="text-[11px] text-bad font-semibold">{formErr}</p>}
          <div className="flex items-center gap-2">
            <span className="flex-1 text-[11px] text-muted-foreground leading-tight">
              新增后即可在各阶段卡片的模型下拉中选择；请求统一经 LiteLLM 代理转发。
            </span>
            <Button size="sm" variant="primary" onClick={submit} disabled={busy}>
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
              新增
            </Button>
          </div>
        </div>
      ) : detail ? (
        <div className="space-y-2.5 rounded-lg border border-border px-3 py-2.5">
          <div className="flex items-center gap-2">
            <span className="text-[13px] font-bold text-foreground">编辑供应商</span>
            <span
              className={cn(
                "inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold",
                catBadge(detail.category)
              )}
            >
              {catLabel(detail.category)}
            </span>
            <span className="text-[13px] font-semibold text-foreground">{detail.label}</span>
          </div>
          <div className="space-y-2">
            <Field label="供应商名称">
              <Input
                value={form.label}
                onChange={(e) => setF("label", e.target.value)}
                placeholder="供应商展示名"
                className="h-8 flex-1 text-[12px]"
              />
            </Field>
            <Field label="类型">
              <select
                value={form.category}
                onChange={(e) => setF("category", e.target.value as "lan" | "cloud")}
                className="h-8 flex-1 rounded-lg border border-border bg-card px-2 text-[12px] text-foreground"
              >
                <option value="cloud">云端（云厂商 API）</option>
                <option value="lan">局域网（本地 / 内网）</option>
              </select>
            </Field>
          </div>
          <Field label="供应商地址">
            <Input
              value={form.provider_url}
              onChange={(e) => setF("provider_url", e.target.value)}
              placeholder="供应商真实地址，如 https://api.deepseek.com/v1（供代理路由参考）"
              className="h-8 flex-1 text-[12px] font-mono"
            />
          </Field>
          <BudgetFields
            contextLimit={form.context_limit}
            maxTokens={form.max_tokens}
            onContextLimit={(v) => setF("context_limit", v)}
            onMaxTokens={(v) => setF("max_tokens", v)}
          />
          <Field label="API 密钥">
            <div className="relative flex-1">
              <KeyRound className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted-foreground" />
              <Input
                type={showKey ? "text" : "password"}
                value={form.api_key}
                onChange={(e) => setF("api_key", e.target.value)}
                placeholder={
                  detail.api_key_masked
                    ? `已配置 ${detail.api_key_masked}（留空保持不变）`
                    : "直接粘贴密钥（保存到供应商配置，读取脱敏）；也支持 ${VAR} 引用"
                }
                className="h-8 w-full pl-8 pr-8 text-[12px] font-mono"
              />
              <button
                type="button"
                onClick={() => setShowKey((s) => !s)}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                title={showKey ? "隐藏" : "显示"}
              >
                {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>
          </Field>
          <Field label="模型清单">
            <Input
              value={form.models_text}
              onChange={(e) => onModelsChange(e.target.value)}
              placeholder="多个用逗号 / 换行分隔"
              className="h-8 flex-1 text-[12px] font-mono"
            />
          </Field>
          {/* 模型 chip：清单内第一个默认高亮，点击任一模型即设为默认（需点「保存」持久化） */}
          {modelsPreview.length > 0 && (
            <div className="flex items-start gap-2">
              <span className="w-[72px] shrink-0 text-[11px] font-semibold text-foreground pt-1" title="点击模型设为默认模型">
                默认
              </span>
              <div className="flex-1 flex flex-wrap items-center gap-1.5">
                {modelsPreview.map((m) => {
                  const isDefault = m === (form.default_model.trim() || "");
                  return (
                    <button
                      type="button"
                      key={m}
                      onClick={() => setF("default_model", m)}
                      className={cn(
                        "inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-mono transition",
                        isDefault
                          ? "bg-brand/10 text-brand font-semibold"
                          : "bg-muted text-foreground/80 hover:bg-muted/70"
                      )}
                      title={isDefault ? "当前默认模型（点击可重选）" : "点击设为默认模型"}
                    >
                      {m}
                      {isDefault && <Check className="h-3 w-3 ml-1" />}
                    </button>
                  );
                })}
              </div>
            </div>
          )}
          {err && <p className="text-[12px] text-bad font-semibold">{err}</p>}
          <div className="flex items-center gap-2 pt-1">
            <span className="text-[11px] text-muted-foreground flex-1">
              保存后立即写回 providers.yaml 并热生效，无需重启服务。
            </span>
            <Button
              size="sm"
              variant="primary"
              onClick={submit}
              disabled={busy || !dirty}
              title={!dirty ? "没有改动，无需保存（窗口预算留空即不启用预检，可直接保存其它改动）" : undefined}
            >
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
              保存
            </Button>
          </div>
        </div>
      ) : (
        <p className="text-xs text-muted-foreground py-4">{err || "未加载到供应商配置"}</p>
      )}
    </div>
  );
}

// 执行器后端（claude_cli）的窗口预算编辑区。它与供应商的区别：
//   1) 只有 context_limit / max_output_tokens 两个预算字段（密钥/模型/地址都走执行器配置，不动）；
//   2) 列表里已下发这两个值（list_providers），无需再单独拉详情；
//   3) 写回走同一个 saveProvider —— 后端 update_provider 已支持 max_output_tokens。
// 借 ProviderInfo 现值初始化草稿，providers 刷新（onChanged）后重新对齐。
function ExecutorBudgetSection({
  execProviders, onChanged,
}: {
  execProviders: ProviderInfo[];
  onChanged?: () => void | Promise<void>;
}) {
  type Draft = { context_limit: string; max_output_tokens: string };
  const fromProviders = (): Record<string, Draft> => {
    const m: Record<string, Draft> = {};
    for (const p of execProviders) {
      m[p.name] = {
        context_limit: p.context_limit ? String(p.context_limit) : "",
        max_output_tokens: p.max_output_tokens ? String(p.max_output_tokens) : "",
      };
    }
    return m;
  };
  // 用 providers 的关键值做签名：外部刷新（保存后 / 首次加载）才重置草稿，
  // 避免用户输入过程中被无关重渲染覆盖。
  const sig = execProviders.map((p) => `${p.name}:${p.context_limit}:${p.max_output_tokens}`).join("|");
  const [draft, setDraft] = useState<Record<string, Draft>>(fromProviders);
  useEffect(() => {
    setDraft(fromProviders());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sig]);

  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<Record<string, string>>({});
  const setD = (name: string, k: keyof Draft, v: string) =>
    setDraft((prev) => ({ ...prev, [name]: { ...(prev[name] ?? { context_limit: "", max_output_tokens: "" }), [k]: v } }));

  const dirty = (p: ProviderInfo) => {
    const d = draft[p.name];
    return !!d && (!budgetSame(d.context_limit, p.context_limit) ||
      !budgetSame(d.max_output_tokens, p.max_output_tokens));
  };

  const save = async (p: ProviderInfo) => {
    const d = draft[p.name] ?? { context_limit: "", max_output_tokens: "" };
    const context_limit = parseBudget(d.context_limit);
    const max_output_tokens = parseBudget(d.max_output_tokens);
    if (context_limit === null || max_output_tokens === null) {
      setErr((prev) => ({ ...prev, [p.name]: BUDGET_ERR }));
      return;
    }
    const patch: Record<string, number> = {};
    if (!budgetSame(d.context_limit, p.context_limit)) patch.context_limit = context_limit;
    if (!budgetSame(d.max_output_tokens, p.max_output_tokens)) patch.max_output_tokens = max_output_tokens;
    if (Object.keys(patch).length === 0) return;
    setBusy(p.name);
    setErr((prev) => ({ ...prev, [p.name]: "" }));
    try {
      await api.saveProvider(p.name, patch);
      await onChanged?.();
    } catch (e) {
      setErr((prev) => ({ ...prev, [p.name]: (e as Error).message }));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-2">
        <span className="text-[13px] font-bold text-foreground">执行器后端预算（{execProviders.length}）</span>
        <span className="flex-1 h-px bg-border" />
        <span className="text-[11px] text-muted-foreground">Claude CLI 路径的上下文预检口径</span>
      </div>
      <div className="space-y-2">
        {execProviders.map((p) => {
          const d = draft[p.name] ?? { context_limit: "", max_output_tokens: "" };
          return (
            <div key={p.name} className="rounded-lg border border-border px-3 py-2.5 space-y-2">
              <div className="flex items-center gap-2">
                <span className="inline-flex items-center rounded-md bg-amber-50 text-amber-600 px-2 py-0.5 text-[11px] font-semibold">
                  执行器
                </span>
                <span className="text-[13px] font-semibold text-foreground">{p.label}</span>
                <span className="text-[11px] text-muted-foreground font-mono">{p.name}</span>
              </div>
              <BudgetFields
                contextLimit={d.context_limit}
                maxTokens={d.max_output_tokens}
                onContextLimit={(v) => setD(p.name, "context_limit", v)}
                onMaxTokens={(v) => setD(p.name, "max_output_tokens", v)}
                contextPlaceholder="如 262144；留空 = 不启用预检"
                outputPlaceholder="如 16000；留空 = 用默认值"
              />
              {err[p.name] && <p className="text-[11px] text-bad font-semibold">{err[p.name]}</p>}
              <div className="flex items-center justify-end">
                <Button
                  size="sm"
                  variant="primary"
                  onClick={() => save(p)}
                  disabled={busy === p.name || !dirty(p)}
                  title={!dirty(p) ? "没有改动，无需保存（预算留空即恢复未配置）" : undefined}
                >
                  {busy === p.name ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                  保存预算
                </Button>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

// 上下文预算：窗口大小 + 输出上限。两者共同决定提示词还剩多少空间，故放在同一组。
// 空值语义统一见 BUDGET_HINT / BUDGET_ERR：留空 = 不写该字段（窗口不启用预检 / 输出走默认值），可直接保存。
function BudgetFields({
  contextLimit, maxTokens, onContextLimit, onMaxTokens,
  contextPlaceholder = "如 262144；留空 = 不启用预检",
  outputPlaceholder = "如 32000；留空 = 用默认值",
}: {
  contextLimit: string;
  maxTokens: string;
  onContextLimit: (v: string) => void;
  onMaxTokens: (v: string) => void;
  contextPlaceholder?: string;
  outputPlaceholder?: string;
}) {
  const ctx = parseBudget(contextLimit);
  const out = parseBudget(maxTokens);
  const left = ctx && out && ctx > out ? ctx - out : null;
  return (
    <div className="flex items-start gap-2">
      <span className="w-[72px] shrink-0 text-[12px] font-semibold text-foreground pt-1.5" title="上下文窗口 / 输出上限（tokens）">
        窗口预算
      </span>
      <div className="flex-1 space-y-1.5">
        <div className="flex items-center gap-2">
          <label className="w-[62px] shrink-0 text-[11px] text-muted-foreground">上下文窗口</label>
          <Input
            value={contextLimit}
            onChange={(e) => onContextLimit(e.target.value)}
            placeholder={contextPlaceholder}
            className="h-8 flex-1 text-[12px] font-mono"
          />
        </div>
        <div className="flex items-center gap-2">
          <label className="w-[62px] shrink-0 text-[11px] text-muted-foreground">输出上限</label>
          <Input
            value={maxTokens}
            onChange={(e) => onMaxTokens(e.target.value)}
            placeholder={outputPlaceholder}
            className="h-8 flex-1 text-[12px] font-mono"
          />
        </div>
        <p className="text-[11px] text-muted-foreground leading-tight">
          {left !== null
            ? `提示词可用约 ${left.toLocaleString()} tokens（窗口 − 输出上限）`
            : BUDGET_HINT}
        </p>
      </div>
    </div>
  );
}

// 表单字段封装：左侧固定宽标签 + 右侧弹性输入（label 与输入框单行对齐）
function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-center gap-2">
      <label className="w-[72px] shrink-0 text-[12px] font-semibold text-foreground">{label}</label>
      {children}
    </div>
  );
}
