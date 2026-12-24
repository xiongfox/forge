import { useState } from "react";
import { api, type Requirement, type RequirementReference, type RequirementSummary } from "../lib/api";
import { fileToMarkdown } from "../lib/docConvert";

/**
 * useRequirementActions：从 App 上帝组件中抽出的「需求域」hook（G10 第三步）。
 *
 * 覆盖一个需求从「创建 / 关联文档」到「编辑正文 / 重置产出」的全生命周期人工动作：
 * - 创建：弹窗开关 + 创建成功后刷新摘要 / 列表并载入新需求
 * - 编辑：编辑弹窗目标（按 id 派生，避免弹窗内上传附件后引用列表不同步）
 * - 上传：浏览器侧转 Markdown → 落盘为需求文档 → 刷新本地需求与摘要
 * - 重置：需求管理弹窗 + 不可撤销重置（阶段文档 / 台账 / 评审范围全清）
 *
 * 状态仍留在 hook 内（而非 App），弹窗只接收 props；跨域依赖以 deps 注入，
 * 对外暴露与原组件同名的 state 与 handler，调用点零改动。
 */

type Push = (m: string, k?: "ok" | "err" | "info") => void;

export interface RequirementActionsDeps {
  selectedId: string | null;
  /** 清掉看板选中态：归档当前需求后调用，避免看板停留在已隐藏的需求上（幽灵看板） */
  clearSelection: () => void;
  /** 当前系统作用域：重置需求后按同一作用域刷新台账，保持与重置前一致的视角 */
  currentCodebaseId: string | null;
  requirements: Requirement[];
  setRequirements: React.Dispatch<React.SetStateAction<Requirement[]>>;
  setSummaries: React.Dispatch<React.SetStateAction<RequirementSummary[]>>;
  /** 载入某需求的阶段总览（切换 / 新建后进入看板） */
  loadRequirement: (id: string) => Promise<void>;
  refreshRequirements: () => Promise<void>;
  refreshMeta: () => Promise<unknown>;
  refreshStages: (id: string, codebaseId?: string | null) => Promise<unknown>;
  refreshLedger: (id: string, cb?: string | null) => Promise<void>;
  refreshCodebases: (id: string) => Promise<unknown>;
  push: Push;
}

