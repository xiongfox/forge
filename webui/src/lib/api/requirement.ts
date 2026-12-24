// 需求 CRUD / 文档上传（由 api.ts 机械拆分而来，方法体零改写）。

import { errDetail, jget } from "./http";
import type {
  ReferenceSnapshot,
  Requirement,
  RequirementReference,
  RequirementSummary,
} from "./types";

export const requirementApi = {
  listRequirements: () => jget("/api/requirements").then((d) => d.requirements as Requirement[]),
  // P2-1：列表不含正文，按需按 id 取回（含 content）回填，供编辑器 / 全屏使用。
  getRequirement: (id: string) =>
    jget(`/api/requirements/${encodeURIComponent(id)}`).then((d) => d.requirement as Requirement),

  requirementsSummary: () => jget("/api/requirements/summary").then((d) => d.summaries as RequirementSummary[]),

  // URL 引用快照手动刷新（服务端重新抓取并落库；预取失败重试 / 内容已变化时用）
  refreshReferenceSnapshot: async (reqId: string, refId: string): Promise<ReferenceSnapshot> => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(reqId)}/references/${encodeURIComponent(refId)}/refresh`,
      { method: "POST" });
    if (!r.ok) throw new Error(await errDetail(r, `刷新快照失败 (${r.status})`));
    const d = await r.json();
    return d.snapshot as ReferenceSnapshot;
  },

  createRequirement: async (
    title: string,
    content: string,
    collaborators?: string[],
    lifecycle?: { owner?: string; priority?: string; due?: string },
  ) => {
    const r = await fetch("/api/requirements", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title,
        content,
        collaborators: collaborators ?? [],
        owner: lifecycle?.owner,
        priority: lifecycle?.priority,
        due: lifecycle?.due,
      }),
    });
    if (!r.ok) throw new Error(await errDetail(r, `创建需求失败 ${r.status}`));
    return (await r.json()).requirement as Requirement;
  },

  updateRequirement: async (
    requirementId: string,
    title: string,
    content: string,
    references?: RequirementReference[],
    collaborators?: string[],
    lifecycle?: { owner?: string; priority?: string; due?: string; status?: string; closed_reason?: string },
  ) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title,
        content,
        references,
        collaborators,
        owner: lifecycle?.owner,
        priority: lifecycle?.priority,
        due: lifecycle?.due,
        status: lifecycle?.status,
        closed_reason: lifecycle?.closed_reason,
      }),
    });
    if (!r.ok) throw new Error(await errDetail(r, `更新需求失败 ${r.status}`));
    return (await r.json()).requirement as Requirement;
  },

  // 只更新配置字段（协作人 / 生命周期属性），不触碰标题、正文与引用。
  // 用于「需求配置」独立入口：内容编辑走主区视图、配置走轻量弹窗，两个视图各自只提交
  // 自己负责的字段，避免任一视图把对方未保存的改动误清空。后端 PUT 对未传字段原样保留，
  // 且「仅改协作人/引用不标 stale」——所以这里不需要、也不应传 title/content。
  updateRequirementFields: async (
    requirementId: string,
    patch: { collaborators?: string[]; owner?: string; priority?: string; due?: string },
  ) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error(await errDetail(r, `更新需求配置失败 ${r.status}`));
    return (await r.json()).requirement as Requirement;
  },

  // 只更新生命周期字段（status / closed_reason 等），不触碰标题与正文。
  // 用于「关闭 / 重开需求」这类不涉及内容编辑的动作，避免误清空标题正文。
  setRequirementStatus: async (
    requirementId: string,
    patch: { status?: string; closed_reason?: string },
  ) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: patch.status, closed_reason: patch.closed_reason }),
    });
    if (!r.ok) throw new Error(await errDetail(r, `更新需求状态失败 ${r.status}`));
    return (await r.json()).requirement as Requirement;
  },

  // 软删（归档）：默认 status=archived，保留全部关联数据，可从回收站恢复。
  archiveRequirement: async (requirementId: string, reason?: string) => {
    const qs = reason ? `?reason=${encodeURIComponent(reason)}` : "";
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}${qs}`, {
      method: "DELETE",
    });
    if (!r.ok) throw new Error(await errDetail(r, `归档需求失败 ${r.status}`));
    return (await r.json()) as { success: boolean; id: string; archived: boolean; status?: string; closed_reason?: string };
  },

  // 从回收站恢复被软删的需求（status 回 open）。
  restoreRequirement: async (requirementId: string) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}/restore`, {
      method: "POST",
    });
    if (!r.ok) throw new Error(await errDetail(r, `恢复需求失败 ${r.status}`));
    return (await r.json()) as { success: boolean; id: string; restored: boolean; status?: string };
  },

  // 回收站：列出全部软删（status=archived）需求，按归档时间倒序。
  listArchivedRequirements: async () => {
    const r = await fetch("/api/requirements/archived");
    if (!r.ok) throw new Error(await errDetail(r, `加载回收站失败 ${r.status}`));
    return (await r.json()).requirements as Requirement[];
  },

  // 一步式「上传文档 → 新建需求」：创建主记录 + 文档落盘原子完成，不再有两步式中间态。
  // file 字段是浏览器侧已转换为 Markdown 的纯文本；sourceNames 仅用于标题兜底与日志。
  createRequirementFromDoc: async (
    title: string, markdown: string, collaborators: string[], sourceNames: string[],
  ) => {
    const fd = new FormData();
    // 文件名固定为 .md：后端会拒绝原始二进制扩展名（docx/pdf 已在浏览器侧转换）
    fd.append("file", new Blob([markdown], { type: "text/markdown" }), "requirement.md");
    fd.append("title", title);
    fd.append("collaborators", JSON.stringify(collaborators));
    fd.append("source_name", sourceNames[0] || title);
    const r = await fetch("/api/requirements/from-doc", { method: "POST", body: fd });
    if (!r.ok) throw new Error(await errDetail(r, `上传创建需求失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean; requirement: Requirement; doc_path: string; doc_name: string;
    };
  },

  // 上传需求文档：form-data 的 file 字段为「已转换好的 Markdown」文本，后端落盘为 <需求名称>.md
  uploadRequirementDoc: async (requirementId: string, file: Blob, originalName: string) => {
    const fd = new FormData();
    fd.append("file", file, originalName);
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}/doc`, {
      method: "POST",
      body: fd,
    });
    // 透出服务端 detail（如「超出 20MB」「含二进制内容」），别只报一个状态码
    if (!r.ok) throw new Error(await errDetail(r, `上传需求文档失败 ${r.status}`));
    return (await r.json()) as { success: boolean; requirement: Requirement; doc_path: string; doc_name: string };
  },

  // 多代码库：返回「聚焦系统」的阶段列表 + 各系统胶囊进度（done/running/waiting）。
};
