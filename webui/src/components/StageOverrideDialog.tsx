import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Save, Undo2, MessageSquareCode, Loader2, Wrench, ExternalLink } from "lucide-react";
import { Modal, Button, Badge, Callout, Hint, Spinner, SkillPicker } from "./ui";
import { AcceptanceListEditor, compactAcceptance } from "./AcceptanceListEditor";
import { api } from "../lib/api";
import { cn } from "../lib/utils";

/**
 * 阶段定制弹窗：对某需求 × 某阶段定制「验收标准 / 技能 / 提示词」。
 * 保存后写入 requirement_stage_overrides 表，运行时（run_stage）按
 * 需求覆盖 > 阶段 sdlc.yaml > 全局默认 的优先级生效。
 *
 * UI 约定（与全站设计系统一致）：字号 11/12/13、字重 400/500、状态走 Badge/Callout tone；
 * 技能关联复用 ui.tsx 的 SkillPicker（可搜索候选 + 逐项健康状态），不再用一次性 select。
 * 保存动作固定在 Modal footer，不随长表单滚走。
 */

/* ---- 共用排版常量：cn() 只拼接不合并，这里刻意不叠加基础组件的默认类 ---- */
const PROMPT_BOX =
  "min-h-[150px] w-full rounded-lg border border-input bg-card p-2.5 text-[12px] font-mono leading-5 " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring";
const SUBTLE_BTN =
  "inline-flex min-h-6 items-center gap-1 rounded-md px-2 py-1 text-[11px] " +
  "text-fg-3 transition-colors duration-150 hover:bg-muted hover:text-foreground";
const SECTION = "rounded-lg border border-border bg-muted/40 p-3";
const SECTION_TITLE = "text-[12px] font-medium text-foreground";

// 自动增高文本域：高度随内容伸缩（overflow-hidden + resize-none），
// 文本域自身不产生滚动条——提示词区只保留「外层区域统一滚动」这一层。
function AutoTextarea(props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const resize = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.max(el.scrollHeight, 150) + "px";
  }, []);
  // value 变化（用户输入 / 恢复默认 / 异步加载）后重新计算高度
  useLayoutEffect(resize, [props.value, resize]);
  return (
    <textarea
      ref={ref}
      {...props}
      className={cn("resize-none overflow-hidden", props.className)}
    />
  );
}

