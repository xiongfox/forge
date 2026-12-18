import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  MessageSquareCode, Save, Undo2, Loader2, ShieldCheck, RotateCcw, Sparkles, Scale,
  ChevronDown, ChevronRight, AlertTriangle, Plus, Pencil, Trash2, Layers, UserRound,
  FileText, Puzzle, Maximize2, Minimize2, Info, Check,
} from "lucide-react";
import {
  Modal, Button, Badge, Callout, Hint, Spinner, SkillPicker, ShareScopeBadge,
} from "./ui";
import {
  api,
  type StageTemplateList, type StageTemplateEntry, type CustomStageDef,
  type ProviderInfo, type Requirement, type RoleInfo, type StageTemplateExecView,
  type StageTemplatePhaseRoleView,
} from "../lib/api";
import { SKILL_NAMES } from "../lib/skillCatalog";
import {
  CustomStageForm,
  type CustomStageFormSeed, type CustomStageFormSubmit,
} from "./CustomStageForm";
import { AcceptanceListEditor, compactAcceptance, parseAcceptance } from "./AcceptanceListEditor";
import { cn } from "../lib/utils";
import {
  parseList, joinList, parsePromptSections, initEditor, isStageDirty,
  type PromptSection, type EditorState, type DirtyState,
} from "./stageTemplateModel";
import { CLI_LABELS, executorLabel } from "../lib/stageForm";
import { CustomStagePanel } from "./CustomStagePanel";
import {
  FieldHeader, SkillField, AcceptanceField, RoleBindingField, ExecConfigField,
} from "./stageTemplateFields";
import { ModelPlanRow } from "./modelPlan/ModelPlanRow";
import { PLAN_SELECT_CLASS } from "./modelPlan/modelPlanSelect";

/**
 * 管理员阶段的「内容模板」维护弹窗（顶栏「阶段模板」一级入口 / 首页「管理默认模板」/
 * 命令面板 ⌘K；阶段定制弹窗内也可由「改默认模板」跳转）。
 *
 * 与「阶段定制（本需求 × 本阶段）」是两层配置：这里改的是系统内置阶段的「内容字段 +
 * 执行配置」（提示词 / 验收标准 / 关联技能 / 执行角色 / 执行器与模型 / 反思验收方案），且只作为
 * 「新需求模板」——创建需求时播种到该需求的覆盖层（仅写与 默认不同的字段），
 * 不影响已有需求，也不在运行时即时全局生效。
 *
 * 提示词编辑的三个友好点：
 * - **看得清关联**：每条提示词标出它挂在哪个子阶段（multi_doc 显示 role，doc 显示「整阶段」），
 *   并说明本阶段的子阶段执行顺序；
 * - **不用记语法**：占位符（`{requirement_content}` / `{inputs.x}` / `{phase.role}`）做成标签，
 *   点一下插到光标处，悬停能看到含义；
 * - **改坏当场知道**：漏掉系统注入占位符时直接标黄警告（与「阶段定制」同一套健康检查），
 *   不必等跑一次才发现能力退化。
 *
 * 管理员只能改内容字段，不能改阶段名称 / 顺序 / 类型 / 启停（那些由 sdlc.yaml 管控）；
 * 内置模板的写操作走 /api/admin/stage-templates（须管理员）；「自定义阶段」tab 则集中治理
 * 跨需求的定义，新建 / 编辑与需求内「流程编排」共用 CustomStageForm 一张表单。
 *
 * UI 约定（与全站设计系统一致）：
 * - 左侧固定阶段清单 + 右侧编辑区：清单显式编号，和首页 / 流程编排页的 01… 对齐；
 * - 保存动作固定在 Modal footer（不随长表单滚走），并统计**所有**阶段的未保存改动，
 *   避免「改了 A、切到 B 后以为没改动」而丢失编辑；
 * - 状态一律走 Badge tone / Callout tone，不手写色阶与 dark: 变体；字号 11/12/13、字重 400/500。
 */

