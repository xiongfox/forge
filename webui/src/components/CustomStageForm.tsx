import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  AlertTriangle, Layers, Plus, ShieldCheck, X,
} from "lucide-react";
import { Button, Callout, Hint, SkillPicker } from "./ui";
import { AcceptanceListEditor, compactAcceptance, parseAcceptance } from "./AcceptanceListEditor";
import { SKILL_NAMES } from "../lib/skillCatalog";
import {
  SHARE_SCOPES, EXECUTORS, normalizeSharedScope, shareScopeOption,
  withShareScope, executorOf, applyExecutor, executorOption,
  type Executor, type SharedScope,
} from "../lib/stageForm";
import { cn } from "../lib/utils";
import { api, type CustomStagePayload, type ProviderInfo, type RoleInfo } from "../lib/api";

/**
 * 自定义阶段「新建 / 编辑」的**唯一**表单。
 *
 * 曾经「阶段模板管理 → 自定义阶段」和「需求 → 流程编排」各有一套内联表单，
 * 同一个动作两套交互；这里收口成一张卡片：两处都是「工具条点『新建阶段』→
 * 工具条正下方展开同一张卡片 → 『创建阶段』/『保存修改』」，字段集合、顺序、
 * 控件、校验、文案完全一致。
 *
 * **不再有「归属需求」字段**（2026-11-14 定稿）：后端 `create_custom_stage` 本来就
 * 按请求路径自动写 `defn["requirement_id"] = requirement_id`，`created_by` 也只认
 * 登录态。旧表单把这个上下文又让用户挑一遍，对流程编排页是纯冗余，对治理台则
 * 把「共享定义需要一个宿主需求」的实现细节泄漏给了用户。现在：
 * - 归属由调用方注入的 `requirementId` 上下文决定，表单不展示、不收集；
 * - 共享范围选「仅当前需求」时自动绑定到该需求，hint / 说明条会点明绑定目标；
 * - 治理台是全局弹窗，未选中需求时 `hasCurrentRequirement=false`，此时「仅当前需求」
 *   不可选（否则会静默绑到别的需求），但仍可创建私有 / 共享定义（宿主由调用方兜底）。
 *
 * **执行器只有两种**：自研执行器 / Claude CLI 执行器，落库恒为 `doc+self` 或
 * `claude_code+shell`。多角色（multi_doc）子阶段编辑器与并行声明已彻底移除：
 * 内置阶段仍由 sdlc.yaml 使用它，但自定义阶段不再产出这类定义。编辑存量
 * multi_doc 记录时按自研执行器回填，并用警示条明确告知「保存后收敛为单文档」。
 *
 * 只收集「阶段名称」，不再收集别名（label）：名称就是唯一展示口径，后端
 * `validate_custom_stage` 会把 label 兜底成 name，存量 label 因 merge 语义原样保留。
 *
 * 组件只负责收集与校验，写库 / 刷新 / toast 仍由调用方决定（onSubmit 返回 payload）。
 * 父组件每次打开请换一个 `key`，保证 seed 变更时表单重新初始化。
 */

const INPUT_BOX =
  "h-9 w-full rounded-lg border border-input bg-card px-3 text-[12px] " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring " +
  "disabled:cursor-not-allowed disabled:bg-muted/50 disabled:text-fg-3";
const EDITOR_BOX =
  "w-full rounded-lg border border-input bg-card p-3 font-mono text-[12px] leading-5 " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring resize-y";

/** 字段统一竖排（label 在上）：2 列网格里不会因长标签换行破坏节奏。 */
function Field({ label, hint, children, className }: {
  label: string; hint?: string; children: ReactNode; className?: string;
}) {
  return (
    <label className={cn("block space-y-1.5", className)}>
      <span className="block text-[11px] font-medium text-fg-2">{label}</span>
      {children}
      {hint && <span className="block text-[11px] leading-relaxed text-fg-3">{hint}</span>}
    </label>
  );
}

