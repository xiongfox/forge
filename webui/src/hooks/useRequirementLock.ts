import { useCallback, useEffect, useRef, useState } from "react";
import { locksApi, type RequirementLock } from "../lib/api";

/**
 * useRequirementLock：当前需求「是否被某次执行占着」的唯一采集入口。
 *
 * 为什么需要轮询而不是事件推送：锁是**别人**在自己机器上抢的，本浏览器没参与那次
 * 交互，没有任何事件会到达它。用户打开需求时若无提示，点了运行才撞 409 —— 那时候
 * 再解释已经晚了（他会以为按钮坏了）。所以选中需求期间低频轮询一次占用状态。
 *
 * 三条取舍：
 * 1. **不做乐观更新**：抢锁 / 释放都由后端裁决，本 hook 只读 + 触发刷新，
 *    绝不在前端维护「我觉得有人占着」的影子状态（那必然与库里的真相漂移）。
 * 2. **失败不清空**：一次网络抖动就把「有人占着」抹掉，会让用户看到按钮亮着、
 *    点下去又被拒。保留上一次结果，等下一轮覆盖。
 * 3. **释放后立刻刷新**：强制释放返回 ok 不等于「已可运行」（可能有另一把 scope 的锁），
 *    以刷新结果为准。
 */

/** 轮询间隔：锁的争抢以「人」为粒度（分钟级），15s 足够发现且不打扰库。 */
export const LOCK_POLL_MS = 15000;

export function useRequirementLock(requirementId: string | null, opts?: {
  /** 关闭轮询（如需求未选中 / 无权访问时） */
  enabled?: boolean;
}) {
  const enabled = opts?.enabled ?? true;
  const [locks, setLocks] = useState<RequirementLock[]>([]);
  const [releasing, setReleasing] = useState(false);
  // 「成功采到过」：调用方据此判断「没有锁」是**已知事实**还是「还没问到」。
  // 只成功才置 true——采集失败时空结果不代表「没人占着」，不能拿它去否定已有的冲突凭据。
  const [loaded, setLoaded] = useState(false);
  // 竞态护栏：切需求后旧请求回来不得覆盖新需求的占用状态
  const reqRef = useRef<string | null>(requirementId);

  useEffect(() => {
    reqRef.current = requirementId;
    // 切需求立刻清空：上一需求的占用条串到新需求上是纯粹的误导
    setLocks([]);
    setLoaded(false);
  }, [requirementId]);

  const refresh = useCallback(async () => {
    const rid = requirementId;
    if (!rid) {
      setLocks([]);
      setLoaded(false);
      return;
    }
    try {
      const res = await locksApi.list(rid);
      if (reqRef.current !== rid) return;   // 已切走的旧响应丢弃
      setLocks(res.locks || []);
      setLoaded(true);
    } catch {
      // 采集失败保持上一次结果（见文件头取舍 2），不抛给页面
    }
  }, [requirementId]);

  useEffect(() => {
    if (!requirementId || !enabled) return;
    let stop = false;
    let timer: number | undefined;
    const tick = async () => {
      await refresh();
      if (stop) return;
      timer = window.setTimeout(tick, LOCK_POLL_MS);
    };
    void tick();
    return () => {
      stop = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [requirementId, enabled, refresh]);

  /** 管理员强制释放；成功与否都以刷新后的库状态为准。 */
  const forceRelease = useCallback(async (reason?: string): Promise<boolean> => {
    if (!requirementId) return false;
    setReleasing(true);
    try {
      const target = locks[0];
      const res = await locksApi.forceRelease(requirementId, {
        scopeKey: target?.scope_key ?? null,
        reason,
      });
      return !!res.ok;
    } catch {
      return false;
    } finally {
      setReleasing(false);
      await refresh();
    }
  }, [requirementId, locks, refresh]);

  return { locks, lock: locks[0] ?? null, loaded, refresh, forceRelease, releasing };
}