export function useRequirementActions(deps: RequirementActionsDeps) {
  const {
    selectedId, clearSelection, currentCodebaseId, requirements, setRequirements, setSummaries,
    loadRequirement, refreshRequirements, refreshMeta,
    refreshStages, refreshLedger, refreshCodebases, push,
  } = deps;

  const [createOpen, setCreateOpen] = useState(false);
  // 左侧需求列表「编辑」快速入口的弹窗：仅存目标需求 id，需求对象实时从 requirements 派生，
  // 避免弹窗内上传附件后引用列表不同步。非空即弹窗打开（直接编辑态），与选中/专注模式无关。
  const [editDialogId, setEditDialogId] = useState<string | null>(null);
  const editDialogReq = editDialogId ? requirements.find((r) => r.id === editDialogId) ?? null : null;

  // 需求管理弹窗（系统打磨阶段：一键重置需求）
  const [reqMgmtOpen, setReqMgmtOpen] = useState(false);
  const [reqMgmtBusy, setReqMgmtBusy] = useState(false);
  // 重置需求的目标需求：由左侧需求卡片上的重置按钮触发，可能与当前选中需求不同
  const [resetTargetId, setResetTargetId] = useState<string | null>(null);

  // 左侧需求列表「编辑」快速入口：直接打开编辑弹窗（与是否选中需求 / 专注模式无关）。
  // 关键：列表接口为了省负载不返回 content / references（P2-1），若直接拿列表记录当
  // 弹窗数据源，正文会是空的，「保存修改」会把需求原文清空并把所有阶段标 stale ——
  // 于是「只想删个协作人」也会变成破坏性操作。故打开前先按 id 拉全量回填，
  // 失败仍用列表兜底、不阻断编辑。看板加载保持 fire-and-forget，不拖慢弹窗。
  const handleEditRequirement = async (id: string) => {
    if (id !== selectedId) {
      loadRequirement(id);
    }
    try {
      const full = await api.getRequirement(id);
      setRequirements((prev) =>
        prev.map((m) => (m.id === id ? { ...m, ...full } : m)),
      );
    } catch {
      /* 拉取失败仍打开弹窗（列表记录兜底），不因网络问题卡住编辑 */
    }
    setEditDialogId(id);
  };

  // 编辑并保存「需求原文」（含引用 / 协作人员）：回写后端，并就地刷新本地列表状态（按 id 保存，供弹窗/面板共用）
  const saveRequirementById = async (
    id: string, title: string, content: string,
    references?: RequirementReference[], collaborators?: string[],
    lifecycle?: { owner?: string; priority?: string; due?: string; status?: string; closed_reason?: string },
  ) => {
    const updated = await api.updateRequirement(id, title, content, references, collaborators, lifecycle);
    setRequirements((prev) =>
      prev.map((m) =>
        m.id === id
          ? {
              ...m,
              name: updated.name,
              content: updated.content,
              doc_path: updated.doc_path ?? null,
              doc_name: updated.doc_name ?? null,
              references: (updated.references as RequirementReference[]) ?? references ?? m.references ?? [],
              collaborators: (updated.collaborators as string[]) ?? collaborators ?? m.collaborators ?? [],
              owner: updated.owner,
              priority: updated.priority,
              due: updated.due,
              status: updated.status,
              closed_reason: updated.closed_reason,
              updated_at: updated.updated_at,
            }
          : m,
      ),
    );
    // 同步侧栏摘要标题
    setSummaries((prev) =>
      prev.map((s) => (s.id === id ? { ...s, name: updated.name } : s)),
    );
    // 需求文档变更 → 后端已将所有已执行阶段标记为 stale，立即刷新看板展示「需重跑」提示
    await refreshStages(id);
    push("需求原文已保存（相关阶段已标记为需重新运行并确认）", "ok");
  };

  // 主区「内容编辑」视图专用：只提交标题 / 正文 / 引用，不传配置字段。
  // 后端 PUT 对未传字段原样保留，所以不会碰到协作人 / 负责人 / 优先级 / 截止——
  // 于是「配置弹窗未保存的改动」不会被这里覆盖。原 saveRequirementById 保留给全量场景。
  const saveRequirementContent = async (
    id: string, title: string, content: string, references?: RequirementReference[],
  ) => {
    const updated = await api.updateRequirement(id, title, content, references);
    setRequirements((prev) =>
      prev.map((m) =>
        m.id === id
          ? {
              ...m,
              name: updated.name,
              content: updated.content,
              doc_path: updated.doc_path ?? null,
              doc_name: updated.doc_name ?? null,
              references: (updated.references as RequirementReference[]) ?? references ?? m.references ?? [],
              updated_at: updated.updated_at,
            }
          : m,
      ),
    );
    setSummaries((prev) => prev.map((s) => (s.id === id ? { ...s, name: updated.name } : s)));
    // 正文变化 → 后端已标记所有已执行阶段 stale，立刻刷新看板展示「需重跑」提示
    await refreshStages(id);
    push("需求内容已保存（相关阶段已标记为需重新运行并确认）", "ok");
  };

  // 「需求配置」弹窗专用：只提交协作人 / 负责人 / 优先级 / 截止，不传标题 / 正文 / 引用。
  // 配置变更不改需求文档，后端不会标 stale——所以这里不刷阶段，只刷本地需求与侧栏摘要。
  const saveRequirementConfig = async (
    id: string,
    patch: { collaborators?: string[]; owner?: string; priority?: string; due?: string },
  ) => {
    const updated = await api.updateRequirementFields(id, patch);
    setRequirements((prev) =>
      prev.map((m) =>
        m.id === id
          ? {
              ...m,
              collaborators: (updated.collaborators as string[]) ?? m.collaborators ?? [],
              owner: updated.owner,
              priority: updated.priority,
              due: updated.due,
              updated_at: updated.updated_at,
            }
          : m,
      ),
    );
    await refreshMeta();
    push("需求配置已保存", "ok");
  };

  // 面板内「编辑需求」复用：以当前选中需求保存（协作人员由编辑弹窗单独保存，这里不传）
  const handleSaveRequirement = async (
    title: string, content: string, references?: RequirementReference[], collaborators?: string[],
  ) => {
    if (!selectedId) return;
    await saveRequirementById(selectedId, title, content, references, collaborators);
  };

  // 把「已转换为 Markdown 的文档」落盘为 <需求名称>.md，并刷新本地需求状态
  const applyDocUpload = async (
    id: string,
    res: { requirement: { name: string; content?: string; doc_path?: string | null; doc_name?: string | null; updated_at?: string } },
  ) => {
    const req = res.requirement;
    setRequirements((prev) =>
      prev.map((m) =>
        m.id === id
          ? { ...m, name: req.name, content: req.content, doc_path: req.doc_path ?? null, doc_name: req.doc_name ?? null, updated_at: req.updated_at }
          : m,
      ),
    );
    setSummaries((prev) => prev.map((s) => (s.id === id ? { ...s, name: req.name } : s)));
    if (id === selectedId) await refreshStages(id);
  };

  // 需求原文面板「上传文档」：浏览器侧转换 → 上传 → 刷新
  const handleUploadDoc = async (file: File) => {
    if (!selectedId) return;
    const md = await fileToMarkdown(file);
    // 后端只收「已转换好的 Markdown」：文件名必须是 .md，原始 docx/pdf 名字会被
    // 二进制扩展名白名单拒绝（见 api/requirements.py::_read_requirement_markdown）。
    const res = await api.uploadRequirementDoc(
      selectedId,
      new Blob([md], { type: "text/markdown" }),
      `${file.name.replace(/\.[^.]+$/, "")}.md`,
    );
    await applyDocUpload(selectedId, res);
    push("需求文档已上传并转换为 Markdown，相关阶段已标记需重新运行", "ok");
  };

  const handleCreated = async (id: string) => {
    await refreshMeta();
    await refreshRequirements();
    await loadRequirement(id);
    push("需求已创建并进入", "ok");
  };

  // 需求管理 · 一键重置需求：六阶段文档（含待确认 / 已确认事项）+ 跨系统契约台账
  // （整条记录删除：条目 / 候选 / 墓碑 / 归档 / 定稿标记一并清空，不留「待重建」中间态）
  // + 评审范围待确认事项全部清空，并把需求状态回到「未开始 / 待运行」
  // （reset_requirement_outputs 会删除全部阶段状态记录，前端 refreshMeta 重算摘要即生效）。
  const handleResetClick = (id: string) => {
    setResetTargetId(id);
    setReqMgmtOpen(true);
  };
  // 关闭需求管理弹窗：同时清掉目标 id（否则下次从别的入口打开会残留上一个目标名）
  const closeResetDialog = () => {
    setReqMgmtOpen(false);
    setResetTargetId(null);
  };
  const handleResetOutputs = async () => {
    const targetId = resetTargetId ?? selectedId;
    if (!targetId) return;
    if (!window.confirm(
      "重置需求会丢弃其全部产出：\n" +
      "· 全部六个阶段的产出文档（含各自的待确认事项与已确认事项）\n" +
      "· 跨系统交互契约台账（条目 / 候选 / 旧归档一并删除，不保留待重建状态）\n" +
      "· 评审范围待确认事项\n" +
      "· 需求状态将回到「未开始 / 待运行」\n\n" +
      "代码库绑定 / 阶段提示词配置 / 需求原文 会保留。\n此操作不可撤销，是否继续？"
    )) return;
    setReqMgmtBusy(true);
    try {
      const r = await api.resetRequirementOutputs(targetId);
      await refreshStages(targetId);
      await refreshLedger(targetId, currentCodebaseId);
      await refreshCodebases(targetId);
      // 关键：侧栏需求卡片的状态 Badge 由 summaries（refreshMeta）驱动，而非 requirements；
      // 不清它，清空后卡片仍显示旧的「已完成 / 进行中」。reset_requirement_outputs 已删除
      // 全部阶段状态记录，refreshMeta 重算摘要后状态会回到「未开始 / 待运行」。
      await refreshMeta();
      push(
        `已重置需求：${r.stages_cleared ?? 0} 份阶段文档` +
        (r.ledger
          ? `、台账 ${r.ledger.entries_before ?? 0} 条契约`
            + (r.ledger.candidates_before ? ` / ${r.ledger.candidates_before} 条候选` : "")
            + " 已删除"
          : "") +
        (r.review_scope_cleared ? `、${r.review_scope_cleared} 份评审范围` : "") +
        " 已清空，状态回到「未开始 / 待运行」，可重新跑各阶段。", "ok");
      setReqMgmtOpen(false);
      setResetTargetId(null);
    } catch (e) {
      push("重置需求失败：" + (e as Error).message, "err");
    } finally {
      setReqMgmtBusy(false);
    }
  };

  // 关闭需求：status=closed（保留在列表，可筛选「已关闭」；与归档不同，不隐藏）
  const closeRequirement = async (id: string, reason?: string) => {
    const updated = await api.setRequirementStatus(id, { status: "closed", closed_reason: reason });
    setRequirements((prev) =>
      prev.map((m) => (m.id === id ? { ...m, status: updated.status, closed_reason: updated.closed_reason } : m)),
    );
    push("需求已关闭", "ok");
  };

  // 重开需求：status=closed → open（关闭是双行道，不能让「关闭」变成单行道）
  const reopenRequirement = async (id: string) => {
    const updated = await api.setRequirementStatus(id, { status: "open" });
    setRequirements((prev) =>
      prev.map((m) => (m.id === id ? { ...m, status: updated.status, closed_reason: updated.closed_reason } : m)),
    );
    push("需求已重开", "ok");
  };

  // 归档需求（软删）：从列表隐藏，可在回收站恢复
  const archiveRequirement = async (id: string, reason?: string) => {
    await api.archiveRequirement(id, reason);
    setRequirements((prev) => prev.filter((m) => m.id !== id));
    setSummaries((prev) => prev.filter((s) => s.id !== id));
    setEditDialogId(null);
    // 归档的若是当前看板需求，必须清掉选中态——软删数据还在会被继续显示运行，
    // 但列表里已找不到它，形成「幽灵看板」。清掉后回首页概览。
    if (id === selectedId) clearSelection();
    await refreshMeta();
    push("需求已归档（可在侧栏回收站恢复）", "ok");
  };

  return {
    createOpen, setCreateOpen,
    editDialogId, setEditDialogId, editDialogReq,
    reqMgmtOpen, reqMgmtBusy, resetTargetId,
    handleEditRequirement,
    saveRequirementById,
    saveRequirementContent,
    saveRequirementConfig,
    handleSaveRequirement,
    applyDocUpload,
    handleUploadDoc,
    handleCreated,
    handleResetClick,
    closeResetDialog,
    handleResetOutputs,
    closeRequirement,
    reopenRequirement,
    archiveRequirement,
  };
}