export function StageOverrideDialog({
  requirementId, stageId, stageName,
  onClose, onSaved, onOpenStageTemplates, isAdmin,
}: {
  requirementId: string;
  stageId: string;
  stageName: string;
  onClose: () => void;
  /**
   * 保存成功回调。`reflection_invalidated > 0` 表示验收标准变了、既有反思已被标记过期
   * （阶段卡片会出现「重新反思」入口）——调用方据此给出可见提示，否则用户会以为
   * 「改了标准却没生效」。
   */
  onSaved: (info?: { reflection_invalidated?: number }) => void;
  /** 跳到「阶段模板管理」（不同作用域，仅管理员）。不传则不显示该入口，便于单测/复用。 */
  onOpenStageTemplates?: () => void;
  /** 当前用户是否为管理员；仅管理员能看到「改默认模板」跳转（默认模板由管理员维护）。 */
  isAdmin?: boolean;
}) {
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState("");

  // 验收标准
  const [acceptance, setAcceptance] = useState<string[]>([]);
  const [acceptanceDefault, setAcceptanceDefault] = useState<string[]>([]);
  const [acceptanceOverridden, setAcceptanceOverridden] = useState(false);

  // 提示词（key -> 当前文本）
  const [prompts, setPrompts] = useState<{ key: string; label: string; prompt: string; default_prompt: string; source: string }[]>([]);

  // 本阶段技能：生效值 + sdlc.yaml 默认 + 可选清单（config/skills 目录名）
  const [skills, setSkills] = useState<string[]>([]);
  const [skillsDefault, setSkillsDefault] = useState<string[]>([]);
  const [skillsOverridden, setSkillsOverridden] = useState(false);
  const [availableSkills, setAvailableSkills] = useState<string[]>([]);
  const [invalidSkills, setInvalidSkills] = useState<string[]>([]);
  const [incompatibleSkills, setIncompatibleSkills] = useState<{ skill: string; missing_tools: string[] }[]>([]);

  // 保存对比基准（打开时快照）
  // 注：模型 / 执行方式的定制已挪到阶段卡片上直接操作，本弹窗不再包含「模型配置」区块。
  const initial = useRef<{ acceptance: string[]; prompts: Record<string, string>; skills: string[] | null }>({
    acceptance: [], prompts: {}, skills: null,
  });

  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let alive = true;
    (async () => {
      setLoading(true);
      setErr("");
      try {
        const d = await api.getStageOverride(requirementId, stageId);
        if (!alive) return;
        setAcceptance(d.acceptance_effective || []);
        setAcceptanceDefault(d.acceptance_default || []);
        setAcceptanceOverridden(!!d.acceptance_overridden);

        const pm = (d.prompts || []).map((p: any) => ({
          key: p.key, label: p.label, prompt: p.prompt || "", default_prompt: p.default_prompt || "", source: p.source || "default",
        })) as { key: string; label: string; prompt: string; default_prompt: string; source: string }[];
        setPrompts(pm);

        // 技能：生效值 / 默认 / 可选清单 / 健康状态
        const sk = (d.skills || []) as string[];
        setSkills(sk);
        setSkillsDefault((d.skills_default || []) as string[]);
        setSkillsOverridden(!!d.skills_overridden);
        setAvailableSkills((d.available_skills || []) as string[]);
        setInvalidSkills((d.invalid_skills || []) as string[]);
        setIncompatibleSkills((d.incompatible_skills || []) as { skill: string; missing_tools: string[] }[]);

        initial.current = {
          acceptance: d.acceptance_effective || [],
          prompts: Object.fromEntries(pm.map((p) => [p.key, p.prompt])),
          // null = 未覆盖（沿用 sdlc.yaml 默认）；数组 = 已有覆盖（含 [] 空覆盖）
          skills: d.skills_overridden ? sk : null,
        };
      } catch (e) {
        if (alive) setErr((e as Error).message);
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => { alive = false; };
  }, [requirementId, stageId]);

  const resetPrompt = (key: string) =>
    setPrompts((ps) => ps.map((p) => (p.key === key ? { ...p, prompt: p.default_prompt } : p)));

  const resetSkills = () => setSkills([...skillsDefault]);

  const doSave = async () => {
    setSaving(true);
    setErr("");
    try {
      const patch: Record<string, any> = {};
      const ini = initial.current;
      // 验收标准：先丢弃编辑中残留的空项，避免把空条款写进覆盖层
      const acc = compactAcceptance(acceptance);
      const accEq = JSON.stringify(acc) === JSON.stringify(ini.acceptance);
      if (!accEq) patch.acceptance = acc;
      else if (acceptanceOverridden) patch.acceptance = null;
      // 提示词
      const promptsPatch: Record<string, string> = {};
      for (const p of prompts) {
        if (p.prompt !== (ini.prompts[p.key] ?? "")) promptsPatch[p.key] = p.prompt;
      }
      if (Object.keys(promptsPatch).length > 0) patch.prompts = promptsPatch;
      // 技能：与基准不同才写；基准为 null（未覆盖）时，只有列表与默认不一致才写覆盖
      const iniSkills = initial.current.skills;
      const skillsEq = iniSkills !== null
        ? JSON.stringify(skills) === JSON.stringify(iniSkills)
        : JSON.stringify(skills) === JSON.stringify(skillsDefault);
      if (!skillsEq) patch.skills = skills;
      else if (iniSkills !== null && !skillsOverridden) patch.skills = null;

      const res = await api.saveStageOverride(requirementId, stageId, patch);
      onSaved(res);
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const doResetAll = async () => {
    // 清除本阶段全部定制是破坏性操作：二次确认（已有产出文档不受影响）
    if (!window.confirm(
      `确定清除「${stageName}」的全部定制，恢复为 sdlc.yaml 默认？\n` +
      `已有产出文档保留，仅移除本需求的覆盖配置。`
    )) return;
    setSaving(true);
    setErr("");
    try {
      const res = await api.deleteStageOverride(requirementId, stageId);
      onSaved(res);
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const footer = (
    <>
      <span className="mr-auto text-[11px] text-fg-3" aria-live="polite">
        {saving ? "保存中…" : "改动仅在保存后生效，优先级高于全局默认"}
      </span>
      <Button size="sm" variant="primary" onClick={doSave} disabled={loading || saving}>
        {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />} 保存定制
      </Button>
      <Button size="sm" variant="ghost" onClick={doResetAll} disabled={loading || saving}
        title="清除本阶段全部定制，恢复 sdlc.yaml 默认（需二次确认）">
        <Undo2 className="h-3.5 w-3.5" /> 恢复全部默认
      </Button>
      <Button size="sm" variant="outline" onClick={onClose} disabled={saving}>取消</Button>
    </>
  );

  return (
    <Modal
      open
      onClose={onClose}
      title={`阶段定制 · ${stageName}`}
      description="只覆盖本需求的这个阶段：验收标准 / 技能 / 提示词；模型与执行方式在阶段卡片上直接切换。保存后运行即生效，优先级高于全局默认。"
      width="max-w-3xl"
      footer={footer}
    >
      {/* 弹窗级滚动统一由 Modal body（overflow-auto）提供，这里不再套第二层滚动容器 */}
      <div className="space-y-4">
        {/* 作用域条：与「阶段模板管理」是两层配置，避免在需求级弹窗里找默认模板 */}
        <Callout tone="info"
          action={isAdmin && onOpenStageTemplates ? (
            <button
              type="button"
              onClick={onOpenStageTemplates}
              className="inline-flex shrink-0 items-center gap-1 text-[11px] font-medium text-brand hover:underline"
              title="打开阶段模板管理（仅管理员 · 所有需求的默认模板）"
            >
              <ExternalLink className="h-3 w-3" /> 改默认模板
            </button>
          ) : undefined}>
          <Badge tone="brand">本需求 × 本阶段</Badge>{" "}
          这里的改动不影响其它需求；默认模板由管理员在「阶段模板管理」维护，仅作为新需求模板。
        </Callout>

        {loading && (
          <div className="flex items-center gap-2 py-4 text-[12px] text-fg-3">
            <Spinner /> 加载定制…
          </div>
        )}
        {err && <Callout tone="bad">{err}</Callout>}

        {!loading && (
          <>
            {/* 验收标准：与「阶段模板管理」共用同一个结构化组件（同一套序号 / 增删改 / 默认对比） */}
            <div className={SECTION}>
              <AcceptanceListEditor
                value={acceptance}
                onChange={setAcceptance}
                defaultValue={acceptanceDefault}
                status={acceptanceOverridden
                  ? <Badge tone="brand">已定制</Badge>
                  : <span className="text-[11px] text-fg-3">沿用默认</span>}
                disabled={saving}
                hint={`本需求生效的验收标准；清空后不会自动回落到默认${acceptanceDefault.length ? `（默认 ${acceptanceDefault.length} 项）` : ""}。`}
                showCompare
              />
            </div>

            {/* 本阶段技能（生效值：需求覆盖 > sdlc.yaml 默认） */}
            <section className={cn(SECTION, "space-y-2")}>
              <div className="flex flex-wrap items-center gap-2">
                <Wrench className="h-4 w-4 text-brand" aria-hidden />
                <span className={SECTION_TITLE}>本阶段技能（{skills.length}）</span>
                {skillsOverridden && <Badge tone="brand">已定制</Badge>}
                <button type="button" onClick={resetSkills} className={cn(SUBTLE_BTN, "ml-auto")}
                  title="恢复 sdlc.yaml 默认技能">
                  <Undo2 className="h-3 w-3" /> 恢复默认
                </button>
              </div>
              <SkillPicker
                selected={skills}
                onChange={setSkills}
                available={availableSkills}
                invalid={invalidSkills}
                incompatible={incompatibleSkills}
                defaultValue={skillsDefault}
                disabled={saving}
                ariaLabel="搜索并添加本阶段技能"
                note="doc / multi_doc 注入 SKILL.md 方法论；build 复制到工作区 .claude/skills 供 Claude Code 调用"
              />
            </section>

            {/* 提示词 */}
            <section className={cn(SECTION, "space-y-3")}>
              <div className="flex flex-wrap items-center gap-2">
                <MessageSquareCode className="h-4 w-4 text-brand" aria-hidden />
                <span className={SECTION_TITLE}>阶段提示词</span>
                {prompts.length > 0 && (
                  <span className="ml-auto text-[11px] text-fg-3">共 {prompts.length} 项 · 内容过长时仅本区域滚动</span>
                )}
              </div>
              {/* 提示词区独立滚动（弹窗内唯一的内层滚动区）：文本域自动增高、无自带滚动条 */}
              {prompts.length > 0 && (
                <div className="max-h-[45vh] space-y-3 overflow-y-auto pr-1 thin-scroll">
                  {prompts.map((p) => (
                    <div key={p.key} className="space-y-1.5 rounded-lg border border-border bg-card p-2.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-[12px] font-medium text-foreground">{p.label}</span>
                        <span className="font-mono text-[11px] text-fg-3">key: {p.key}</span>
                        {p.source !== "default" && <Badge tone="brand">已自定义</Badge>}
                        <button type="button" onClick={() => resetPrompt(p.key)}
                          className={cn(SUBTLE_BTN, "ml-auto")} title="恢复该提示词默认">
                          <Undo2 className="h-3 w-3" /> 恢复默认
                        </button>
                      </div>
                      <AutoTextarea
                        value={p.prompt}
                        aria-label={`提示词：${p.label}`}
                        onChange={(e) => setPrompts((ps) => ps.map((x) => (x.key === p.key ? { ...x, prompt: e.target.value } : x)))}
                        className={PROMPT_BOX}
                        spellCheck={false}
                      />
                    </div>
                  ))}
                </div>
              )}
              {prompts.length === 0 && <Hint>该阶段无可编辑提示词。</Hint>}
            </section>
          </>
        )}
      </div>
    </Modal>
  );
}
