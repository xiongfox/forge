import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  MessageSquareCode, Save, Undo2, Loader2, ShieldCheck, RotateCcw, Sparkles, Scale,
  ChevronDown, ChevronRight, AlertTriangle, Plus, Pencil, Trash2, Layers, UserRound,
  FileText, Puzzle, Maximize2, Minimize2, Info, X, Check,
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
import { CLI_LABELS, executorLabel } from "../lib/stageForm";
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
const SELECT_BOX =
  "h-8 w-full rounded-lg border border-input bg-card px-2.5 text-[12px] " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring";
const SECTION_TITLE = "text-[12px] font-medium text-foreground";

/**
 * 四个编辑字段（提示词 / 关联技能 / 绑定角色 / 执行配置）共用的区块头。
 *
 * 统一「图标 + 标题 + 定制状态 + 补充信息」的排版骨架，让四个字段在同一弹窗里
 * 读起来是一套语言；右侧 actions 留给「恢复默认 / 展开」等操作。状态一律用
 * Badge tone 表达（不只靠颜色），字号固定 11/12/13。
 */
function FieldHeader({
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

/** 技能名 / 验收条款都只按换行分隔：中文条款里的逗号是句内标点，不能当分隔符。 */
function parseList(raw: string): string[] {
  return parseAcceptance(raw);
}
function joinList(arr: string[] | null): string {
  return (arr ?? []).join("\n");
}

/** 提示词里的 Markdown 一级标题：内置模板普遍用它分节，近万字文本靠它做跳转锚点。 */
export type PromptSection = { title: string; offset: number };

export function parsePromptSections(text: string): PromptSection[] {
  const out: PromptSection[] = [];
  let offset = 0;
  let inFence = false;
  for (const line of text.split("\n")) {
    // 提示词里常带 YAML / 代码样例，围栏内的 '#' 是注释而不是章节
    if (/^\s*```/.test(line)) inFence = !inFence;
    else if (!inFence) {
      const m = /^#{1,6}[ \t]+(.+)$/.exec(line);
      // offset 落在 '#' 上：跳转时标题行可见，上下文从标题开始读
      if (m) out.push({ title: m[1].trim(), offset });
    }
    offset += line.length + 1;
  }
  return out;
}

interface EditorState {
  prompts: Record<string, string>;
  /** 验收标准保持数组：编辑中的空项要能留在界面上，不能被字符串往返过滤掉 */
  acceptance: string[];
  skills: string;
  /** 执行角色 + 执行配置 + 反思验收方案：字符串 ""=沿用默认；roles []=沿用默认；
   *  phase_roles {}=全部沿用子阶段默认（multi_doc 专属，doc 恒为 {}） */
  exec: {
    roles: string[];
    phase_roles: Record<string, string>;
    execution_mode: string;
    shell_cli: string;
    provider: string;
    model: string;
    reviewer_execution_mode: string;
    reviewer_shell_cli: string;
    reviewer_provider: string;
    reviewer_model: string;
  };
}
interface DirtyState {
  prompts: Record<string, boolean>;
  acceptance: boolean;
  skills: boolean;
  exec: boolean;
}

function initEditor(stage: StageTemplateEntry): { editor: EditorState; dirty: DirtyState } {
  const prompts: Record<string, string> = {};
  const pdirty: Record<string, boolean> = {};
  stage.prompts.forEach((p) => {
    prompts[p.key] = p.template_prompt ?? p.default_prompt;
    pdirty[p.key] = false;
  });
  const ex = stage.exec;
  return {
    editor: {
      prompts,
      acceptance: [...(stage.acceptance.template ?? stage.acceptance.default ?? [])],
      skills: joinList(stage.skills.template ?? stage.skills.default),
      exec: {
        // 模板值优先；null / undefined = 未定制 → ""（沿用默认）
        roles: ex ? [...(ex.roles.template ?? [])] : [],
        // 子阶段绑定（multi_doc）：只取有模板值的键；空 = 全部沿用子阶段默认
        phase_roles: Object.fromEntries(
          Object.entries(stage.phase_roles ?? {})
            .filter(([, v]) => v.template)
            .map(([k, v]) => [k, v.template as string]),
        ),
        execution_mode: ex?.execution_mode.template ?? "",
        shell_cli: ex?.shell_cli.template ?? "",
        provider: ex?.provider.template ?? "",
        model: ex?.model.template ?? "",
        reviewer_execution_mode: ex?.reviewer_execution_mode.template ?? "",
        reviewer_shell_cli: ex?.reviewer_shell_cli.template ?? "",
        reviewer_provider: ex?.reviewer_provider.template ?? "",
        reviewer_model: ex?.reviewer_model.template ?? "",
      },
    },
    dirty: { prompts: pdirty, acceptance: false, skills: false, exec: false },
  };
}

function isStageDirty(d: DirtyState | undefined): boolean {
  if (!d) return false;
  return Object.values(d.prompts).some(Boolean) || d.acceptance || d.skills || d.exec;
}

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
function SkillField({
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
function AcceptanceField({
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
function RoleBindingField({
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
function ExecConfigField({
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

/** 「阶段模板管理 → 自定义阶段」治理台：跨需求列出全部定义，支持新建 / 查看 / 编辑 / 删除。
 *  写操作走各源需求的接口（创建 = 当前需求上下文；编辑 / 删除仅创建人），这里只做集中治理。
 *
 *  与「需求 → 流程编排」的「新建阶段」共用 CustomStageForm 一张表单卡片：
 *  同一套字段 / 控件 / 校验 / 文案，且都展开在各自工具条正下方。表单不再收集
 *  「归属需求」——治理台把 App 当前选中的需求作为绑定上下文；未选中需求时
 *  仍需一个宿主来存放私有 / 共享定义，取需求列表首项（用户不感知）。 */
function CustomStagePanel({
  providers, currentRequirementId = "", currentRequirementName,
}: {
  providers: ProviderInfo[];
  currentRequirementId?: string;
  currentRequirementName?: string;
}) {
  const [defs, setDefs] = useState<CustomStageDef[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  /** 新建 / 编辑共用一张表单卡片（mode=null 即收起）。formKey 每次打开递增，
   *  换一条定义编辑或改成「关联副本」时组件重新挂载，不会残留上一次的输入。 */
  const [formMode, setFormMode] = useState<"create" | "edit" | null>(null);
  const [formKey, setFormKey] = useState(0);
  const [formSeed, setFormSeed] = useState<CustomStageFormSeed | undefined>();
  const [editingDef, setEditingDef] = useState<CustomStageDef | null>(null);
  // 宿主需求清单按需拉取（仅当没有当前选中需求时兜底），避免打开治理台就多一个请求
  const [reqs, setReqs] = useState<Requirement[]>([]);
  const [reqsLoading, setReqsLoading] = useState(false);
  /** 请求路径上的需求 id：优先当前选中需求，否则用列表首项作宿主（不暴露给表单）。 */
  const hostRequirementId = currentRequirementId || reqs[0]?.id || "";

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      setDefs(await api.listCustomStageDefs());
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const closeForm = () => {
    setFormMode(null);
    setFormSeed(undefined);
    setEditingDef(null);
    setErr("");
  };

  const openCreate = () => {
    setFormSeed(undefined);
    setEditingDef(null);
    setFormKey((k) => k + 1);
    setFormMode("create");
    setSelected(null);
    setErr("");
    setReqsLoading(true);
    void (async () => {
      try {
        setReqs(await api.listRequirements());
      } catch {
        setReqs([]);
        setErr("需求列表加载失败，请在左侧选中一个需求后重试");
      } finally {
        setReqsLoading(false);
      }
    })();
  };

  const startEdit = (d: CustomStageDef) => {
    const def = d.definition || {};
    setFormSeed({
      id: d.id,
      name: def.name || d.name || "",
      order: def.order ?? 999,
      kind: def.kind || d.kind || "doc",
      execution_mode: def.execution_mode || "",
      provider: def.provider || d.provider || "",
      model: def.model || d.model || "",
      prompt: def.prompt || "",
      acceptance: def.acceptance || [],
      skills: def.skills || [],
      // 多角色能力已下线：子阶段不再回填，只传数量用于「保存后收敛为单文档」警示
      legacyPhaseCount: ((def.phases || []) as unknown[]).length,
      // 顶层 scope 是治理台列表的主口径，definition 里的只是副本（旧数据可能缺失）
      shared: def.shared ?? d.shared,
      shared_scope: def.shared_scope ?? d.shared_scope,
    });
    setEditingDef(d);
    setFormKey((k) => k + 1);
    setFormMode("edit");
    setSelected(null);
    setErr("");
  };

  /** 表单只产出 payload，写库 / 刷新由治理台决定：创建 = 写入当前需求上下文（无则取首个
   *  需求作宿主，仅是实现细节、不暴露给用户），编辑 = 写回该定义的源需求。 */
  const submitForm = async (v: CustomStageFormSubmit) => {
    if (formMode === "create" && !hostRequirementId) {
      setErr("未找到可绑定的需求，请先在左侧选中一个需求后重试");
      return;
    }
    setSaving(true);
    setErr("");
    try {
      if (formMode === "edit" && editingDef) {
        await api.updateCustomStage(editingDef.requirement_id, editingDef.id, v.payload);
      } else {
        await api.createCustomStage(hostRequirementId, v.payload);
      }
      closeForm();
      await load();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const remove = async (d: CustomStageDef) => {
    if (!window.confirm(
      `确定删除需求「${d.source_requirement_name}」下的自定义阶段「${d.name}」？\n` +
      `该定义会被移除（已有产出文档保留）；仅创建人可执行。`
    )) return;
    try {
      await api.deleteCustomStage(d.requirement_id, d.id);
      if (selected === d.id) setSelected(null);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  /** 一级入口常驻：空库时更要能新建，所以工具条与表单不随列表空态一起消失。
   *  表单与流程编排页共用 CustomStageForm，展开位置、字段、文案完全一致。 */
  const formSection = (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="primary" onClick={openCreate} disabled={!!formMode}>
          <Plus className="h-3.5 w-3.5" /> 新建阶段
        </Button>
        <span className="text-[11px] text-fg-3">
          归属按当前需求自动绑定；私有 / 共享定义可在任意需求的「复用阶段」复制选用
        </span>
        {defs && defs.length > 0 && (
          <span className="ml-auto text-[11px] text-fg-3">共 {defs.length} 个定义</span>
        )}
      </div>

      {formMode && (
        <CustomStageForm
          key={formKey}
          mode={formMode}
          requirementId={currentRequirementId}
          requirementName={currentRequirementName}
          hasCurrentRequirement={!!currentRequirementId}
          providers={providers}
          defaultOrder={999}
          seed={formSeed}
          busy={saving || (!currentRequirementId && reqsLoading)}
          error={err}
          onCancel={closeForm}
          onSubmit={(v) => void submitForm(v)}
        />
      )}
    </>
  );


  return (
    <div className="space-y-3">
      {/* 表单打开时错误显示在表单内部（紧挨提交按钮），列表加载错误才落在顶部 */}
      {err && !formMode && <Callout tone="bad" icon={<AlertTriangle className="h-4 w-4" />}>{err}</Callout>}
      {formSection}
      {loading ? (
        <div className="flex items-center gap-2 py-4 text-[12px] text-fg-3" role="status">
          <Spinner /> 加载自定义阶段…
        </div>
      ) : defs && defs.length === 0 ? (
        <Callout tone="info" icon={<Layers className="h-4 w-4" />}>
          暂无自定义阶段。点上方「新建阶段」创建；在需求的流程编排页也有同一个入口、同一张表单。
        </Callout>
      ) : (
        <div className="space-y-2">
          {defs?.map((d) => {
        const def = d.definition || {};
        const phases = (def.phases || []) as Array<{ role?: string; label?: string }>;
        const isCli = d.kind === "claude_code" || def.execution_mode === "shell";
        return (
          <div key={`${d.requirement_id}:${d.id}`} className="rounded-xl border border-border bg-card shadow-sm">
            <div className="flex flex-wrap items-center gap-2 px-3 py-2">
              <span className="truncate text-[13px] font-medium text-foreground">{d.name}</span>
              <ShareScopeBadge value={d} />
              <span className="ml-auto min-w-0 truncate text-[11px] text-fg-3"
                title={`${d.created_by || "—"} · ${d.source_requirement_name}`}>
                {d.created_by || "—"} · {d.source_requirement_name}
              </span>
              <div className="flex shrink-0 items-center gap-0.5">
                <Button size="sm" variant="ghost" title={selected === d.id ? "收起详情" : "查看详情"}
                  aria-label={selected === d.id ? `收起 ${d.name} 详情` : `查看 ${d.name} 详情`}
                  aria-expanded={selected === d.id}
                  onClick={() => setSelected(selected === d.id ? null : d.id)}>
                  {selected === d.id
                    ? <ChevronDown className="h-3.5 w-3.5" />
                    : <ChevronRight className="h-3.5 w-3.5" />}
                </Button>
                <Button size="sm" variant="ghost" title="编辑" aria-label={`编辑 ${d.name}`}
                  onClick={() => startEdit(d)}>
                  <Pencil className="h-3.5 w-3.5" />
                </Button>
                <Button size="sm" variant="ghost" title="删除" aria-label={`删除 ${d.name}`}
                  onClick={() => void remove(d)}>
                  <Trash2 className="h-3.5 w-3.5 text-bad-text" />
                </Button>
              </div>
            </div>

            {selected === d.id && (

              <div className="space-y-2.5 border-t border-border px-3 py-3 text-[12px] leading-relaxed text-fg-2">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-fg-3">
                  <span>
                    执行器：
                    {executorLabel({
                      kind: d.kind,
                      execution_mode: d.definition?.execution_mode,
                      shell_cli: d.definition?.shell_cli,
                    })}
                  </span>
                  {d.provider && <span>模型：{d.provider}{d.model ? `/${d.model}` : ""}</span>}
                  {phases.length > 0 && (
                    <span className="text-warn-text">
                      存量多角色（{phases.length} 个子阶段）· 编辑保存后收敛为单文档
                    </span>
                  )}
                </div>
                <div>
                  <div className="mb-1 text-[11px] font-medium text-fg-2">阶段提示词</div>
                  {def.prompt ? (
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded bg-muted/60 p-2 font-mono text-[11px]">
                      {def.prompt}
                    </pre>
                  ) : <Hint>无主提示词（多角色阶段的正文写在子阶段里）</Hint>}
                </div>
                {/* 只读结构化展示：不再把多条条款用分号挤成一行，序号与条数一眼可见 */}
                <div className="border-t border-border pt-2">
                  <AcceptanceListEditor
                    value={(def.acceptance as string[]) || []}
                    compact
                  />
                </div>
                {def.skills?.length ? (
                  <div className="text-[11px] text-fg-3">
                    关联技能：{(def.skills as string[]).join("、")}
                  </div>
                ) : null}
              </div>
            )}
          </div>
          );
          })}
        </div>
      )}
    </div>
  );
}
