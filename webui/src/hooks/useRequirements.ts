import { useEffect, useState, useCallback } from "react";
import { api, type Requirement } from "../lib/api";

/** 上次选中需求的 localStorage 键（与 reqOrder 同范式：前端本地记忆，不动后端存储模型） */
const LAST_SELECTED_KEY = "forge:last-requirement:v1";

/** 读取「上次选中的需求 id」：刷新页面后据此恢复工作上下文，避免每次都落回空态重新查找 */
export function readLastRequirementId(): string | null {
  try { return localStorage.getItem(LAST_SELECTED_KEY); } catch { return null; }
}

/** 清除「上次选中」记录：需求已不存在（被删除 / 换了数据源）时调用，避免指向失效 id */
export function clearLastRequirementId(): void {
  try { localStorage.removeItem(LAST_SELECTED_KEY); } catch { /* 隐私模式等场景忽略 */ }
}

/**
 * useRequirements：从 App 上帝组件中抽出的「需求列表 + 选中」hook（P1-4）。
 *
 * 负责：拉取需求列表、维护选中需求、选中时按需回填正文（P2-1 列表不再返回正文）。
 * 抽出后 App 不再直接持有需求数据的加载 / 选中 / 正文回填逻辑，降低回归面。
 *
 * 选中态额外持久化到 localStorage（仅记 id）：返回工作台时自动回到上次的需求，
 * 是「首页每次都是空态」这一摩擦的最小成本解 —— 若将来升级为服务端「最近访问」，
 * 只需替换 readLastRequirementId / setSelectedId 内部的读写实现，调用方无需改动。
 */
export function useRequirements() {
  const [requirements, setRequirements] = useState<Requirement[]>([]);
  const [selectedId, setSelectedIdState] = useState<string | null>(null);
  // 列表是否已完成首次拉取：启动恢复要等它，避免「列表还没回来就判定上次需求不存在」
  const [reqLoaded, setReqLoaded] = useState(false);

  // 选中即落盘；清空选中同步清盘，避免残留指向已失效的需求
  const setSelectedId = useCallback((v: string | null) => {
    setSelectedIdState(v);
    try {
      if (v) localStorage.setItem(LAST_SELECTED_KEY, v);
      else localStorage.removeItem(LAST_SELECTED_KEY);
    } catch { /* 写失败不影响主流程（如隐私模式禁用 localStorage） */ }
  }, []);

  const refreshRequirements = useCallback(async () => {
    try { setRequirements(await api.listRequirements()); }
    catch { /* ignore */ }
    finally { setReqLoaded(true); }
  }, []);

  // P2-1：列表不再返回正文（避免大负载）。选中需求时按需取回正文回填，供编辑器 / 全屏使用。
  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
    (async () => {
      try {
        const full = await api.getRequirement(selectedId);
        if (cancelled) return;
        setRequirements((prev) =>
          prev.map((r) => (r.id === selectedId
            ? { ...r, content: full.content, clarification: full.clarification }
            : r))
        );
      } catch { /* ignore */ }
    })();
    return () => { cancelled = true; };
  }, [selectedId]);

  const selectedRequirement = selectedId
    ? requirements.find((r) => r.id === selectedId) ?? null
    : null;

  return {
    requirements,
    setRequirements,
    selectedId,
    setSelectedId,
    selectedRequirement,
    refreshRequirements,
    // 首拉是否完成：调用方据此区分「还在加载」与「确实没有需求」
    reqLoaded,
  };
}