/* ---- 内置模板编辑区的排版常量；自定义阶段的新建 / 编辑表单已移到 CustomStageForm ----
   注意 cn() 只做字符串拼接、不做 tailwind-merge，所以这里刻意不叠加 Input / Textarea
   基础组件的默认类（text-sm 会与 text-[12px] 抢优先级）。 */
const EDITOR_BOX =
  "w-full rounded-lg border border-input bg-card p-3 text-[12px] font-mono leading-5 " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring resize-y";
const SUBTLE_BTN =
  "inline-flex min-h-6 items-center justify-center rounded-md px-2 py-1 text-[11px] " +
  "text-fg-3 transition-colors duration-150 hover:bg-muted hover:text-foreground";

/**
 * 四个编辑字段（提示词 / 关联技能 / 绑定角色 / 执行配置）共用的区块头。
 *
 * 统一「图标 + 标题 + 定制状态 + 补充信息」的排版骨架，让四个字段在同一弹窗里
 * 读起来是一套语言；右侧 actions 留给「恢复默认 / 展开」等操作。状态一律用
 * Badge tone 表达（不只靠颜色），字号固定 11/12/13。
 */

export function StageTemplateAdminDialog({
  open, onClose, providers = [], currentRequirementId, currentRequirementName,
}: {
  open: boolean;
  onClose: () => void;
  /** 供应商 / 模型清单：与流程编排页同源，保证两处「新建阶段」用同一套下拉 */
  providers?: ProviderInfo[];
  /** 当前选中需求：治理台是全局弹窗，靠它给「仅当前需求」提供自动绑定上下文 */
  currentRequirementId?: string;
  currentRequirementName?: string;
}) {
  const [data, setData] = useState<StageTemplateList | null>(null);
  const [tab, setTab] = useState<"templates" | "custom">("templates");
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [editors, setEditors] = useState<Record<string, EditorState>>({});
  const [dirties, setDirties] = useState<Record<string, DirtyState>>({});
  const [saving, setSaving] = useState(false);
  /** 每条提示词的展开状态（key → 是否展开）；切换阶段 / 重新加载时按「有定制先展开」重置 */
  const [openPrompts, setOpenPrompts] = useState<Record<string, boolean>>({});
  /** 放大编辑态（key → 是否用大编辑区）：近万字提示词在 160px 小框里逐行改很痛苦，可临时放大。 */
  const [widePrompts, setWidePrompts] = useState<Record<string, boolean>>({});
  /** textarea 引用：插入占位符时要拿到光标位置 */
  const promptRefs = useRef<Record<string, HTMLTextAreaElement | null>>({});
  /** 各提示词最后一次的光标 / 选区（没有记录时按「追加到末尾」处理） */
  const caretRef = useRef<Record<string, { start: number; end: number }>>({});
  /** 内置角色清单（执行配置的角色绑定用；中文 label 展示） */
  const [roleList, setRoleList] = useState<RoleInfo[]>([]);

  useEffect(() => {
    if (!open) return;
    api.getRoles().then((d) => setRoleList(d.roles || [])).catch(() => setRoleList([]));
  }, [open]);

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      const d = await api.getStageTemplates();
      setData(d);
      const e: Record<string, EditorState> = {};
      const di: Record<string, DirtyState> = {};
      for (const s of d.stages) {
        const init = initEditor(s);
        e[s.stage_id] = init.editor;
        di[s.stage_id] = init.dirty;
      }
      setEditors(e);
      setDirties(di);
      setSelected((prev) => prev ?? d.stages[0]?.stage_id ?? null);
    } catch (e2) {
      setErr((e2 as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const stage = useMemo(
    () => data?.stages.find((s) => s.stage_id === selected) ?? null,
    [data, selected]
  );
  const editor = selected ? editors[selected] : undefined;
  const dirty = selected ? dirties[selected] : undefined;

  // 展开策略：有定制的先展开（用户最可能就是要改的那几条），否则默认展开第一条。
  useEffect(() => {
    if (!stage) return;
    const hasCustom = stage.prompts.some((p) => p.customized);
    const next: Record<string, boolean> = {};
    stage.prompts.forEach((p, i) => {
      next[p.key] = hasCustom ? p.customized : i === 0;
    });
    setOpenPrompts(next);
  }, [stage]);

  const setPromptVal = (key: string, val: string) => {
    if (!selected) return;
    setEditors((p) => ({
      ...p,
      [selected]: { ...p[selected], prompts: { ...p[selected].prompts, [key]: val } },
    }));
    setDirties((p) => ({
      ...p,
      [selected]: { ...p[selected], prompts: { ...p[selected].prompts, [key]: true } },
    }));
  };
  const setAcceptanceField = (items: string[]) => {
    if (!selected) return;
    setEditors((p) => ({ ...p, [selected]: { ...p[selected], acceptance: items } }));
    setDirties((p) => ({ ...p, [selected]: { ...p[selected], acceptance: true } }));
  };
  const setSkillsField = (val: string) => {
    if (!selected) return;
    setEditors((p) => ({ ...p, [selected]: { ...p[selected], skills: val } }));
    setDirties((p) => ({ ...p, [selected]: { ...p[selected], skills: true } }));
  };
  /** 执行配置字段：字符串 ""=沿用默认（保存时转 null=清除模板覆盖）；roles 空数组=沿用默认 */
  const setExecField = <K extends keyof EditorState["exec"]>(k: K, v: EditorState["exec"][K]) => {
    if (!selected) return;
    setEditors((p) => ({
      ...p, [selected]: { ...p[selected], exec: { ...p[selected].exec, [k]: v } },
    }));
    setDirties((p) => ({ ...p, [selected]: { ...p[selected], exec: true } }));
  };
  /** 恢复默认 = 清除模板覆盖（"" / []），播种时与默认比对后自然不写入 */
  const resetExecField = (k: keyof EditorState["exec"]) =>
    setExecField(k, (k === "roles" ? [] : "") as never);
  const resetPrompt = (key: string, def: string) => setPromptVal(key, def);
  const resetSkillsField = (def: string[]) => setSkillsField(joinList(def));

  /** 记住光标 / 选区：点占位符标签时 textarea 会失焦，但真实光标位置要留住。 */
  const rememberCaret = (key: string) => (e: React.SyntheticEvent<HTMLTextAreaElement>) => {
    const el = e.currentTarget;
    caretRef.current[key] = { start: el.selectionStart, end: el.selectionEnd };
  };

  /**
   * 把占位符插到光标处。从未在该输入框里定位过光标（如刚展开就点标签）时追加到末尾——
   * 直接读 `selectionStart` 会拿到 0，占位符会莫名其妙跑到正文最前面。
   */
  const insertToken = (key: string, token: string) => {
    const cur = editor?.prompts[key] ?? "";
    const caret = caretRef.current[key];
    const start = caret ? caret.start : cur.length;
    const end = caret ? caret.end : cur.length;
    setPromptVal(key, cur.slice(0, start) + token + cur.slice(end));
    const after = start + token.length;
    caretRef.current[key] = { start: after, end: after };
    requestAnimationFrame(() => {
      const node = promptRefs.current[key];
      if (!node) return;
      node.focus();
      node.setSelectionRange(after, after);
    });
  };

  /** 章节跳转：光标落在标题行首并按行高把该节滚到视野中部；同时更新记忆光标，随后插占位符不会跳回旧位置。 */
  const jumpToSection = (key: string, offset: number) => {
    const node = promptRefs.current[key];
    if (!node) return;
    node.focus();
    node.setSelectionRange(offset, offset);
    // leading-5 = 20px；textarea 没有按行定位的原生 API，按前置换行数估算滚动位置
    const line = node.value.slice(0, offset).split("\n").length - 1;
    node.scrollTop = Math.max(0, line * 20 - node.clientHeight / 2);
    caretRef.current[key] = { start: offset, end: offset };
  };

  /** 脏阶段按**全量**统计：编辑状态是按阶段存的，只看当前阶段会让人误以为改动已消失。 */
  const dirtyStageIds = useMemo(
    () => Object.entries(dirties).filter(([, d]) => isStageDirty(d)).map(([id]) => id),
    [dirties],
  );

  const doSave = async () => {
    if (!dirtyStageIds.length) return;
    setSaving(true);
    setErr("");
    try {
      // 一次「保存」提交所有被改过的阶段，避免切阶段后残留的编辑被无声丢弃。
      for (const id of dirtyStageIds) {
        const s = data?.stages.find((x) => x.stage_id === id);
        const ed = editors[id];
        const dt = dirties[id];
        if (!s || !ed || !dt) continue;
        const patch: Parameters<typeof api.saveStageTemplate>[1] = {};
        const promptsPatch: Record<string, string> = {};
        for (const p of s.prompts) {
          if (dt.prompts[p.key]) promptsPatch[p.key] = ed.prompts[p.key] ?? "";
        }
        if (Object.keys(promptsPatch).length) patch.prompts = promptsPatch;
        // 列表型字段：只要被改动就整体写入（含被改回默认=撤销定制）；未改动的字段不传。
        // 验收标准先丢弃编辑过程中留下的空项，避免把空条款写进模板。
        if (dt.acceptance) patch.acceptance = compactAcceptance(ed.acceptance);
        if (dt.skills) patch.skills = parseList(ed.skills);
        // 执行角色 + 执行配置 + 反思验收方案："" / [] 转显式 null（=清除模板覆盖）；未设置字段不传
        if (dt.exec) {
          patch.roles = ed.exec.roles.length ? [...ed.exec.roles] : null;
          // 子阶段绑定整体替换：空 map = 清除全部绑定（null）；doc 阶段恒为 {} → null（no-op）
          patch.phase_roles = Object.keys(ed.exec.phase_roles).length
            ? { ...ed.exec.phase_roles } : null;
          patch.execution_mode = ed.exec.execution_mode || null;
          patch.shell_cli = ed.exec.shell_cli || null;
          patch.provider = ed.exec.provider || null;
          patch.model = ed.exec.model || null;
          patch.reviewer_execution_mode = ed.exec.reviewer_execution_mode || null;
          patch.reviewer_shell_cli = ed.exec.reviewer_shell_cli || null;
          patch.reviewer_provider = ed.exec.reviewer_provider || null;
          patch.reviewer_model = ed.exec.reviewer_model || null;
        }
        try {
          await api.saveStageTemplate(id, patch);
        } catch (e2) {
          throw new Error(`阶段「${s.name}」保存失败：${(e2 as Error).message}`);
        }
      }
      await load();
    } catch (e2) {
      setErr((e2 as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const doReset = async () => {
    if (!selected || !stage) return;
    // 清空整阶段模板是破坏性操作：二次确认，并明确只影响新需求。
    if (!window.confirm(
      `确定清空「${stage.name}」的全部模板定制，恢复为 默认？\n` +
      `仅影响之后新建的需求，已有需求不变。`
    )) return;
    setSaving(true);
    setErr("");
    try {
      await api.deleteStageTemplate(selected);
      await load();
    } catch (e2) {
      setErr((e2 as Error).message);
    } finally {
      setSaving(false);
    }
  };

  /** 子阶段执行顺序：让「这些提示词是怎么串起来的」一眼可见（保持连续文本，便于检索与测试）。 */
  const phaseOrder = (stage?.prompts ?? [])
    .map((p) => p.label.replace(/^子阶段 · /, ""))
    .join(" → ");

  /** 模板层接口只返回「默认值 / 模板值」，没有 config/skills 全量清单（后端只做内容 diff，
   *  不校验技能名）。候选 = 内置技能目录（lib/skillCatalog.ts，来自各 SKILL.md 的摘要）
   *  + 各阶段默认 / 已写入的模板值。零后端改动，且如实标注「模板层不校验」，
   *  不假装具备需求级 override 的有效性校验能力。 */
  const knownSkills = useMemo(() => {
    const set = new Set<string>(SKILL_NAMES);
    for (const s of data?.stages ?? []) {
      for (const x of s.skills.default ?? []) if (x) set.add(x);
      for (const x of s.skills.template ?? []) if (x) set.add(x);
    }
    return [...set].sort();
  }, [data]);

  /** 固定的 footer：保存不再被数个 160px 文本框推到滚动区最底部。 */
  const footer = tab === "templates" && stage && editor && dirty ? (
    <>
      <span className="mr-auto text-[11px] text-fg-3" aria-live="polite">
        {dirtyStageIds.length
          ? `有未保存的改动 · ${dirtyStageIds.length} 个阶段`
          : "内容已是最新 · 改动仅影响新创建的需求"}
      </span>
      {stage.customized && (
        <Button size="sm" variant="ghost" onClick={doReset} disabled={saving}
          title="清空本阶段全部模板，恢复为 默认（需二次确认）">
          <RotateCcw className="h-3.5 w-3.5" /> 恢复默认
        </Button>
      )}
      <Button size="sm" variant="primary" onClick={doSave} disabled={saving || !dirtyStageIds.length}>
        {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
        保存
      </Button>
    </>
  ) : undefined;

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="阶段模板管理"
      description="系统内置阶段的内容模板仅作为新需求模板，不影响已有需求；自定义阶段由创建人维护，其它需求「关联」时拷贝独立副本，改动互不影响。"
      width="max-w-4xl"
      footer={footer}
    >
      <div className="space-y-4">
        {/* 作用域说明：只讲这一屏最容易被误解的边界，其余细节留在 description 与字段旁 */}
        <Callout tone="info" icon={<ShieldCheck className="h-4 w-4" />}>
          <Badge tone="brand">仅管理员</Badge>{" "}
          内置模板只在新需求创建时播种；自定义阶段是各需求的实际定义，编辑与删除由创建人负责。
        </Callout>

        {/* 分段控件：两套任务的入口，选中态靠「抬起的白卡」表达，与左侧列表的色底选中刻意区分 */}
        <div role="tablist" aria-label="阶段模板管理视图"
          className="flex w-fit items-center gap-1 rounded-lg border border-border bg-muted/40 p-1">
          {(["templates", "custom"] as const).map((t) => (
            <button
              key={t}
              type="button"
              role="tab"
              aria-selected={tab === t}
              onClick={() => setTab(t)}
              className={cn(
                "rounded-md px-3 py-1.5 text-[12px] font-medium transition-colors duration-150",
                tab === t
                  ? "bg-card text-foreground shadow-sm"
                  : "text-fg-3 hover:text-foreground",
              )}
            >
              {t === "templates" ? "内置模板" : "自定义阶段"}
            </button>
          ))}
        </div>

        {/* templates 的加载态 / 错误态不串到 custom 视图：两个 tab 各管各的数据源 */}
        {loading && tab === "templates" && (
          <div className="flex items-center gap-2 py-4 text-[12px] text-fg-3" role="status">
            <Spinner /> 加载阶段模板…
          </div>
        )}
        {err && tab === "templates" && (
          <Callout tone="bad" icon={<AlertTriangle className="h-4 w-4" />}>{err}</Callout>
        )}
        {tab === "templates" && data && data.stages.length === 0 && !loading && (
          <Callout tone="info" icon={<Layers className="h-4 w-4" />}>
            暂无内置阶段模板，请检查阶段目录配置。
          </Callout>
        )}

        {tab === "templates" && data && data.stages.length > 0 && (
          // 左侧固定清单 + 右侧编辑区：清单不会随右侧长表单滚走，切换阶段始终一步可达。
          <div className="grid gap-4 md:grid-cols-[190px_minmax(0,1fr)] md:items-start">
            <nav aria-label="选择内置阶段" className="min-w-0 md:sticky md:top-0 md:self-start">
              <div className="mb-1.5 px-2 text-[11px] text-fg-3">内置阶段 · {data.stages.length} 个</div>
              <div className="space-y-0.5">
                {data.stages.map((s, i) => {
                  const active = selected === s.stage_id;
                  return (
                    <button
                      key={s.stage_id}
                      type="button"
                      aria-current={active ? "true" : undefined}
                      aria-label={`第 ${i + 1} 个阶段 ${s.name}${s.customized ? "，已定制" : ""}`}
                      onClick={() => setSelected(s.stage_id)}
                      style={{ borderLeftColor: active ? "var(--brand)" : "transparent" }}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-lg border-l-2 py-2 pl-2 pr-2 text-left transition-colors duration-150",
                        active
                          ? "bg-info-soft text-info-text"
                          : "text-fg-2 hover:bg-muted hover:text-foreground",
                      )}
                    >
                      <span className="shrink-0 font-mono text-[11px] text-fg-3">
                        {String(i + 1).padStart(2, "0")}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-[12px] font-medium">{s.name}</span>
                      {s.customized && <Badge tone="warn">定制</Badge>}
                    </button>
                  );
                })}
              </div>
              <Hint className="mt-2 px-2">顺序与流程编排页一致；名称、顺序与类型由系统管控。</Hint>
            </nav>

            {stage && editor && dirty && (
              <div className="min-w-0 rounded-xl border border-border bg-card shadow-sm">
                <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5">
                  <MessageSquareCode className="h-4 w-4 text-brand" aria-hidden />
                  <span className="text-[13px] font-medium text-foreground">{stage.name}</span>
                  {stage.customized
                    ? <Badge tone="warn">已定制模板</Badge>
                    : <Badge tone="neutral">沿用 默认</Badge>}
                  <span className="ml-auto text-[11px] text-fg-3">
                    {stage.kind === "multi_doc" ? "多角色文档" : "单文档"}
                  </span>
                </div>

                <div className="space-y-5 px-4 py-3">
                  {/* 提示词 */}
                  <section className="space-y-2">
                    <FieldHeader
                      icon={<FileText className="h-3.5 w-3.5" />}
                      title="提示词"
                      customized={stage.prompts.some((p) => p.customized)}
                      meta={stage.kind === "multi_doc"
                        ? `${stage.prompts.length} 个子阶段 · 按 ${phaseOrder || "—"} 顺序执行`
                        : "整阶段一条主提示词"}
                      actions={stage.prompts.length > 1 ? (
                        <>
                          <button type="button" className={SUBTLE_BTN}
                            onClick={() => setOpenPrompts(
                              Object.fromEntries(stage.prompts.map((p) => [p.key, true])))}>
                            全部展开
                          </button>
                          <button type="button" className={SUBTLE_BTN}
                            onClick={() => setOpenPrompts(
                              Object.fromEntries(stage.prompts.map((p) => [p.key, false])))}>
                            全部收起
                          </button>
                        </>
                      ) : undefined}
                    />
                    <Hint>
                      {stage.kind === "multi_doc"
                        ? "每条提示词只在其对应的子阶段执行时生效，后序子阶段可以用 {phase.前序角色} 引用前序产出。"
                        : "运行到该阶段时，这段提示词整段生效。"}
                      占位符点下方标签即可插入，运行时会被替换成实际内容。
                    </Hint>

                    {stage.prompts.map((p) => {
                      const opened = !!openPrompts[p.key];
                      const val = editor.prompts[p.key] ?? "";
                      const sections = parsePromptSections(val);
                      const panelId = `stage-prompt-${stage.stage_id}-${p.key}`;
                      return (
                        <div
                          key={p.key}
                          className={cn(
                            "rounded-lg border bg-muted/40 transition-colors duration-150",
                            p.health?.degraded ? "border-warn-line" : "border-border",
                          )}
                        >
                          <div className="flex flex-wrap items-center gap-2 px-3 py-2">
                            <button
                              type="button"
                              aria-expanded={opened}
                              aria-controls={panelId}
                              onClick={() => setOpenPrompts((o) => ({ ...o, [p.key]: !opened }))}
                              className="flex min-w-0 items-center gap-1.5 text-left"
                              title={opened ? "收起" : "展开编辑"}
                            >
                              {opened
                                ? <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-3" aria-hidden />
                                : <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-3" aria-hidden />}
                              <span className="truncate text-[12px] font-medium text-foreground">{p.label}</span>
                              {p.role && (
                                <code
                                  className="shrink-0 rounded bg-card px-1.5 py-0.5 font-mono text-[11px] text-fg-3"
                                  title="提示词存储键 / 子阶段角色名"
                                >
                                  {p.role}
                                </code>
                              )}
                            </button>
                            {p.customized
                              ? <Badge tone="brand">已定制</Badge>
                              : <span className="shrink-0 text-[11px] text-fg-3">沿用默认</span>}
                            {p.health?.degraded && (
                              <span role="img" aria-label="提示词健康检查未通过"
                                title={p.health.warning || "缺少系统注入占位符"}
                                className="shrink-0 text-warn-text">
                                <AlertTriangle className="h-3.5 w-3.5" />
                              </span>
                            )}
                            <div className="ml-auto flex shrink-0 items-center gap-1.5">
                              {/* 字数 / 行数常驻标题栏：折叠时也能判断体量，且只显示一次（不再在正文与占位符行重复） */}
                              <span className="whitespace-nowrap tabular-nums text-[11px] text-fg-3"
                                title="本条提示词字数与行数">
                                {val.length.toLocaleString("zh-CN")} 字 · {val.split("\n").length} 行
                              </span>
                              {opened && (
                                <button type="button" className={SUBTLE_BTN}
                                  onClick={() => setWidePrompts((w) => ({ ...w, [p.key]: !w[p.key] }))}
                                  aria-label={widePrompts[p.key] ? `还原编辑 ${p.label}` : `放大编辑 ${p.label}`}
                                  title={widePrompts[p.key] ? "还原编辑区高度" : "放大编辑区，长提示词更好改"}>
                                  {widePrompts[p.key]
                                    ? <Minimize2 className="h-3.5 w-3.5" aria-hidden />
                                    : <Maximize2 className="h-3.5 w-3.5" aria-hidden />}
                                  <span className="ml-1">{widePrompts[p.key] ? "还原" : "放大"}</span>
                                </button>
                              )}
                              {p.template_prompt != null && (
                                <Button size="sm" variant="ghost"
                                  onClick={() => resetPrompt(p.key, p.default_prompt)}
                                  disabled={saving} title="恢复 默认">
                                  <Undo2 className="h-3.5 w-3.5" /> 恢复默认
                                </Button>
                              )}
                            </div>
                          </div>

                          {opened && (
                            <div id={panelId} className="space-y-2 px-3 pb-3">
                              {p.health?.degraded && (
                                <Callout tone="warn" icon={<AlertTriangle className="h-3.5 w-3.5" />}>
                                  {/* warning 文案里已经点了缺失的占位符名字，不再重复列一遍 */}
                                  {p.health.warning
                                    || `缺少系统注入占位符：${(p.health.missing_placeholders || []).join("、")}，相关能力会静默失效，建议恢复默认。`}
                                </Callout>
                              )}
                              {/* 近万字提示词按 Markdown 标题做章节导航：点击把光标与视口一起定位到该节，
                                  比在原文里拖滚动条找段落快；无标题的短提示词不显示这条，避免噪音。 */}
                              {sections.length > 0 && (
                                <div className="flex items-center gap-2">
                                  <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto thin-scroll rounded-lg border border-border bg-card px-2 py-1.5">
                                    <span className="shrink-0 text-[11px] text-fg-3">章节</span>
                                    {sections.map((sec, i) => (
                                      <button
                                        key={`${sec.offset}-${i}`}
                                        type="button"
                                        onClick={() => jumpToSection(p.key, sec.offset)}
                                        title={`跳到「${sec.title}」（第 ${sec.offset} 字）`}
                                        className="shrink-0 rounded-full border border-border px-2 py-0.5 text-[11px] text-fg-2 transition-colors duration-150 hover:border-brand hover:text-brand"
                                      >
                                        {i + 1}. {sec.title.length > 14 ? `${sec.title.slice(0, 14)}…` : sec.title}
                                      </button>
                                    ))}
                                  </div>
                                </div>
                              )}
                              <textarea
                                ref={(el) => { promptRefs.current[p.key] = el; }}
                                value={val}
                                onChange={(e) => setPromptVal(p.key, e.target.value)}
                                onSelect={rememberCaret(p.key)}
                                onKeyUp={rememberCaret(p.key)}
                                aria-label={`提示词：${p.label}`}
                                className={cn(EDITOR_BOX, widePrompts[p.key] ? "min-h-[420px]" : "min-h-[160px]")}
                                spellCheck={false}
                              />
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="text-[11px] text-fg-3">插入占位符</span>
                                {(stage.placeholders ?? []).map((ph) => (
                                  <button
                                    key={ph.token}
                                    type="button"
                                    title={ph.desc}
                                    aria-label={`插入占位符 ${ph.token}：${ph.desc}`}
                                    onClick={() => insertToken(p.key, ph.token)}
                                    className="inline-flex min-h-6 items-center gap-0.5 rounded-full border border-border bg-card px-2.5 py-0.5 font-mono text-[11px] text-fg-2 transition-colors duration-150 hover:border-brand hover:text-brand"
                                  >
                                    <Plus className="h-3 w-3" aria-hidden />
                                    {ph.token}
                                  </button>
                                ))}
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </section>

                  {/* 验收标准：逐项结构化编辑，与需求级「阶段定制」/「新建阶段」同一套组件 */}
                  <AcceptanceField
                    value={editor.acceptance}
                    defaultValue={stage.acceptance.default}
                    customized={stage.acceptance.customized}
                    onChange={setAcceptanceField}
                    onReset={() => setAcceptanceField([...stage.acceptance.default])}
                    saving={saving}
                  />
                  <SkillField
                    value={editor.skills}
                    defaultValue={stage.skills.default}
                    customized={stage.skills.customized}
                    available={knownSkills}
                    onChange={setSkillsField}
                    onReset={() => resetSkillsField(stage.skills.default)}
                    saving={saving}
                  />
                  {stage.exec && (
                    <>
                      <RoleBindingField
                        stage={stage}
                        value={editor.exec.roles}
                        phaseValues={editor.exec.phase_roles}
                        phaseRoles={stage.phase_roles ?? null}
                        roleList={roleList}
                        saving={saving}
                        onChange={(v) => setExecField("roles", v)}
                        onPhaseChange={(key, role) => {
                          const next = { ...editor.exec.phase_roles };
                          if (role) next[key] = role; else delete next[key];
                          setExecField("phase_roles", next);
                        }}
                        onReset={() => resetExecField(stage.phase_roles ? "phase_roles" : "roles")}
                      />
                      <ExecConfigField
                        stage={stage}
                        value={editor.exec}
                        providers={providers}
                        saving={saving}
                        onChange={setExecField}
                        onReset={resetExecField}
                      />
                    </>
                  )}
                </div>
              </div>
            )}
          </div>
        )}
        {tab === "custom" && (
          <CustomStagePanel
            providers={providers}
            currentRequirementId={currentRequirementId}
            currentRequirementName={currentRequirementName}
          />
        )}
      </div>
    </Modal>
  );
}

/** 关联技能：与需求级「阶段定制」共用 SkillPicker，不再让管理员手打目录名。
 *  editor.skills 仍是换行分隔的字符串（保存逻辑不变），这里只做数组 ↔ 文本转换。 */

/** 「阶段模板管理 → 自定义阶段」治理台：跨需求列出全部定义，支持新建 / 查看 / 编辑 / 删除。
 *  写操作走各源需求的接口（创建 = 当前需求上下文；编辑 / 删除仅创建人），这里只做集中治理。
 *
 *  与「需求 → 流程编排」的「新建阶段」共用 CustomStageForm 一张表单卡片：
 *  同一套字段 / 控件 / 校验 / 文案，且都展开在各自工具条正下方。表单不再收集
 *  「归属需求」——治理台把 App 当前选中的需求作为绑定上下文；未选中需求时
 *  仍需一个宿主来存放私有 / 共享定义，取需求列表首项（用户不感知）。 */
