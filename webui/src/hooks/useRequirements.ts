import { useEffect, useState, useCallback } from "react";
import { api, type Requirement } from "../lib/api";

/**
 * useRequirements：从 App 上帝组件中抽出的「需求列表 + 选中」hook（P1-4）。
 *
 * 负责：拉取需求列表、维护选中需求、选中时按需回填正文（P2-1 列表不再返回正文）。
 * 抽出后 App 不再直接持有需求数据的加载 / 选中 / 正文回填逻辑，降低回归面。
 */
export function useRequirements() {
  const [requirements, setRequirements] = useState<Requirement[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const refreshRequirements = useCallback(async () => {
    try { setRequirements(await api.listRequirements()); } catch { /* ignore */ }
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
          prev.map((r) => (r.id === selectedId ? { ...r, content: full.content } : r))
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
  };
}
