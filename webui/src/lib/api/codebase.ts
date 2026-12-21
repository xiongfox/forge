// 需求 ↔ 代码库绑定（由 api.ts 机械拆分而来，方法体零改写）。

import { jget } from "./http";
import type {
  CodebaseBinding,
} from "./types";

export const codebaseApi = {
  // ---- 需求 ↔ 代码库绑定 ----
  listCodebases: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/codebases`).then(
      (d) => d.codebases as CodebaseBinding[]
    ),

  addCodebase: async (requirementId: string, cb: { name?: string; git_url: string; branch?: string; local_path?: string; owner?: string }) => {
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
    cb: { name?: string; git_url: string; branch?: string; local_path?: string; owner?: string }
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

  // ---- 评审范围（review 阶段：从需求绑定的代码库自动确定）----
};