/** 打开表单时用于预填（编辑回填 / 「复用阶段」拷贝一份独立副本）。 */
export interface CustomStageFormSeed {
  id?: string;
  name?: string;
  order?: number;
  /** 仅用于推导执行器；表单不再允许直接指定 kind（恒为 doc / claude_code）。 */
  kind?: string;
  execution_mode?: string;
  provider?: string;
  model?: string;
  prompt?: string;
  acceptance?: string[];
  skills?: string[];
  /** 关联的内置角色（编辑回填） */
  roles?: string[];
  /** 阶段人格覆盖（编辑回填） */
  persona_override?: string;
  /** 存量 multi_doc 定义的子阶段数：> 0 时展示「保存后收敛为单文档」警示。 */
  legacyPhaseCount?: number;
  shared?: boolean | null;
  shared_scope?: string | null;
}

interface FormState {
  id: string;
  name: string;
  order: number;
  /** 执行器是唯一事实源；kind / execution_mode 在提交时由 applyExecutor 推导。 */
  executor: Executor;
  provider: string;
  model: string;
  prompt: string;
  /** 数组保存编辑中的空项（用户刚点「添加验收项」时界面上要留得住这一行） */
  acceptance: string[];
  skills: string[];
  /** 关联的内置角色（可选，多选）；doc 阶段用选中角色的人格 */
  roles: string[];
  /** 阶段人格覆盖文本（doc 阶段有效；优先于关联角色人格） */
  persona_override: string;
  scope: SharedScope;
}

export interface CustomStageFormSubmit {
  payload: CustomStagePayload;
}

