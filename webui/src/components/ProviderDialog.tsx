import { useEffect, useState, type ReactNode } from "react";
import { Loader2, KeyRound, Eye, EyeOff, Plus, Trash2, Check, X, Server, RefreshCw } from "lucide-react";
import { api, type ProviderDetail, type ProviderInfo } from "../lib/api";
import { Button, Input } from "./ui";
import { cn } from "../lib/utils";

// 单一供应商维护表单：新增 / 编辑合并为同一编辑器，按 mode（add / edit）切换。
// 所有大模型请求统一经全局 LiteLLM 代理转发（默认 http://127.0.0.1:4000/v1，由
// litellm_config.yaml 维护）；本页只维护每个供应商的「供应商名称 / 类型 / 供应商地址（真实后端，
// 元数据/路由参考）+ 密钥 + 模型（清单中点击任一模型即设为默认模型）」。写回 providers.yaml 后热生效，无需重启。
// 顶部「已配置供应商」列表支持查看 / 切换 / 新增 / 删除（执行器后端 claude_cli 不算供应商，不在此列）。
// 内部名（yaml 键）不在界面暴露：新增时由供应商名称自动派生，编辑时沿用既有键。
type FormState = {
  label: string;
  category: "lan" | "cloud";
  default_model: string;
  provider_url: string;
  api_key: string;
  models_text: string;
};

const blankForm = (): FormState => ({
  label: "", category: "cloud",
  default_model: "", provider_url: "", api_key: "", models_text: "",
});

const formFromDetail = (d: ProviderDetail): FormState => ({
  label: d.label || "",
  category: (d.category as "lan" | "cloud") || "lan",
  default_model: d.default_model || "",
  provider_url: d.provider_url || "",
  api_key: "",
  models_text: (d.models || []).join(", "),
});

const parseModels = (s: string) =>
  s.split(/[,，\n]/).map((x) => x.trim()).filter(Boolean);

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
        });
        setSel(name); // 触发详情加载 → 自动切回编辑模式
        await onChanged?.();
      } catch (e) {
        setFormErr((e as Error).message);
      } finally {
        setBusy(false);
      }
    } else if (detail) {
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
          <span className="text-[10.5px] text-muted-foreground truncate max-w-[220px]" title={proxy.error}>
            （{proxy.error}）
          </span>
        )}
        <button
          type="button"
          onClick={loadProxy}
          className="ml-auto text-muted-foreground hover:text-foreground"
          title="刷新代理状态"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", proxyLoading && "animate-spin")} />
        </button>
      </div>

      {/* 已配置供应商列表：执行器后端不算供应商，不在此列；支持切换 / 删除 / 新增 */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-2">
          <span className="text-[12.5px] font-bold text-foreground">已配置供应商（{supplierList.length}）</span>
          <span className="flex-1 h-px bg-border" />
          <span className="text-[10.5px] text-muted-foreground">点击行切换编辑</span>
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
                <th className="px-2.5 py-1.5 font-semibold w-[24%]">供应商</th>
                <th className="px-2.5 py-1.5 font-semibold w-[12%]">类型</th>
                <th className="px-2.5 py-1.5 font-semibold w-[30%]">默认模型</th>
                <th className="px-2.5 py-1.5 font-semibold w-[11%]">密钥</th>
                <th className="px-2.5 py-1.5 font-semibold w-[10%] text-center">模型数</th>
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
                        <span className="inline-flex items-center rounded-md bg-brand/10 text-brand px-1.5 py-0.5 text-[10px] font-semibold">
                          默认
                        </span>
                      )}
                    </div>
                  </td>
                  <td className="px-2.5 py-2">
                    <span
                      className={cn(
                        "inline-flex items-center rounded-md px-2 py-0.5 text-[10.5px] font-semibold",
                        catBadge(p.category)
                      )}
                    >
                      {catLabel(p.category)}
                    </span>
                  </td>
                  <td className="px-2.5 py-2 font-mono text-foreground/80 truncate" title={p.default_model || ""}>
                    {p.default_model || "—"}
                  </td>
                  <td className="px-2.5 py-2">
                    {p.has_api_key ? (
                      <span className="inline-flex items-center rounded-md bg-emerald-50 text-emerald-600 px-2 py-0.5 text-[10.5px] font-semibold">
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
                        <span className="text-[10.5px] font-semibold text-bad">确认删除？</span>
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
                  <td colSpan={6} className="px-2 py-3 text-center text-muted-foreground">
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
          <span className="text-[12.5px] font-bold text-foreground">新增供应商</span>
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
          <Field label="API 密钥">
            <Input
              value={form.api_key}
              onChange={(e) => setF("api_key", e.target.value)}
              placeholder="本地模型可留空"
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
            <span className="flex-1 text-[10.5px] text-muted-foreground leading-tight">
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
            <span className="text-[12.5px] font-bold text-foreground">编辑供应商</span>
            <span
              className={cn(
                "inline-flex items-center rounded-md px-2 py-0.5 text-[10.5px] font-semibold",
                catBadge(detail.category)
              )}
            >
              {catLabel(detail.category)}
            </span>
            <span className="text-[12.5px] font-semibold text-foreground">{detail.label}</span>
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
                    : "未配置，输入密钥（明文写入 providers.yaml）"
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
          {err && <p className="text-[11.5px] text-bad font-semibold">{err}</p>}
          <div className="flex items-center gap-2 pt-1">
            <span className="text-[11px] text-muted-foreground flex-1">
              保存后立即写回 providers.yaml 并热生效，无需重启服务。
            </span>
            <Button size="sm" variant="primary" onClick={submit} disabled={busy || !dirty}>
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

// 表单字段封装：左侧固定宽标签 + 右侧弹性输入（label 与输入框单行对齐）
function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-center gap-2">
      <label className="w-[72px] shrink-0 text-[12px] font-semibold text-foreground">{label}</label>
      {children}
    </div>
  );
}
