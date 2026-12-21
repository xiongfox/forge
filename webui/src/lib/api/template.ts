// 角色人格 / 阶段模板 / 阶段覆盖（由 api.ts 机械拆分而来，方法体零改写）。

import { jget, jreq } from "./http";
import type {
  RoleInfo,
  StageTemplateList,
} from "./types";

export const templateApi = {
  // ---- 角色人格（列表任意登录用户可读；编辑仅管理员）----
  /** 列出内置角色 + 人格 + 内置阶段引用（新建阶段的角色关联下拉用） */
  getRoles: (): Promise<{ roles: RoleInfo[] }> =>
    jget("/api/roles").then((d) => d as { roles: RoleInfo[] }),

  /** 管理员改角色人格：写服务端角色库 + 递增版本 + 热生效，无需重启后端 */
  updateRolePrompt: (name: string, systemPrompt: string) =>
    jreq("PUT", `/api/admin/roles/${encodeURIComponent(name)}/prompt`, {
      system_prompt: systemPrompt,
    }).then((d) => d as {
      ok: boolean; name: string; changed: boolean;
      version: number; roles_loaded: number;
    }),

  // ---- 管理员阶段模板（仅内置阶段内容字段；仅新需求模板；须管理员）----
  getStageTemplates: (): Promise<StageTemplateList> =>
    jget("/api/admin/stage-templates").then((d) => d as StageTemplateList),

  saveStageTemplate: async (
    stage: string,
    patch: {
      prompts?: Record<string, string>;
      acceptance?: string[] | null;
      skills?: string[] | null;
      // 执行角色 + 执行配置 + 反思验收方案：undefined=不动；null=清除模板覆盖；值=写入
      roles?: string[] | null;
      // 子阶段角色绑定（multi_doc）：整体替换；null=清除全部绑定
      phase_roles?: Record<string, string> | null;
      execution_mode?: string | null;
      shell_cli?: string | null;
      provider?: string | null;
      model?: string | null;
      reviewer_execution_mode?: string | null;
      reviewer_shell_cli?: string | null;
      reviewer_provider?: string | null;
      reviewer_model?: string | null;
    }
  ): Promise<{ success: boolean; stage: string; template: unknown }> => {
    const r = await fetch(`/api/admin/stage-templates/${encodeURIComponent(stage)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `保存失败 ${r.status}`);
    return r.json();
  },

  deleteStageTemplate: async (stage: string): Promise<{ success: boolean; stage: string; customized: boolean }> => {
    const r = await fetch(`/api/admin/stage-templates/${encodeURIComponent(stage)}`, {
      method: "DELETE",
    });
    if (!r.ok) throw new Error((await r.json()).detail || `恢复默认失败 ${r.status}`);
    return r.json();
  },

  // ---- 每需求 × 每阶段 覆盖层（定制提示词 / 模型 / 验收标准）----
  getStageOverride: (requirementId: string, stage: string) =>
    jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/stages/${encodeURIComponent(stage)}/override`
    ),

  saveStageOverride: async (
    requirementId: string,
    stage: string,
    patch: {
      provider?: string | null;
      model?: string | null;
      execution_mode?: string | null;   // self / shell
      shell_cli?: string | null;         // claude
      /** CLI 内建模型（native 执行器）：空串 = 清除 → 用 CLI 自身默认模型 */
      shell_model?: string | null;
      // 验收方案（与执行方案解耦）：reviewer_* 前缀，空串 = 清除该字段的覆盖
      reviewer_execution_mode?: string | null;  // self / shell
      reviewer_shell_cli?: string | null;       // claude
      reviewer_provider?: string | null;
      reviewer_model?: string | null;
      reviewer_shell_model?: string | null;     // CLI 内建模型（native 验收执行器）
      acceptance?: string[] | null;
      prompts?: Record<string, string> | null;
      skills?: string[] | null;   // 本阶段生效技能；[]=不使用任何技能；null=恢复默认
    }
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/stages/${encodeURIComponent(stage)}/override`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      }
    );
    if (!r.ok) throw new Error((await r.json()).detail || `保存覆盖失败 ${r.status}`);
    return r.json();
  },

  deleteStageOverride: async (requirementId: string, stage: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/stages/${encodeURIComponent(stage)}/override`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(`清除覆盖失败 ${r.status}`);
    return r.json();
  },

  // ---- 确认单项待确认事项（勾除上游 - [ ] 项，解锁下游）----
};
