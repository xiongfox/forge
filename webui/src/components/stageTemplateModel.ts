/**
 * 阶段模板编辑器的**纯数据模型层**（从 StageTemplateAdminDialog 拆出）。
 *
 * 这里只放无 JSX、无 hooks、无副作用的纯函数与类型：编辑态结构、脏标记判定、
 * 换行分隔字段解析、提示词章节锚点解析。UI 组件（Modal / 各编辑字段）留在
 * StageTemplateAdminDialog，形成「数据模型 / 展示」的职责边界。
 *
 * 依赖极少：仅 `parseAcceptance`（同样是换行解析的纯函数）与 `StageTemplateEntry` 类型。
 */

import type { StageTemplateEntry } from "../lib/api";
import { parseAcceptance } from "./AcceptanceListEditor";

/** 技能名 / 验收条款都只按换行分隔：中文条款里的逗号是句内标点，不能当分隔符。 */
export function parseList(raw: string): string[] {
  return parseAcceptance(raw);
}
export function joinList(arr: string[] | null): string {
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

export interface EditorState {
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
export interface DirtyState {
  prompts: Record<string, boolean>;
  acceptance: boolean;
  skills: boolean;
  exec: boolean;
}

export function initEditor(stage: StageTemplateEntry): { editor: EditorState; dirty: DirtyState } {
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

export function isStageDirty(d: DirtyState | undefined): boolean {
  if (!d) return false;
  return Object.values(d.prompts).some(Boolean) || d.acceptance || d.skills || d.exec;
}
