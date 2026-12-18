// forge 后端 API 封装（facade）。所有请求走相对路径 /api，由 vite 代理到后端 8011。
// 2026-12-05 结构债拆分：类型 → ./api/types，请求机制 → ./api/http，
// api 对象按资源域拆到 ./api/<域>.ts；本文件只做再导出与聚合，既有调用点零改动。

import { jget, jreq, errDetail } from "./api/http";
import { healthApi } from "./api/health";
import { requirementApi } from "./api/requirement";
import { stageApi } from "./api/stage";
import { providerApi } from "./api/provider";
import { codebaseApi } from "./api/codebase";
import { reviewApi } from "./api/review";
import { templateApi } from "./api/template";
import { ledgerApi } from "./api/ledger";
import { userApi } from "./api/user";
import { metricsApi } from "./api/metrics";

import type { RequirementLock } from "./api/types";
export type { EffectMetric, EffectMetricsReport } from "./api/metrics";
export * from "./api/types";
export { getToken, setToken, setUnauthorizedHandler } from "./api/http";

export const api = {
  ...healthApi,
  ...requirementApi,
  ...stageApi,
  ...providerApi,
  ...codebaseApi,
  ...reviewApi,
  ...templateApi,
  ...ledgerApi,
  ...userApi,
  ...metricsApi,
};

// ============ 产出署名与版本链 ============
/**
 * 阶段产出的署名（谁在哪个节点、用哪个模型、产出的第几版）。
 *
 * 来源是 `stage_states` 上的 `last_*` 字段（服务端在写入时补齐），
 * **不是**前端按运行记录拼出来的——同一条事实只允许有一个来源。
 */

export interface StageRevision {
  id: string;
  revision_no: number;
  stage_id: string;
  codebase_id?: string;
  content_hash: string;
  content_length?: number;
  status: "current" | "superseded" | "conflict";
  source: "agent" | "manual" | "fix" | "repair" | "adopt";
  actor_user?: string | null;
  actor_label?: string | null;
  actor_node?: string | null;
  node_label?: string | null;
  model?: string | null;
  provider?: string | null;
  execution_id?: string | null;
  config_version?: string | null;
  note?: string | null;
  created_at: string;
  diff?: {
    added_lines?: number;
    removed_lines?: number;
    added_sections?: string[];
    removed_sections?: string[];
    first?: boolean;
  };
  content?: string;
}


/** 建任务被 409 拒绝时带回的占用信息（不是异常，是「谁在跑」这个事实）。 */

function revisionQuery(requirementId: string, stage: string, codebaseId?: string | null) {
  const q = new URLSearchParams({ requirement_id: requirementId, stage });
  if (codebaseId) q.set("codebase_id", codebaseId);
  return q.toString();
}

export const revisionsApi = {
  list: async (
    requirementId: string,
    stage: string,
    codebaseId?: string | null,
  ): Promise<{ revisions: StageRevision[]; current_revision_no?: number | null }> =>
    jget(`/api/agent/revisions?${revisionQuery(requirementId, stage, codebaseId)}`),

  get: async (
    requirementId: string,
    stage: string,
    revisionNo: number,
    codebaseId?: string | null,
  ): Promise<StageRevision> =>
    jget(`/api/agent/revisions/${revisionNo}?${revisionQuery(requirementId, stage, codebaseId)}`),

  /** 采用某一历史版本：该版变 current，草稿指针跟随，状态回 draft（需重新确认）。 */
  adopt: async (
    requirementId: string,
    stage: string,
    revisionNo: number,
    codebaseId?: string | null,
  ): Promise<{ ok: boolean; revision_no: number; status: string }> =>
    jreq("POST", `/api/agent/revisions/${revisionNo}/adopt?${revisionQuery(requirementId, stage, codebaseId)}`),

  /** 带署名与变更记录的 Markdown 文本（front-matter + 末尾变更表）。 */
  exportText: async (
    requirementId: string,
    stage: string,
    revisionNo?: number | null,
    codebaseId?: string | null,
  ): Promise<string> => {
    const q = new URLSearchParams(revisionQuery(requirementId, stage, codebaseId));
    if (revisionNo != null) q.set("revision_no", String(revisionNo));
    const r = await fetch(`/api/agent/revisions/export?${q.toString()}`);
    if (!r.ok) throw new Error(await errDetail(r, `导出失败 ${r.status}`));
    return r.text();
  },
};

export const locksApi = {
  list: async (requirementId?: string): Promise<{ locks: RequirementLock[] }> => {
    const q = requirementId ? `?requirement_id=${encodeURIComponent(requirementId)}` : "";
    return jget(`/api/agent/locks${q}`);
  },
  /** 管理员强制释放（节点失联时唯一出路）。
   *
   * `scopeKey` 必须带上锁自身的 scope：锁按 (需求, scope) 生成 rid，需求级是空串、
   * 代码库级是 codebase_id；漏传会去释放另一把（不存在的）锁并静默返回 false。 */
  forceRelease: async (
    requirementId: string,
    opts?: { scopeKey?: string | null; reason?: string },
  ): Promise<{ ok: boolean }> => {
    const q = new URLSearchParams();
    if (opts?.scopeKey) q.set("scope_key", opts.scopeKey);
    if (opts?.reason) q.set("reason", opts.reason);
    const s = q.toString();
    return jreq("DELETE", `/api/agent/locks/${encodeURIComponent(requirementId)}${s ? `?${s}` : ""}`);
  },
};
