import { useCallback, useRef, useState } from "react";
import { api, type StageInfo, type ReviewScope, type CodebaseBinding } from "../lib/api";
import type { SystemStatus } from "../lib/stageView";

/**
 * useStages：从 App 上帝组件中抽出的「阶段总览」hook（G10 收尾一刀）。
 *
 * 覆盖看板主区所需的全部阶段级状态与数据加载：
 * - 状态：stages / content / codebaseStatuses / reviewScope / viewingStage /
 *   editingStage / editingDirty / loading，以及编辑态守卫用的 editingStateRef
 * - 动作：loadRequirement（切换需求→拉取该需求在各系统的阶段总览与产出）、
 *   refreshStages（按系统刷新阶段总览，含各阶段正文）、gateGuide（门禁引导跳转）
 *
 * 取舍：
 * - 跨域副作用（切换需求时连带 setSelectedId / setCurrentCodebaseId / setCodebases）
 *   以 deps 注入，hook 只负责「阶段总览」这一个域；ledger 域的刷新仍在 App 编排层（
 *   它需要同时改 stages 与 ledger 两个域，留 App 更自然）。
 * - 对外暴露与原组件同名的 state / setter / 方法，调用点零改动。
 */

type Push = (m: string, k?: "ok" | "err" | "info") => void;

export interface StageViewDeps {
  /** 切换需求时连带写回选中态（来自 useRequirements） */
  setSelectedId: (v: string | null) => void;
  /** 当前系统作用域（来自 useCodebases）：refreshStages 省略参数时跟随它 */
  currentCodebaseId: string | null;
  /** 切换需求时连带重置系统作用域（来自 useCodebases） */
  setCurrentCodebaseId: (v: string | null) => void;
  /** 切换需求时连带刷新关联代码库列表（来自 useCodebases） */
  setCodebases: React.Dispatch<React.SetStateAction<CodebaseBinding[]>>;
  push: Push;
}

export interface StageViewState {
  stages: StageInfo[];
  content: Record<string, string | null>;
  codebaseStatuses: Record<string, SystemStatus>;
  reviewScope: ReviewScope | null;
  viewingStage: string | null;
  editingStage: boolean;
  editingDirty: boolean;
  loading: boolean;
  /** 编辑态守卫的最新快照（编辑中 / 有未保存改动），避免把 editingStage 塞进每个 useCallback 依赖 */
  editingStateRef: React.MutableRefObject<{ stage: boolean; dirty: boolean }>;
  setStages: React.Dispatch<React.SetStateAction<StageInfo[]>>;
  setContent: React.Dispatch<React.SetStateAction<Record<string, string | null>>>;
  setCodebaseStatuses: React.Dispatch<React.SetStateAction<Record<string, SystemStatus>>>;
  setReviewScope: React.Dispatch<React.SetStateAction<ReviewScope | null>>;
  setViewingStage: (v: string | null) => void;
  setEditingStage: (v: boolean) => void;
  setEditingDirty: (v: boolean) => void;
  setLoading: (v: boolean) => void;
  loadRequirement: (id: string) => Promise<void>;
  refreshStages: (id: string, codebaseId?: string | null) => Promise<StageInfo[]>;
  gateGuide: (groups: { id: string; name: string; count: number }[]) => void;
  /**
   * 右侧 step / 流程进度条：任意节点切换 → 中间只看该环节（点击即联动，无查看/编辑按钮）。
   * 防丢失守卫：编辑态有未保存改动时，切换环节会静默丢弃草稿，先提示确认；用户取消则不切。
   */
  handleSwitch: (id: string) => void;
}

