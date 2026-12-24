// 需求 ↔ 代码库绑定（由 api.ts 机械拆分而来，方法体零改写）。

import { jget } from "./http";
import type {
  BuildEnvPreview,
  CodebaseBinding,
} from "./types";

export const codebaseApi = {
  // ---- 需求 ↔ 代码库绑定 ----
  listCodebases: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/codebases`).then(
      (d) => d.codebases as CodebaseBinding[]
    ),

  addCodebase: async (requirementId: string, cb: { name?: string; git_url: string; branch?: string; local_path?: string; owner?: string; setup?: string; verify?: string; needs?: string }) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}/codebases`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cb),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `绑定失败 ${r.status}`);
    return r.json();
  },

  deleteCodebase: async (requirementId: string, cbId: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/codebases/${encodeURIComponent(cbId)}`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(`解绑失败 ${r.status}`);
    return r.json();
  },

  updateCodebase: async (
    requirementId: string,
    cbId: string,
    cb: { name?: string; git_url: string; branch?: string; local_path?: string; owner?: string; setup?: string; verify?: string; needs?: string }
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/codebases/${encodeURIComponent(cbId)}`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(cb),
      }
    );
    if (!r.ok) throw new Error((await r.json()).detail || `更新绑定失败 ${r.status}`);
    return r.json();
  },

  // 构建环境约定即时预览：自动识别工程类型 / 留空时的验证命令 / 本机是否缺工具。
  // 只读探测（不执行命令），供绑定编辑表单展开时调用。
  previewCodebaseEnv: (
    requirementId: string,
    p: { local_path?: string; verify?: string; needs?: string }
  ) => {
    const q = new URLSearchParams();
    if (p.local_path) q.set("local_path", p.local_path);
    if (p.verify) q.set("verify", p.verify);
    if (p.needs) q.set("needs", p.needs);
    return jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/codebases/env-preview?${q.toString()}`
    ) as Promise<BuildEnvPreview>;
  },

  // ---- 评审范围（review 阶段：从需求绑定的代码库自动确定）----
};
