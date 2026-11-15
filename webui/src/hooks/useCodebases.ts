import { useCallback, useEffect, useRef, useState } from "react";
import { api, type CodebaseBinding } from "../lib/api";

/**
 * useCodebases：从 App 上帝组件中抽出的「关联代码库 / 当前系统作用域」hook（P1-4）。
 *
 * 负责：需求绑定的代码库列表（驱动胶囊系统条）、当前选中的「系统」(codebase_id) 作用域，
 * 以及绑定增删改后的刷新 refreshCodebases。
 * 关联代码库的维护入口已并入「编辑需求」弹窗，本 hook 不再持有独立弹窗的开关态。
 * 阶段总览 / 各系统进度（codebaseStatuses）由 refreshStages 一并下发，仍保留在 App；
 * 本 hook 只承载「代码库集合 + 选中系统」这一关注点，便于多代码库需求下的作用域切换逻辑内聚。
 */
export function useCodebases() {
  // 当前需求绑定的代码库列表（驱动胶囊系统条；需在选中需求时加载）
  const [codebases, setCodebases] = useState<CodebaseBinding[]>([]);
  // 当前选中的「系统」（代码库 id）；null = 全部（跨系统汇总 overview 上下文）。
  // 胶囊系统条切换它，并作为后续阶段运行的作用域（run_stage 的 codebase_id）。
  const [currentCodebaseId, setCurrentCodebaseId] = useState<string | null>(null);
  // 加载 / 刷新当前需求绑定的代码库（驱动胶囊系统条；绑定增删改后由 CodebasePanel 回调触发）
  const refreshCodebases = useCallback(async (id: string) => {
    try { setCodebases(await api.listCodebases(id)); }
    catch { /* ignore */ }
  }, []);

  return {
    codebases, setCodebases,
    currentCodebaseId, setCurrentCodebaseId,
    refreshCodebases,
  };
}

/**
 * useAllCodebaseNames：侧栏「📦 N」徽标的数据源（每张卡片只显示数量，Hover 出名称列表）。
 *
 * 为什么前端批量拉：/api/requirements/summary 不返回代码库绑定，而后端以 reload=False 启动，
 * 改后端加字段必须重启整个服务（用户手工起的环境不该被 UI 微调打断）。这里按需求 id 并发
 * 拉取已有接口（listCodebases），带进程内缓存 + refreshKey 失效，避免重复请求与 N+1 反复打。
 * - ids 变化只补拉新增 id；绑定增删改后 bump refreshKey 清空缓存重取。
 * - 单次最多取前 60 个需求，防止超大工作区在首屏打出成百上千个请求。
 * - 单个需求失败按「无绑定」处理，不影响其它卡片（Promise 全部 resolve，不会 reject）。
 */
export function useAllCodebaseNames(ids: string[], refreshKey = 0) {
  const [namesById, setNamesById] = useState<Record<string, string[]>>({});
  const cache = useRef<Record<string, string[]>>({});
  const lastRefresh = useRef(refreshKey);
  const key = ids.join("|");

  useEffect(() => {
    let cancelled = false;
    const list = ids.slice(0, 60);
    // 绑定被改过 → 之前缓存的名称可能已过期，整批重取
    if (lastRefresh.current !== refreshKey) {
      cache.current = {};
      lastRefresh.current = refreshKey;
    }
    const missing = list.filter((id) => !(id in cache.current));
    if (!missing.length) {
      setNamesById({ ...cache.current });
      return;
    }
    // 先占位，避免同一批 id 在 effect 重入时被重复请求
    missing.forEach((id) => { cache.current[id] = []; });
    Promise.all(missing.map(async (id) => {
      try {
        const cbs = await api.listCodebases(id);
        return [id, cbs.map((c) => c.name || c.git_url || "未命名代码库")] as const;
      } catch {
        return [id, [] as string[]] as const;
      }
    })).then((rows) => {
      if (cancelled) return;
      rows.forEach(([id, names]) => { cache.current[id] = names; });
      setNamesById({ ...cache.current });
    });
    return () => { cancelled = true; };
    // key 是 ids 的稳定字符串化，避免每次 render 新数组导致 effect 空转
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, refreshKey]);

  return namesById;
}