export function useStages(deps: StageViewDeps): StageViewState {
  const { setSelectedId, currentCodebaseId, setCurrentCodebaseId, setCodebases, push } = deps;

  const [stages, setStages] = useState<StageInfo[]>([]);
  const [content, setContent] = useState<Record<string, string | null>>({});
  // 各系统（代码库）的阶段完成度：{codebase_id: done|running|waiting}，由 /api/stages
  // 一并下发（服务端按 (需求, 阶段, 系统) 全量产出统计，不受当前聚焦系统影响），
  // 使胶囊配色反映每个系统自己的进度，而不是当前看板的进度。
  const [codebaseStatuses, setCodebaseStatuses] = useState<Record<string, SystemStatus>>({});
  // 评审范围（review 阶段）：从需求绑定的代码库自动确定（整条分支 + 需求名称关键词）。
  const [reviewScope, setReviewScope] = useState<ReviewScope | null>(null);
  // 中间看板：一次只展示一个环节（viewingStage 为空时落到「当前环节」）
  const [viewingStage, setViewingStage] = useState<string | null>(null);
  // 该环节是否处于编辑态（右侧 step「修改」会直接进入，无弹窗）
  const [editingStage, setEditingStage] = useState(false);
  // 编辑态草稿是否相对已保存内容改动：配合 StageCard.onDirtyChange，用于离开编辑态前的防丢失守卫
  const [editingDirty, setEditingDirty] = useState(false);
  const [loading, setLoading] = useState(false);
  // 编辑态守卫读取最新值而无需把 editingStage/editingDirty 加入依赖（避免重建相关 useCallback）
  const editingStateRef = useRef({ stage: false, dirty: false });
  editingStateRef.current = { stage: editingStage, dirty: editingDirty };

  // 选择需求 → 加载阶段 + 各阶段产出；重置到当前环节
  const loadRequirement = useCallback(async (id: string) => {
    // 防丢失守卫：编辑态有未保存改动时，切换需求会静默丢弃草稿，先提示确认。
    // A5：守卫必须排在**任何状态写入之前**——用户取消时不能先改 selectedId /
    // viewingStage，否则「当前需求」指向新 id，而 stages / content / ledger 仍是旧需求
    // 数据，后续确认 / 保存 / 运行都会把旧内容写进新需求且毫无提示。
    if (editingStateRef.current.stage && editingStateRef.current.dirty) {
      if (!window.confirm("当前阶段有未保存的编辑，切换需求将丢失这些修改。确定离开吗？")) return;
    }
    setSelectedId(id);
    setViewingStage(null);
    setEditingStage(false);
    setEditingDirty(false);
    // 切换需求：重置「当前系统」上下文（不同需求的代码库集合不同，避免选中串号）
    setCurrentCodebaseId(null);
    setLoading(true);
    try {
      const cbs = await api.listCodebases(id);
      setCodebases(cbs);
      // 去掉「全部」后，始终需要一个明确的系统作用域：默认选中第一个代码库；无库时回落 null（条上只留「管理」入口）
      const initialCb = cbs[0]?.id ?? null;
      setCurrentCodebaseId(initialCb);
      // 阶段总览按「聚焦系统」拉取：各系统产出独立，先定系统再取该系统的阶段状态
      const { stages: sts, codebaseStatuses: cbStatuses } = await api.listStages(id, initialCb);
      setStages(sts);
      setCodebaseStatuses(cbStatuses);
      const outs = await Promise.all(
        sts.map((s) => api.getOutput(id, s.id, "draft", initialCb).then((o) => [s.id, o.content] as const))
      );
      const map: Record<string, string | null> = {};
      outs.forEach(([sid, c]) => { map[sid] = c; });
      setContent(map);
      // 评审范围：从需求绑定的代码库自动解析（失败/无绑定按「未配置」处理，review 运行前会引导绑定）
      try { setReviewScope(await api.getReviewScope(id, initialCb)); }
      catch { setReviewScope(null); }
    } catch (e) {
      push("加载阶段失败：" + (e as Error).message, "err");
    } finally {
      setLoading(false);
    }
  }, [push]);

  // codebaseId 省略时跟随「当前选中系统」：阶段产出按 (需求, 阶段, 系统) 独立存储，
  // 漏传会取到「无系统」视角，导致看板错显 / 胶囊进度错算。
  const refreshStages = useCallback(async (id: string, codebaseId?: string | null) => {
    const cb = codebaseId !== undefined ? codebaseId : currentCodebaseId;
    const { stages: sts, codebaseStatuses: cbStatuses } = await api.listStages(id, cb);
    setStages(sts);
    setCodebaseStatuses(cbStatuses);
    const outs = await Promise.all(
      sts.map((s) => api.getOutput(id, s.id, "draft", cb).then((o) => [s.id, o.content] as const))
    );
    const map: Record<string, string | null> = {};
    outs.forEach(([sid, c]) => { map[sid] = c; });
    setContent(map);
    return sts;   // 返回最新总览：供调用方按需读取刷新后的阶段状态
  }, [currentCodebaseId]);

  // 运行 / 确认门禁引导：把上游未确认的待确认事项按阶段汇总，提示并跳转到首个未确认阶段。
  const gateGuide = (groups: { id: string; name: string; count: number }[]) => {
    if (groups.length === 0) return;
    const detail = groups.map((g) => `「${g.name}」${g.count} 项`).join("、");
    push(`待确认事项未完成：${detail}。已定位到「${groups[0].name}」阶段，请先逐项确认`, "info");
    setViewingStage(groups[0].id);
  };

  // 右侧 step / 流程进度条：任意节点切换 → 中间只看该环节（点击即联动，无查看/编辑按钮）。
  // 防丢失守卫：编辑态有未保存改动时，切换环节会静默丢弃草稿，先提示确认；用户取消则不切。
  const handleSwitch = useCallback((id: string) => {
    if (editingStateRef.current.stage && editingStateRef.current.dirty) {
      if (!window.confirm("当前阶段有未保存的编辑，切换环节将丢失这些修改。确定离开吗？")) return;
    }
    setViewingStage(id);
    setEditingStage(false);
    setEditingDirty(false);
  }, [setViewingStage, setEditingStage, setEditingDirty]);

  return {
    stages, content, codebaseStatuses, reviewScope, viewingStage, editingStage, editingDirty, loading, editingStateRef,
    setStages, setContent, setCodebaseStatuses, setReviewScope, setViewingStage, setEditingStage, setEditingDirty, setLoading,
    loadRequirement, refreshStages, gateGuide, handleSwitch,
  };
}
