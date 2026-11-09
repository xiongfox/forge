import { useCallback, useState } from "react";
import { api, type CodebaseBinding } from "../lib/api";

/**
 * useCodebases：从 App 上帝组件中抽出的「关联代码库 / 当前系统作用域」hook（P1-4）。
 *
 * 负责：需求绑定的代码库列表（驱动胶囊系统条）、当前选中的「系统」(codebase_id) 作用域、
 * 「代码库」弹窗开关态，以及绑定增删改后的刷新 refreshCodebases。
 * 阶段总览 / 各系统进度（codebaseStatuses）由 refreshStages 一并下发，仍保留在 App；
 * 本 hook 只承载「代码库集合 + 选中系统」这一关注点，便于多代码库需求下的作用域切换逻辑内聚。
 */
export function useCodebases() {
  // 当前需求绑定的代码库列表（驱动胶囊系统条；需在选中需求时加载）
  const [codebases, setCodebases] = useState<CodebaseBinding[]>([]);
  // 当前选中的「系统」（代码库 id）；null = 全部（跨系统汇总 overview 上下文）。
  // 胶囊系统条切换它，并作为后续阶段运行的作用域（run_stage 的 codebase_id）。
  const [currentCodebaseId, setCurrentCodebaseId] = useState<string | null>(null);
  // 关联代码库：入口常驻导航条（弹窗打开），不占主区版面
  const [codebaseOpen, setCodebaseOpen] = useState(false);

  // 加载 / 刷新当前需求绑定的代码库（驱动胶囊系统条；绑定增删改后由 CodebasePanel 回调触发）
  const refreshCodebases = useCallback(async (id: string) => {
    try { setCodebases(await api.listCodebases(id)); }
    catch { /* ignore */ }
  }, []);

  return {
    codebases, setCodebases,
    currentCodebaseId, setCurrentCodebaseId,
    codebaseOpen, setCodebaseOpen,
    refreshCodebases,
  };
}
