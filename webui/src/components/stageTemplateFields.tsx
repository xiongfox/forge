/**
 * 阶段模板编辑器的四个受控编辑字段 + 共用区块头（从 StageTemplateAdminDialog 拆出）。
 * 全部是「props in / JSX out」的纯受控组件，无外部状态依赖；集中在独立文件让主弹窗
 * 只保留编排 / 保存 / Tab 切换逻辑（审查清单第 8 条：按职责拆子组件）。
 */
import { useId, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { Undo2, UserRound, Puzzle, Check, Info, RotateCcw, Scale, Sparkles,
  Plus, FileText, Maximize2, Minimize2 } from "lucide-react";
import { Button, Badge, SkillPicker } from "./ui";
import type { StageTemplateEntry, StageTemplatePhaseRoleView, RoleInfo,
  ProviderInfo, StageTemplateExecView } from "../lib/api";
import { AcceptanceListEditor } from "./AcceptanceListEditor";
import { cn } from "../lib/utils";
import { parseList, type EditorState } from "./stageTemplateModel";
import { CLI_LABELS } from "../lib/stageForm";
import { ModelPlanRow } from "./modelPlan/ModelPlanRow";
import { PLAN_SELECT_CLASS } from "./modelPlan/modelPlanSelect";

/**
 * 阶段模板编辑器的四个受控编辑字段 + 共用区块头（从 StageTemplateAdminDialog 拆出）。
 * 全部是「props in / JSX out」的纯受控组件，无外部状态依赖；集中在独立文件让主弹窗
 * 只保留编排 / 保存 / Tab 切换逻辑（审查清单第 8 条：按职责拆子组件）。
 */

const SECTION_TITLE = "text-[12px] font-medium text-foreground";

export function FieldHeader({
  icon, title, customized, meta, metaRight, actions, titleId,
}: {
  icon: ReactNode;
  title: string;
  customized: boolean;
  meta?: ReactNode;
  metaRight?: ReactNode;
  actions?: ReactNode;
  titleId?: string;
}) {
  return (
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-muted text-fg-2" aria-hidden="true">
        {icon}
      </span>
      <h3 id={titleId} className={cn(SECTION_TITLE, "text-[13px]")}>{title}</h3>
      {customized
        ? <Badge tone="brand">已定制</Badge>
        : <span className="text-[11px] text-fg-3">沿用默认</span>}
      {meta && <span className="min-w-0 truncate text-[11px] text-fg-3">{meta}</span>}
      <div className="ml-auto flex shrink-0 items-center gap-1.5">
        {metaRight}
        {actions}
      </div>
    </div>
  );
}

export function SkillField({
  value, defaultValue, customized, available, onChange, onReset, saving,
}: {
  value: string;
  defaultValue: string[];
  customized: boolean;
  available: string[];
  onChange: (v: string) => void;
  onReset: () => void;
  saving: boolean;
}) {
  const selected = useMemo(() => parseList(value), [value]);
  return (
    <section className="rounded-xl border border-border bg-card p-4">
      <FieldHeader
        icon={<Puzzle className="h-3.5 w-3.5" />}
        title="关联技能（skill）"
        customized={customized}
        meta={selected.length ? `已关联 ${selected.length} 个` : undefined}
        actions={customized && (
          <Button size="sm" variant="ghost" onClick={onReset} disabled={saving} title="恢复 默认">
            <Undo2 className="h-3.5 w-3.5" /> 恢复默认
          </Button>
        )}
      />
      <SkillPicker
        selected={selected}
        onChange={(next) => onChange(next.join("\n"))}
        available={available}
        defaultValue={defaultValue}
        disabled={saving}
        ariaLabel="搜索并添加关联技能"
        note="模板层只写入内容字段，技能名有效性在需求定制 / 运行时校验"
      />
    </section>
  );
}

/** 内置阶段的验收标准：结构化逐项编辑。
 *  作用域提示写在这里（只影响新需求），避免用户把模板层当成运行时全局生效。 */
export function AcceptanceField({
  value, defaultValue, customized, onChange, onReset, saving,
}: {
  value: string[];
  defaultValue: string[];
  customized: boolean;
  onChange: (items: string[]) => void;
  onReset: () => void;
  saving: boolean;
}) {
  return (
    <AcceptanceListEditor
      value={value}
      onChange={onChange}
      defaultValue={defaultValue}
      status={customized
        ? <Badge tone="brand">已定制</Badge>
        : <span className="text-[11px] text-fg-3">沿用 默认</span>}
      actions={customized ? (
        <Button size="sm" variant="ghost" onClick={onReset} disabled={saving}
          title="恢复 默认验收标准">
          <Undo2 className="h-3.5 w-3.5" /> 恢复默认
        </Button>
      ) : undefined}
      disabled={saving}
      hint="一项一条，确认前的验收反思会逐条核对；句内逗号可照常书写。改动仅在新建需求时播种，不影响已有需求。"
    />
  );
}

/** 执行角色（独立区块，与执行配置正交）：人设来自 agents.yaml，在「角色管理」维护。
 *  空 [] = 沿用阶段默认；doc 阶段取首个选中角色的人格作为执行人设。 */
/** 绑定角色：按阶段结构自适应维度。
 *  - multi_doc（stage.phase_roles 非空）：按**子阶段**维度绑定——每个子阶段一行下拉，
 *    换人设不换任务（生效写 phases[].agent，提示词仍按子阶段 role 键解析）；
 *  - doc（无 phase_roles）：按**阶段**维度绑定——阶段级执行角色多选（首个为人设）。 */
export function RoleBindingField({
  stage, value, phaseValues, phaseRoles, roleList, saving, onChange, onPhaseChange, onReset,
}: {
  stage: StageTemplateEntry;
  value: string[];
  /** 子阶段绑定编辑值（key=子阶段 role → 选中的角色 id；空 = 沿用默认） */
  phaseValues: Record<string, string>;
  /** 子阶段绑定视图（multi_doc 才有；key=子阶段 role） */
  phaseRoles: Record<string, StageTemplatePhaseRoleView> | null;
  roleList: RoleInfo[];
  saving: boolean;
  onChange: (v: string[]) => void;
  onPhaseChange: (phaseKey: string, role: string) => void;
  onReset: () => void;
}) {
  const rolesView = stage.exec?.roles;
  if (!rolesView) return null;
  const roleLabel = (id: string) => roleList.find((r) => r.name === id)?.label || id;
  const hasPhaseBinding = Object.keys(phaseValues).length > 0;

  // ---- multi_doc：按子阶段维度绑定 -------------------------------------
  if (phaseRoles) {
    const entries = Object.entries(phaseRoles);
    return (
      <section className="rounded-xl border border-border bg-card p-4">
        <FieldHeader
          icon={<UserRound className="h-3.5 w-3.5" />}
          title="绑定角色（按子阶段）"
          customized={hasPhaseBinding}
          actions={hasPhaseBinding && (
            <Button size="sm" variant="ghost" onClick={onReset} disabled={saving}
              title="清除全部子阶段角色绑定" aria-label="恢复默认 子阶段角色">
              <Undo2 className="h-3.5 w-3.5" /> 恢复默认
            </Button>
          )}
        />
        <p className="mb-3 text-[11px] leading-5 text-fg-3">
          每个子阶段单独绑定执行人设（人格在「角色管理」维护）：只换「谁来做」，不改该子阶段的提示词与产出锚点。
        </p>
        <div className="space-y-1.5">
          {entries.map(([key, view]) => (
            <div key={key} className="flex flex-wrap items-center gap-2">
              <span className="min-w-0 flex-1 truncate text-[11px] text-fg-2">
                {view.label}
                <span className="ml-1.5 text-fg-3">默认：{roleLabel(view.default)}</span>
              </span>
              <select
                className={PLAN_SELECT_CLASS}
                value={phaseValues[key] ?? ""}
                disabled={saving}
                aria-label={`子阶段 ${view.label} 执行角色`}
                onChange={(e) => onPhaseChange(key, e.target.value)}
              >
                <option value="">（默认：{roleLabel(view.default)}）</option>
                {roleList.map((r) => (
                  <option key={r.name} value={r.name}>
                    {r.label || r.name}{r.name === view.default ? "（默认）" : ""}
                  </option>
                ))}
              </select>
            </div>
          ))}
        </div>
      </section>
    );
  }

  // ---- doc：按阶段维度绑定（多选，首个为执行人设）-----------------------
  const selectedIds = value; // 保留 value 原始顺序：第 0 位就是执行人设
  const unselectedRoles = roleList.filter((r) => !value.includes(r.name));
  return (
    <section className="rounded-xl border border-border bg-card p-4">
      <FieldHeader
        icon={<UserRound className="h-3.5 w-3.5" />}
        title="绑定角色"
        customized={rolesView.customized}
        meta={selectedIds.length ? `已选 ${selectedIds.length} 个` : undefined}
        actions={rolesView.customized && (
          <Button size="sm" variant="ghost" onClick={onReset} disabled={saving}
            title="清除执行角色模板覆盖" aria-label="恢复默认 执行角色">
            <Undo2 className="h-3.5 w-3.5" /> 恢复默认
          </Button>
        )}
      />
      <p className="mb-3 text-[11px] leading-5 text-fg-3">
        执行人设由角色决定（人格在「角色管理」维护），与执行器 / 模型正交；仅作为新需求模板播种，不影响已有需求。
      </p>
      {selectedIds.length > 0 && (
        <div className="mb-2.5 rounded-lg border border-brand/20 bg-brand/5 px-2.5 py-2">
          <div className="mb-1.5 text-[11px] font-medium text-brand">已选 · {selectedIds.length}（第 1 位 = 执行人设）</div>
          <div className="flex flex-wrap gap-1.5">
            {selectedIds.map((id, i) => (
              <span key={id} className="inline-flex items-center gap-1">
                <button
                  type="button"
                  disabled={saving}
                  aria-pressed="true"
                  aria-label={roleLabel(id)}
                  title={i === 0 ? `${roleLabel(id)}（执行人设，点击取消）` : `${roleLabel(id)}（点击取消）`}
                  onClick={() => onChange(value.filter((x) => x !== id))}
                  className="inline-flex min-h-6 items-center gap-1 rounded-md border border-brand bg-brand/10 px-2 py-1 text-[11px] text-brand transition-colors hover:bg-brand/20"
                >
                  <Check className="h-3 w-3" aria-hidden /> {roleLabel(id)}
                </button>
                {i === 0 && (
                  <span aria-hidden className="rounded-md border border-brand/30 bg-card px-1 py-0.5 text-[11px] text-brand">人设</span>
                )}
              </span>
            ))}
          </div>
        </div>
      )}
      <div>
        <div className="mb-1.5 text-[11px] text-fg-3">可选角色 · 点击加入（第一个加入的成为人设）</div>
        <div className="flex flex-wrap gap-1.5">
          {unselectedRoles.map((r) => (
            <button
              key={r.name}
              type="button"
              disabled={saving}
              aria-pressed="false"
              aria-label={r.label || r.name}
              title={r.label && r.label !== r.name ? `${r.label}（${r.name}）` : r.name}
              onClick={() => onChange([...value, r.name])}
              className="inline-flex min-h-6 items-center gap-1 rounded-md border border-border bg-card px-2 py-1 text-[11px] text-fg-2 transition-colors hover:border-brand hover:text-brand"
            >
              <Plus className="h-3 w-3" aria-hidden /> {r.label || r.name}
            </button>
          ))}
          {roleList.length === 0 && (
            <span className="text-[11px] text-fg-3">角色清单加载失败或为空（留空沿用默认）</span>
          )}
        </div>
      </div>
      <p className="mt-2 text-[11px] text-fg-3">
        阶段默认：{(rolesView.default || []).length
          ? rolesView.default.map(roleLabel).join("、") : "（无显式角色，运行回落通用人设）"}
      </p>
    </section>
  );
}

/** 执行配置：与需求工作台「模型方案」同构的「摘要行 + 执行/验收两行三下拉」。
 *  模板层差异（刻意与页面不同，勿抹平）：
 *  ① 每个下拉首项 = 沿用阶段默认（空值），保存时转显式 null 清除模板覆盖；
 *  ② 改动统一走 Modal footer 的「保存」（不是页面的选择即写）；
 *  ③ 不预判「独立裁判」——那是运行时 effective_reviewer 解析出的结论，模板层
 *     只有播种值，徽标用模板口径「模板定制 / 跟随执行方案」，不编造运行时判据。
 *  执行方式把 execution_mode + shell_cli 合成一个下拉，与页面同一交互。 */
export function ExecConfigField({
  stage, value, providers, saving, onChange, onReset,
}: {
  stage: StageTemplateEntry;
  value: EditorState["exec"];
  providers: ProviderInfo[];
  saving: boolean;
  onChange: <K extends keyof EditorState["exec"]>(k: K, v: EditorState["exec"][K]) => void;
  onReset: (k: keyof EditorState["exec"]) => void;
}) {
  const exec = stage.exec;
  const [open, setOpen] = useState(true);
  const configId = useId();
  if (!exec) return null;

  const EXEC_KEYS = ["execution_mode", "shell_cli", "provider", "model"] as const;
  const REVIEW_KEYS = ["reviewer_execution_mode", "reviewer_shell_cli",
    "reviewer_provider", "reviewer_model"] as const;
  const execCustom = EXEC_KEYS.some((k) => exec[k].customized);
  const reviewCustom = REVIEW_KEYS.some((k) => exec[k].customized);
  const supplierProviders = providers.filter((p) => p.type !== "claude_cli");
  const cliChoices = ["claude", "codebuddy", "trae", "dsh"];

  /** 摘要文案：模板值优先、回落阶段默认，与页面 planExecText / planReviewText 同口径。 */
  type ExecStrKey = Exclude<keyof EditorState["exec"], "roles" | "phase_roles">;
  const planText = (keys: readonly [ExecStrKey, ExecStrKey, ExecStrKey, ExecStrKey]) => {
    const [mk, ck, pk, mo] = keys;
    const mode = value[mk] || exec[mk].default;
    const cli = value[ck] || exec[ck].default;
    const model = value[mo] || exec[mo].default;
    const provider = value[pk] || exec[pk].default;
    const label = mode === "shell" ? (CLI_LABELS[cli || "claude"] || cli || "执行器") : "自研";
    return `${label} · ${model || provider || "默认"}`;
  };
  const execText = planText(EXEC_KEYS);
  const reviewText = reviewCustom
    ? planText(["reviewer_execution_mode", "reviewer_shell_cli",
      "reviewer_provider", "reviewer_model"] as const)
    : "跟随执行方案";

  /** 执行 / 验收方式下拉：mode + cli 合并成一个，与页面同一个控件。
   *  选「（默认：X）」→ 两字段清空（沿用阶段默认）；选自研 → self；选 CLI → shell + cli。 */
  const modeSelect = (kind: "exec" | "review") => {
    const mk = kind === "exec" ? "execution_mode" : "reviewer_execution_mode";
    const ck = kind === "exec" ? "shell_cli" : "reviewer_shell_cli";
    const mode = value[mk];
    const cli = value[ck];
    const current = mode === "shell" ? (cli || exec[ck].default || "claude")
      : mode === "self" ? "self" : "";
    const defMode = exec[mk].default;
    const defLabel = defMode === "shell"
      ? (CLI_LABELS[exec[ck].default || "claude"] || exec[ck].default || "执行器")
      : "自研（内置模型）";
    return (
      <select className={PLAN_SELECT_CLASS} value={current} disabled={saving}
        aria-label={kind === "exec" ? "执行方案的执行方式" : "验收方案的执行方式"}
        title="谁执行本方案：自研（内置模型调用）或外部 CLI 执行器"
        onChange={(e) => {
          const v = e.target.value;
          if (!v) { onChange(mk, ""); onChange(ck, ""); }
          else if (v === "self") { onChange(mk, "self"); onChange(ck, ""); }
          else { onChange(mk, "shell"); onChange(ck, v); }
        }}>
        <option value="">（默认：{defLabel}）</option>
        <option value="self">自研（内置模型）</option>
        {cliChoices.map((c) => (
          <option key={c} value={c}>{CLI_LABELS[c] || c}</option>
        ))}
      </select>
    );
  };

  /** 供应商下拉：排除 claude_cli 类型后端，与页面同清单。 */
  const providerSelect = (kind: "exec" | "review") => {
    const k = kind === "exec" ? "provider" : "reviewer_provider";
    const cur = value[k];
    return (
      <select className={PLAN_SELECT_CLASS} value={cur} disabled={saving}
        aria-label={kind === "exec" ? "执行方案的供应商" : "验收方案的供应商"}
        title="模型所属供应商；执行器后端不作为模型供应商出现"
        onChange={(e) => onChange(k, e.target.value)}>
        <option value="">（默认{exec[k].default ? `：${exec[k].default}` : ""}）</option>
        {cur && !supplierProviders.some((p) => p.name === cur) && (
          <option value={cur}>{cur}（当前值）</option>
        )}
        {supplierProviders.map((p) => (
          <option key={p.name} value={p.name}>{p.label || p.name}</option>
        ))}
      </select>
    );
  };

  /** 模型下拉：按已选供应商（模板值或默认）过滤；历史残留仍显示防误清空。 */
  const modelSelect = (kind: "exec" | "review") => {
    const mk = kind === "exec" ? "model" : "reviewer_model";
    const pk = kind === "exec" ? "provider" : "reviewer_provider";
    const chosen = value[pk] || exec[pk].default || "";
    const options = providers.find((p) => p.name === chosen)?.models || [];
    const cur = value[mk];
    return (
      <select className={PLAN_SELECT_CLASS} value={cur} disabled={saving}
        aria-label={kind === "exec" ? "执行方案的模型" : "验收方案的模型"}
        title={chosen ? "仅列当前供应商支持的模型" : "请先选择供应商"}
        onChange={(e) => onChange(mk, e.target.value)}>
        <option value="">（默认{exec[mk].default ? `：${exec[mk].default}` : ""}）</option>
        {cur && !options.includes(cur) && <option value={cur}>{cur}（当前值）</option>}
        {options.map((m) => <option key={m} value={m}>{m}</option>)}
      </select>
    );
  };

  const resetGroup = (keys: readonly (keyof StageTemplateExecView)[]) => keys.forEach(onReset);

  return (
    <section id={configId} className="rounded-lg border border-border bg-card/40">
      {/* 摘要行：与页面 ModelPlanSummary 同构，只把运行时判据换成模板口径 */}
      <div className="flex min-h-9 flex-wrap items-center gap-x-2 gap-y-1 px-2.5 py-1 text-[11px]">
        <span className="inline-flex items-center gap-1 font-semibold text-foreground/80">
          <Sparkles className="h-3.5 w-3.5 text-info" aria-hidden="true" />执行配置
        </span>
        <span className="text-fg-3" aria-hidden="true">·</span>
        <span className="inline-flex items-center gap-1">
          <span className="font-semibold text-info-text">执行</span>
          <code className="rounded bg-muted px-1 py-px text-[11px] text-foreground/80">{execText}</code>
        </span>
        <span className="text-fg-3" aria-hidden="true">·</span>
        <span className="inline-flex items-center gap-1">
          <span className="font-semibold text-emerald-700 dark:text-emerald-400">验收</span>
          <code className="rounded bg-muted px-1 py-px text-[11px] text-foreground/80">{reviewText}</code>
        </span>
        {reviewCustom && (
          <Badge tone="ok" title="模板已指定验收方案；运行时是否独立裁判由 effective_reviewer 按最终生效模型判定">
            模板定制
          </Badge>
        )}
        <Button size="xs" variant="ghost" className="ml-auto font-medium"
          onClick={() => setOpen((v) => !v)} aria-expanded={open} aria-controls={`${configId}-body`}>
          {open ? "收起配置 ⌃" : "展开配置 ⌄"}
        </Button>
      </div>

      <div id={`${configId}-body`} hidden={!open}
        className="space-y-1 border-t border-border px-2 py-1.5">
      {/* 列图例：三格下拉本身没有可见字段名，首次展开时给一次性说明，读一次即可 */}
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 border-b border-border/60 px-1 pb-1.5 text-[11px] text-fg-3">
        <Info className="h-3 w-3 shrink-0" aria-hidden />
        <span>每行三格依次：</span>
        <span className="font-medium text-fg-2">执行方式</span><span>/</span>
        <span className="font-medium text-fg-2">供应商</span><span>/</span>
        <span className="font-medium text-fg-2">模型</span>
        <span>· 「（默认…）」表示沿用阶段默认</span>
      </div>
      <ModelPlanRow label="执行方案" icon={<Sparkles className="h-3 w-3 text-info shrink-0" />}
        tone="exec"
          trailing={execCustom ? (
            <button type="button" disabled={saving} onClick={() => resetGroup(EXEC_KEYS)}
              className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[11px] text-info-text hover:bg-info-soft/40 disabled:opacity-50"
              title="清除本阶段执行方案的模板覆盖，恢复为阶段默认">
              <Undo2 className="h-2.5 w-2.5" /> 恢复默认
            </button>
          ) : undefined}>
          {modeSelect("exec")}
          <span>/</span>
          {providerSelect("exec")}
          <span>/</span>
          {modelSelect("exec")}
        </ModelPlanRow>

        <ModelPlanRow label="验收方案" icon={<Scale className="h-3 w-3 text-emerald-600 shrink-0" />}
          tone="review"
          trailing={(
            <>
              {reviewCustom && (
                <button type="button" disabled={saving} onClick={() => resetGroup(REVIEW_KEYS)}
                  className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[11px] text-emerald-700 hover:bg-emerald-500/10 disabled:opacity-50"
                  title="清除本阶段验收方案的模板覆盖，恢复为「跟随执行方案」">
                  <RotateCcw className="h-2.5 w-2.5" /> 跟随执行
                </button>
              )}
              <Badge tone={reviewCustom ? "ok" : "neutral"}
                title="模板层的验收方案；运行时的独立裁判判定见需求工作台">
                {reviewCustom ? "模板定制" : "跟随执行方案"}
              </Badge>
            </>
          )}>
          {modeSelect("review")}
          <span>/</span>
          {providerSelect("review")}
          <span>/</span>
          {modelSelect("review")}
        </ModelPlanRow>

        <p className="px-1 text-[11px] leading-5 text-fg-3">
          仅作为新需求模板播种：与阶段默认不同才会写入新需求的阶段覆盖层，
          保存后影响下一次新建的需求，不影响已有需求；改动不会改写已生成的结论。
        </p>
      </div>
    </section>
  );
}
