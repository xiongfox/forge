import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Save, Undo2, Plus, X, ListChecks, MessageSquareCode, Loader2, Wrench } from "lucide-react";
import { Modal, Button, Badge } from "./ui";
import { api } from "../lib/api";
import { cn } from "../lib/utils";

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

// 阶段定制弹窗：对某需求 × 某阶段定制「模型 / 验收标准 / 提示词」。
// 保存后写入 requirement_stage_overrides 表，运行时（run_stage）按
// 需求覆盖 > 阶段 sdlc.yaml > 全局默认 的优先级生效。
export function StageOverrideDialog({
  requirementId, stageId, stageName,
  onClose, onSaved,
}: {
  requirementId: string;
  stageId: string;
  stageName: string;
  onClose: () => void;
  onSaved: () => void;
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
  const [skillToAdd, setSkillToAdd] = useState("");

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

        // 技能：生效值 / 默认 / 可选清单
        const sk = (d.skills || []) as string[];
        setSkills(sk);
        setSkillsDefault((d.skills_default || []) as string[]);
        setSkillsOverridden(!!d.skills_overridden);
        setAvailableSkills((d.available_skills || []) as string[]);
        setInvalidSkills((d.invalid_skills || []) as string[]);
        setIncompatibleSkills((d.incompatible_skills || []) as { skill: string; missing_tools: string[] }[]);
        setSkillToAdd("");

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

  const setAcceptanceLine = (i: number, v: string) =>
    setAcceptance((a) => a.map((x, idx) => (idx === i ? v : x)));
  const addAcceptance = () => setAcceptance((a) => [...a, ""]);
  const removeAcceptance = (i: number) => setAcceptance((a) => a.filter((_, idx) => idx !== i));

  const resetPrompt = (key: string) =>
    setPrompts((ps) => ps.map((p) => (p.key === key ? { ...p, prompt: p.default_prompt } : p)));

  // 技能增删 / 恢复默认
  const addSkill = (name: string) => {
    const v = name.trim();
    if (!v || skills.includes(v)) return;
    setSkills((s) => [...s, v]);
    setSkillToAdd("");
  };
  const removeSkill = (name: string) => setSkills((s) => s.filter((x) => x !== name));
  const resetSkills = () => setSkills([...skillsDefault]);

  const doSave = async () => {
    setSaving(true);
    setErr("");
    try {
      const patch: Record<string, any> = {};
      const ini = initial.current;
      // 验收标准
      const accEq = JSON.stringify(acceptance) === JSON.stringify(ini.acceptance);
      if (!accEq) patch.acceptance = acceptance;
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

      await api.saveStageOverride(requirementId, stageId, patch);
      onSaved();
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const doResetAll = async () => {
    setSaving(true);
    setErr("");
    try {
      await api.deleteStageOverride(requirementId, stageId);
      onSaved();
      onClose();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={`阶段定制 · ${stageName}`}
      description="定制本需求该阶段的验收标准 / 技能 / 提示词；模型与执行方式请在阶段卡片上直接切换（保存后运行即生效，覆盖全局默认）"
      width="max-w-3xl"
    >
      {/* 弹窗级滚动统一由 Modal body（overflow-auto）提供，这里不再套第二层滚动容器 */}
      <div className="space-y-5">
        {loading && <div className="flex items-center gap-2 text-xs text-muted-foreground py-4"><Loader2 className="h-4 w-4 animate-spin" /> 加载定制…</div>}
        {err && <p className="text-[11.5px] text-bad font-semibold">{err}</p>}

        {!loading && (
          <>
            {/* 验收标准 */}
            <section className="rounded-lg border border-border bg-muted/40 p-3 space-y-2">
              <div className="flex items-center gap-1.5">
                <ListChecks className="h-4 w-4 text-brand" />
                <span className="text-[12.5px] font-bold text-foreground">验收标准（每项一行）</span>
                {acceptanceOverridden && <Badge className="bg-brand/10 text-brand text-[10px]">已定制</Badge>}
                <button
                  onClick={addAcceptance}
                  className="ml-auto inline-flex items-center gap-1 text-[11px] font-semibold text-brand hover:underline"
                >
                  <Plus className="h-3.5 w-3.5" /> 添加验收项
                </button>
              </div>
              {acceptance.length === 0 && (
                <p className="text-[11px] text-muted-foreground">暂无可验收项；点「添加验收项」新增，或留空使用默认验收标准。</p>
              )}
              <div className="space-y-1.5">
                {acceptance.map((a, i) => (
                  <div key={i} className="flex items-center gap-1.5">
                    <span className="text-[12px] text-muted-foreground w-4 text-right">{i + 1}.</span>
                    <input
                      value={a}
                      onChange={(e) => setAcceptanceLine(i, e.target.value)}
                      className="flex-1 h-8 rounded-lg border border-input bg-card px-2 text-[12px] outline-none focus:border-brand focus:ring-2 focus:ring-brand/20"
                      placeholder="如：已基于已确认规划文档做方案设计"
                    />
                    <button
                      onClick={() => removeAcceptance(i)}
                      className="text-muted-foreground hover:text-bad"
                      title="删除该项"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            </section>

            {/* 本阶段技能（生效值：需求覆盖 > sdlc.yaml 默认） */}
            <section className="rounded-lg border border-border bg-muted/40 p-3 space-y-2">
              <div className="flex items-center gap-1.5">
                <Wrench className="h-4 w-4 text-brand" />
                <span className="text-[12.5px] font-bold text-foreground">本阶段技能（{skills.length}）</span>
                {skillsOverridden && <Badge className="bg-brand/10 text-brand text-[10px]">已定制</Badge>}
                <button
                  onClick={resetSkills}
                  className="ml-auto inline-flex items-center gap-1 text-[10.5px] font-semibold text-muted-foreground hover:text-foreground"
                  title="恢复 sdlc.yaml 默认技能"
                >
                  <Undo2 className="h-3 w-3" /> 恢复默认
                </button>
              </div>
              {invalidSkills.length > 0 && (
                <p className="text-[11px] text-bad font-semibold leading-tight">
                  ⚠ 已选技能已失效（技能目录已删除或已隐藏）：{invalidSkills.join("、")}。
                  请从下方已选列表中移除后再保存，否则保存会被拒绝。
                </p>
              )}
              {incompatibleSkills.length > 0 && (
                <p className="text-[11px] text-amber-600 font-semibold leading-tight">
                  ⚠ 以下技能声明的工具未被 build CLI 授予（dev_engineer.allowed_tools），运行时可能无法执行对应步骤：
                  {incompatibleSkills.map((x) => `${x.skill}（缺 ${x.missing_tools.join("、")}）`).join("；")}。
                </p>
              )}
              {skills.length === 0 ? (
                <p className="text-[11px] text-muted-foreground">本阶段未引用任何技能。</p>
              ) : (
                <div className="flex flex-wrap items-center gap-1.5">
                  {skills.map((s) => {
                    const invalid = invalidSkills.includes(s);
                    return (
                      <span
                        key={s}
                        className={cn(
                          "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10.5px] font-mono font-semibold",
                          invalid
                            ? "bg-bad/10 text-bad line-through"
                            : "bg-brand/10 text-brand"
                        )}
                        title={invalid ? `技能已失效（目录已删除或已隐藏）：config/skills/${s}` : `技能目录：config/skills/${s}`}
                      >
                        {s}
                        <button onClick={() => removeSkill(s)} className="hover:text-bad" title="移除该技能">
                          <X className="h-3 w-3" />
                        </button>
                      </span>
                    );
                  })}
                </div>
              )}
              <select
                value={skillToAdd}
                onChange={(e) => addSkill(e.target.value)}
                className="h-8 w-full max-w-[360px] rounded-lg border border-input bg-card px-2 text-[12px] outline-none focus:border-brand focus:ring-2 focus:ring-brand/20"
                title="从 config/skills 中选择技能添加到本阶段"
              >
                <option value="">＋ 添加技能（从 config/skills 选择）…</option>
                {availableSkills.filter((s) => !skills.includes(s)).map((s) => (
                  <option key={s} value={s}>{s}</option>
                ))}
              </select>
              <p className="text-[10.5px] text-muted-foreground leading-tight">
                doc / multi_doc 阶段会把技能的 SKILL.md 方法论注入提示词；build 阶段会把它们复制到工作区
                .claude/skills 供 Claude Code 调用。清空即本阶段不使用任何技能。
              </p>
            </section>

            {/* 提示词 */}
            <section className="rounded-lg border border-border bg-muted/40 p-3 space-y-3">
              <div className="flex items-center gap-1.5">
                <MessageSquareCode className="h-4 w-4 text-brand" />
                <span className="text-[12.5px] font-bold text-foreground">阶段提示词</span>
                {prompts.length > 0 && (
                  <span className="ml-auto text-[10.5px] text-muted-foreground">
                    共 {prompts.length} 项 · 内容过长时仅本区域滚动
                  </span>
                )}
              </div>
              {/* 提示词区独立滚动（弹窗内唯一的内层滚动区）：文本域自动增高、无自带滚动条 */}
              {prompts.length > 0 && (
                <div className="max-h-[45vh] overflow-y-auto thin-scroll space-y-3 pr-1">
                  {prompts.map((p) => (
                    <div key={p.key} className="rounded-lg border border-border bg-card p-2.5 space-y-1.5">
                      <div className="flex items-center gap-2">
                        <span className="text-[12px] font-bold text-foreground">{p.label}</span>
                        <span className="text-[10px] text-muted-foreground">key: {p.key}</span>
                        {p.source !== "default" && <Badge className="bg-brand/10 text-brand text-[10px]">已自定义</Badge>}
                        <button
                          onClick={() => resetPrompt(p.key)}
                          className="ml-auto inline-flex items-center gap-1 text-[10.5px] font-semibold text-muted-foreground hover:text-foreground"
                          title="恢复该提示词默认"
                        >
                          <Undo2 className="h-3 w-3" /> 恢复默认
                        </button>
                      </div>
                      <AutoTextarea
                        value={p.prompt}
                        onChange={(e) => setPrompts((ps) => ps.map((x) => (x.key === p.key ? { ...x, prompt: e.target.value } : x)))}
                        className="min-h-[150px] w-full rounded-lg border border-input bg-card p-2.5 text-[12px] font-mono leading-5 outline-none focus:border-brand focus:ring-2 focus:ring-brand/20"
                        spellCheck={false}
                      />
                    </div>
                  ))}
                </div>
              )}
              {prompts.length === 0 && <p className="text-[11px] text-muted-foreground">该阶段无可编辑提示词。</p>}
            </section>
          </>
        )}
      </div>

      <div className="flex items-center gap-2 pt-3 border-t border-border mt-3">
        <Button size="sm" variant="primary" onClick={doSave} disabled={loading || saving}>
          {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />} 保存定制
        </Button>
        <Button size="sm" variant="ghost" onClick={doResetAll} disabled={loading || saving} title="清除本阶段全部定制，恢复 sdlc.yaml 默认">
          <Undo2 className="h-3.5 w-3.5" /> 恢复全部默认
        </Button>
        <Button size="sm" variant="outline" onClick={onClose} disabled={saving}>取消</Button>
      </div>
    </Modal>
  );
}
