// 跨系统交互契约台账（由 api.ts 机械拆分而来，方法体零改写）。

import { errDetail } from "./http";
import type {
  InteractionLedger,
  LedgerEntryStatus,
  LedgerUnregistered,
} from "./types";

export const ledgerApi = {
  // 条目级确认复用上面的 confirmPending（stage="interaction_ledger"）。
  getInteractionLedger: async (
    requirementId: string, codebaseId?: string | null, autoIngest = true
  ) => {
    const qs = new URLSearchParams();
    if (codebaseId) qs.set("codebase_id", codebaseId);
    qs.set("auto_ingest", autoIngest ? "true" : "false");
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger?${qs.toString()}`
    );
    if (!r.ok) throw new Error(await errDetail(r, `读取交互契约台账失败 ${r.status}`));
    return (await r.json()) as InteractionLedger;
  },

  // 代码反查：代码里有、台账没记的跨系统交互（只读提示，不拦门禁）。
  // 单独一个接口是因为要 walk 全部绑定仓库（后端按仓库缓存 600s）；
  // force=true 强制重扫——刚补完代码 / 切过分支时用。
  getUnregisteredInteractions: async (requirementId: string, force = false) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/unregistered?force=${force ? "true" : "false"}`
    );
    if (!r.ok) throw new Error(await errDetail(r, `反查漏写交互失败 ${r.status}`));
    return (await r.json()) as LedgerUnregistered;
  },

  // 漏写清单的人工决定：采纳（要补录）/ 忽略（确认不是漏写）/ 撤销。
  // 没有这两个动作，「反查提示准不准」永远没有分母（discover_adopt_rate）。
  setUnregisteredDecision: async (
    requirementId: string,
    body: { kind?: string; caller_id?: string; callee_id?: string; iface: string;
            decision: "adopted" | "ignored" | "clear" },
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/unregistered/decisions`,
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    );
    if (!r.ok) throw new Error(await errDetail(r, `记录漏写决定失败 ${r.status}`));
    return r.json();
  },

  ingestInteractionLedger: async (requirementId: string, force = false) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/ingest?force=${force ? "true" : "false"}`,
      { method: "POST" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `归并交互契约失败 ${r.status}`));
    return r.json();
  },

  // 重建台账：清空既有条目（含已确认）后按各系统现有 research 重新入账，ID 从 C-1 重排。
  // 用于历史条目由旧提示词 / 旧解析规则生成（缺方向、缺代码依据、iface 解析错）的场景。
  // 按「双方系统代码佐证」口径重判全部条目状态（存量校准）。
  // dryRun=true 只回报影响面；规则变更后用它先看「哪些已确认会回落待确认」再落库。
  rejudgeInteractionLedger: async (
    requirementId: string, dryRun = true, propagate = true
  ): Promise<{
    success: boolean; total: number; dry_run: boolean;
    to_draft: number; to_confirmed: number;
    // 无法核实的绑定库（未 clone / 路径失效）：此时「全降级」可能只是没核实，不是真缺证据
    cannot_verify?: string[];
    note?: string;
    changed: { id: string; iface: string; from: string; to: string; confidence: string; missing: string[] }[];
  }> => {
    const qs = `dry_run=${dryRun ? "true" : "false"}&propagate=${propagate ? "true" : "false"}`;
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/rejudge?${qs}`,
      { method: "POST" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `状态重判失败 ${r.status}`));
    return r.json();
  },

  rebuildInteractionLedger: async (requirementId: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/rebuild`,
      { method: "POST" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `重建台账失败 ${r.status}`));
    return r.json();
  },

  // 清空台账：只清空、**不**自动重新入账（对比 rebuild = 清空 + 立刻按 research 重灌）。
  // 破坏性操作：后端要求显式 confirm=true；清空后各系统自 plan 起标 stale、门禁拦住直到重建。
  resetInteractionLedger: async (requirementId: string, operator?: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/reset`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: true, operator: operator || "human" }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `清空台账失败 ${r.status}`));
    return r.json();
  },

  // 一键重置需求：六阶段文档（含待确认 / 已确认事项）+ 跨系统交互契约台账
  // （整条记录删除：条目 / 候选 / 墓碑 / 归档 / 定稿标记一并清空）+ 评审范围待确认事项全部清空，
  // 并把需求状态回到「未开始 / 待运行」。破坏性操作：后端要求显式 confirm=true。
  resetRequirementOutputs: async (
    requirementId: string,
    opts?: { clearLedger?: boolean; operator?: string }
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/outputs/reset`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          confirm: true,
          clear_ledger: opts?.clearLedger ?? true,
          operator: opts?.operator || "human",
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `重置需求失败 ${r.status}`));
    return r.json();
  },

  // 删除单条条目：已确认条目须 allowConfirmed=true（等于单方面废弃一条已对齐的契约，
  // 会传导全部系统 stale）。被删的 C-x 编号不复用。
  deleteInteractionEntry: async (
    requirementId: string,
    entryId: string,
    allowConfirmed = false,
    codebaseId?: string | null
  ) => {
    const qs = new URLSearchParams();
    qs.set("allow_confirmed", allowConfirmed ? "true" : "false");
    if (codebaseId) qs.set("codebase_id", codebaseId);
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/entries/${encodeURIComponent(entryId)}?${qs.toString()}`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `删除契约条目失败 ${r.status}`));
    return r.json();
  },

  // 编辑单条契约内容（接口名 / 契约要点 / 调用方向），不顺带确认。
  // 与「补正 / 裁决」的区别：那个是「改 + 拍板」一步到已确认，这个是纯改内容。
  // 服务端会版本 +1、对端系统 stale、并清掉下游文档里的旧投影与该条目的 [C-x] 引用。
  editInteractionEntry: async (
    requirementId: string,
    entryId: string,
    patch: { iface?: string | null; detail?: string | null; direction?: string | null },
    codebaseId?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/entries/${encodeURIComponent(entryId)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          iface: patch.iface ?? null,
          detail: patch.detail ?? null,
          direction: patch.direction ?? null,
          codebase_id: codebaseId ?? null,
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `编辑契约条目失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean;
      entry_id: string;
      changed: boolean;
      was_confirmed: boolean;
      status: LedgerEntryStatus;
      version: number;
      iface_changed?: boolean;
      direction_changed?: boolean;
      stale_systems?: string[];
      purged_docs?: number;
    };
  },

  // 条目级确认 / 争议裁决：resolution 非空表示人工裁决（覆盖契约要点、版本 +1、传导对端 stale）；
  // iface 非空表示改写「接口/事件」名称（如去掉「（待定）」标注）
  confirmInteractionEntry: async (
    requirementId: string,
    entryId: string,
    resolution?: string | null,
    codebaseId?: string | null,
    iface?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/${encodeURIComponent(entryId)}/confirm`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          resolution: resolution ?? null,
          codebase_id: codebaseId ?? null,
          iface: iface ?? null,
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `确认契约条目失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean;
      entry_id: string;
      status: LedgerEntryStatus;
      version: number;
      version_changed: boolean;
      all_confirmed: boolean;
    };
  },

  // 候选 → 正式契约（人工转正）：人看过对端文档 / 确认过接口约定，直接背书。
  // 转正后仍不自动闭环，走正常确认；代码补齐时后端也会自动转正。
  // 人工改判条目「是否属于本需求范围」：链路判定只是提示，人必须能改回来。
  // out 不删除条目，只是不投影 / 不拦门禁 / 不计入概览；auto = 撤掉人工结论交回链路判定。
  setLedgerEntryScope: async (requirementId: string, entryId: string, scope: "in" | "out" | "auto") => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/entries/` +
        `${encodeURIComponent(entryId)}/scope`,
      { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope }) }
    );
    if (!r.ok) throw new Error(await errDetail(r, `设置范围失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean; entry_id: string; scope: string; locked?: boolean;
    };
  },

  promoteInteractionCandidate: async (requirementId: string, candidateId: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/candidates/` +
        `${encodeURIComponent(candidateId)}/promote`,
      { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `候选转正失败 ${r.status}`));
    return (await r.json()) as { success: boolean; promoted: string; entries: number };
  },

  // 忽略一条候选（它本就不是契约，重跑 research 再出现是合理的）
  dismissInteractionCandidate: async (requirementId: string, candidateId: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/candidates/` +
        `${encodeURIComponent(candidateId)}`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `忽略候选失败 ${r.status}`));
    return (await r.json()) as { success: boolean; dismissed: string };
  },

  // 合并两条「其实是同一个接口」的契约：保留 primaryId，删除 duplicateId（合并要点/依据/来源）
  mergeInteractionEntries: async (
    requirementId: string,
    primaryId: string,
    duplicateId: string,
    codebaseId?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/merge`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          primary_id: primaryId,
          duplicate_id: duplicateId,
          codebase_id: codebaseId ?? null,
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `合并契约条目失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean;
      merged: string;
      into: string;
      status: LedgerEntryStatus;
      was_confirmed: boolean;
      total: number;
    };
  },
};