export function CustomStageForm({
  mode, requirementId = "", requirementName,
  hasCurrentRequirement = true, providers = [], defaultOrder = 1,
  seed, busy = false, error, onCancel, onSubmit,
}: {
  mode: "create" | "edit";
  /** 当前需求上下文：只用于说明「自动绑定」的目标，不是表单字段。 */
  requirementId?: string;
  requirementName?: string;
  /** 是否有明确的当前需求；false 时新建不可选「仅当前需求」。 */
  hasCurrentRequirement?: boolean;
  providers?: ProviderInfo[];
  defaultOrder?: number;
  seed?: CustomStageFormSeed;
  busy?: boolean;
  /** 调用方写库失败时的错误文案，与本地校验错误合流展示 */
  error?: string;
  onCancel: () => void;
  onSubmit: (v: CustomStageFormSubmit) => void;
}) {
  const [form, setForm] = useState<FormState>(() => {
    const initialScope = normalizeSharedScope({
      shared: seed?.shared ?? null,
      shared_scope: seed?.shared_scope ?? null,
    });
    return {
      id: seed?.id || "",
      name: seed?.name || "",
      order: seed?.order ?? defaultOrder,
      executor: executorOf({ kind: seed?.kind, execution_mode: seed?.execution_mode }),
      provider: seed?.provider || "",
      model: seed?.model || "",
      prompt: seed?.prompt || "",
      acceptance: parseAcceptance((seed?.acceptance || []).join("\n")),
      skills: [...(seed?.skills || [])],
      roles: [...(seed?.roles || [])],
      persona_override: seed?.persona_override || "",
      // 全局弹窗且未选中需求时，新建默认落到「私有」；编辑保留原 scope 不擅自改写
      scope: (!hasCurrentRequirement && mode === "create" && initialScope === "requirement")
        ? "private" : initialScope,
    };
  });
  const [localErr, setLocalErr] = useState("");
  const [roles, setRoles] = useState<RoleInfo[]>([]);
  const cardRef = useRef<HTMLDivElement | null>(null);
  const legacyPhases = seed?.legacyPhaseCount ?? 0;
  const bindTarget = requirementName || requirementId;

  /** 表单在工具条正下方展开；从列表深处的「编辑」进来时也要一眼看见，而不是留在原位。 */
  useEffect(() => {
    cardRef.current?.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
    // 拉内置角色清单供关联下拉用；失败不阻断表单（角色关联是可选增强）
    api.getRoles().then((d) => setRoles(d.roles || [])).catch(() => setRoles([]));
  }, []);

  function set<K extends keyof FormState>(key: K, value: FormState[K]) {
    setForm((f) => ({ ...f, [key]: value }));
    setLocalErr("");
  }

  const validate = (f: FormState): string => {
    if (!/^[a-z][a-z0-9_]{1,40}$/.test(f.id.trim())) {
      return "阶段 id 须为小写字母开头、仅含小写 / 数字 / 下划线，长度 2-41；全局唯一且创建后不可改";
    }
    if (!f.name.trim()) return "阶段名称不能为空";
    if (f.scope === "requirement" && !hasCurrentRequirement) {
      return "「仅当前需求」需要先在左侧选中一个需求，或改用「私有 / 共享」";
    }
    return "";
  };

  const submit = () => {
    const msg = validate(form);
    if (msg) { setLocalErr(msg); return; }
    const fields = applyExecutor(form.executor);
    const payload = withShareScope({
      id: form.id.trim(),
      name: form.name.trim(),
      order: form.order,
      kind: fields.kind,
      execution_mode: fields.execution_mode,
      provider: form.provider || undefined,
      model: form.model || undefined,
      prompt: form.prompt,
      acceptance: compactAcceptance(form.acceptance),
      skills: form.skills,
      roles: form.roles,
      persona_override: form.persona_override.trim() || undefined,
    } as CustomStagePayload, form.scope);
    setLocalErr("");
    onSubmit({ payload });
  };

  const execHint = executorOption(form.executor).hint;
  const modelOptions = providers.find((p) => p.name === form.provider)?.models || [];
  // 与「LLM 配置」弹窗（ProviderDialog）保持同一套供应商口径：执行器后端 claude_cli
  // 不算 LLM 供应商，下拉里不出现——两处「供应商」列表必须一致。
  const supplierProviders = providers.filter((p) => p.type !== "claude_cli");
  const shownErr = localErr || error;
  const scopeLabel = mode === "create" ? "新建阶段" : "编辑阶段";
  const title = mode === "create"
    ? "新建自定义阶段"
    : `编辑自定义阶段 · ${form.id}`;
  const scopeHint = form.scope === "requirement"
    ? (hasCurrentRequirement
        ? `自动绑定到当前需求「${bindTarget}」，不会进入任何共享库；归属无需填写`
        : "请先在左侧选中一个需求，才能使用「仅当前需求」")
    : shareScopeOption(form.scope).hint;

  return (
    <div
      ref={cardRef}
      id="custom-stage-form"
      className="space-y-3 rounded-xl border border-brand/30 bg-brand/5 p-3"
    >
      <div className="flex items-center gap-2">
        <Layers className="h-4 w-4 text-brand" aria-hidden />
        <span className="text-[13px] font-medium text-foreground">{title}</span>
        <Button size="sm" variant="ghost" className="ml-auto" aria-label="关闭阶段表单"
          onClick={onCancel}><X className="h-3.5 w-3.5" /></Button>
      </div>

      <Callout tone="info" icon={<ShieldCheck className="h-4 w-4" />}>
        {hasCurrentRequirement
          ? `阶段定义自动绑定到当前需求「${bindTarget}」并立即加入它的流程；选「私有 / 共享」则进入共享库，其它需求可在「复用阶段」复制独立副本。归属由系统按当前需求自动处理，无需填写。`
          : "当前未选中需求：选「私有 / 共享」即可创建定义，归属由系统自动处理；若要「仅当前需求」，请先在左侧选中一个需求。"}
      </Callout>

      {legacyPhases > 0 && (
        <Callout tone="warn" icon={<AlertTriangle className="h-4 w-4" />}>
          该阶段是存量多角色定义（{legacyPhases} 个子阶段）。多角色能力已下线，保存后会收敛为
          「自研执行器 · 单文档」并移除子阶段配置；请先把需要保留的提示词整理进下方「阶段提示词」。
        </Callout>
      )}

      {shownErr && (
        <Callout tone="bad" icon={<AlertTriangle className="h-4 w-4" />}>{shownErr}</Callout>
      )}

      <div className="grid grid-cols-2 gap-3">
        <Field label="阶段 id"
          hint="小写字母开头，仅小写 / 数字 / 下划线；全局唯一，创建后不可改">
          <input className={INPUT_BOX} value={form.id} disabled={mode === "edit"}
            placeholder="compliance" spellCheck={false}
            onChange={(e) => set("id", e.target.value)} />
        </Field>

        <Field label="阶段名称">
          <input className={INPUT_BOX} value={form.name} placeholder="合规审查"
            onChange={(e) => set("name", e.target.value)} />
        </Field>

        <Field label="执行器" hint={execHint}>
          <select className={INPUT_BOX} value={form.executor}
            aria-label={`${scopeLabel}执行器`}
            onChange={(e) => set("executor", e.target.value as Executor)}>
            {EXECUTORS.map((m) => (
              <option key={m.value} value={m.value}>{m.label}</option>
            ))}
          </select>
        </Field>

        <Field label="执行顺序" hint="数字越小越靠前；保存后可在流程编排页上移 / 下移">
          <input className={INPUT_BOX} type="number" step="0.5" value={form.order}
            onChange={(e) => set("order", Number(e.target.value))} />
        </Field>

        <Field label="供应商" hint="留空沿用默认供应商">
          <select className={INPUT_BOX} value={form.provider}
            onChange={(e) => setForm((f) => ({ ...f, provider: e.target.value, model: "" }))}>
            <option value="">（沿用默认）</option>
            {/* 存量定义里的供应商不在当前清单时也要能如实显示，避免悄悄改成默认值 */}
            {form.provider && !supplierProviders.some((p) => p.name === form.provider) && (
              <option value={form.provider}>{form.provider}（当前值）</option>
            )}
            {supplierProviders.map((p) => (
              <option key={p.name} value={p.name}>{p.label || p.name}</option>
            ))}
          </select>
        </Field>

        <Field label="模型" hint="留空沿用默认模型">
          <select className={INPUT_BOX} value={form.model}
            onChange={(e) => set("model", e.target.value)}>
            <option value="">（默认模型）</option>
            {form.model && !modelOptions.includes(form.model) && (
              <option value={form.model}>{form.model}（当前值）</option>
            )}
            {modelOptions.map((m) => <option key={m} value={m}>{m}</option>)}
          </select>
        </Field>

        {/* 作用域单独占一行：它是「这个定义归谁用」的收尾决策，hint 也最长；
            同时让 7 个字段不出现落单的一格。 */}
        <Field label="共享范围" hint={scopeHint} className="col-span-2">
          <select className={INPUT_BOX} value={form.scope}
            aria-label={`${scopeLabel}共享范围`}
            onChange={(e) => set("scope", e.target.value as SharedScope)}>
            {SHARE_SCOPES.map((s) => (
              <option key={s.value} value={s.value}
                disabled={!hasCurrentRequirement && mode === "create" && s.value === "requirement"}>
                {s.label}
              </option>
            ))}
          </select>
        </Field>
      </div>

      <Field label="阶段提示词"
        hint="两种执行器都使用这段提示词：自研执行器整段注入 LLM，Claude CLI 执行器作为 CLI 的任务输入。可用 {requirement_content}、{prior_confirmed}、{inputs} 等占位符注入上下文">
        <textarea className={cn(EDITOR_BOX, "min-h-[110px]")} value={form.prompt}
          spellCheck={false} placeholder="你是合规审查员，请依据需求与上游产出逐条给出结论…"
          onChange={(e) => set("prompt", e.target.value)} />
      </Field>

      <AcceptanceListEditor
        value={form.acceptance}
        onChange={(items) => set("acceptance", items)}
        hint="一项一条；确认前的验收反思会逐条核对，句内逗号可照常书写。"
        disabled={busy}
      />

      <section className="space-y-1.5">
        <div className="text-[11px] font-medium text-fg-2">关联技能（skill）</div>
        <SkillPicker
          selected={form.skills}
          onChange={(next) => set("skills", next)}
          available={SKILL_NAMES}
          disabled={busy}
          ariaLabel="搜索并添加关联技能"
          note="技能名有效性在需求定制 / 运行时校验"
        />
      </section>

      {/* 执行角色与人格（仅 doc 阶段）：关联内置角色以复用其人格；也可写专属人格覆盖 */}
      <section className="space-y-2 rounded-lg border border-border p-3">
        <div className="text-[11px] font-medium text-fg-2">执行角色与人格</div>
        {form.executor === "claude_cli" ? (
          <p className="text-[11px] leading-relaxed text-fg-3">
            外部 CLI 执行器（Claude CLI）不使用角色人格，由阶段提示词 + 工作区配置驱动。
          </p>
        ) : (
          <>
            <Field label="关联内置角色" hint="可多选；取第一个选中角色的人格作为执行人设，人格由管理员在「角色管理」维护">
              <div className="flex flex-wrap gap-1.5">
                {roles.length === 0 && (
                  <span className="text-[11px] text-fg-3">暂无内置角色（如需关联请联系管理员）</span>
                )}
                {roles.map((r) => {
                  const checked = form.roles.includes(r.name);
                  return (
                    <button
                      key={r.name}
                      type="button"
                      disabled={busy}
                      title={r.label && r.label !== r.name ? `${r.label}（${r.name}）` : r.name}
                      aria-pressed={checked}
                      onClick={() => set("roles", checked
                        ? form.roles.filter((x) => x !== r.name)
                        : [...form.roles, r.name])}
                      className={cn(
                        "rounded-md border px-2 py-1 text-[11px] transition-colors",
                        checked
                          ? "border-brand bg-brand/10 text-brand"
                          : "border-border bg-card text-fg-2 hover:border-brand",
                      )}
                    >
                      {/* 中文名为主；title 保留英文 id 供对照 */}
                      {r.label || r.name}
                    </button>
                  );
                })}
              </div>
            </Field>
            <Field label="人格覆盖（可选）"
              hint="填写后优先于关联角色的人格；留空则使用所选角色人格，都没选则用通用角色。仅本阶段生效。">
              <textarea className={cn(EDITOR_BOX, "min-h-[72px]")}
                value={form.persona_override} spellCheck={false}
                placeholder="你是一位严谨的……（留空 = 沿用关联角色人格）"
                onChange={(e) => set("persona_override", e.target.value)} />
            </Field>
          </>
        )}
      </section>

      <Hint>
        上游依赖不在这里设置：保存后到该需求的流程编排页，点阶段行的「上游」勾选
        （可多选 = 汇合，可不选 = 独立节点），也可以拖流程图节点连线。
      </Hint>

      <div className="flex flex-wrap items-center gap-2 border-t border-border pt-3">
        <Button size="sm" variant="primary" disabled={busy} onClick={submit}>
          {mode === "create"
            ? <Plus className="h-3.5 w-3.5" />
            : <ShieldCheck className="h-3.5 w-3.5" />}
          {mode === "create" ? "创建阶段" : "保存修改"}
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>取消</Button>
        <span className="ml-auto text-[11px] text-fg-3">
          仅创建人可编辑 / 删除；关联时会复制成独立副本
        </span>
      </div>
    </div>
  );
}
