import { useCallback, useSyncExternalStore } from "react";

/**
 * 「模型方案」配置区的展开状态：会话级记忆，不落 localStorage。
 *
 * 为什么不放组件 state：看板一次只渲染当前激活的 StageCard，切换阶段会卸载重建；
 * 用户刚展开配置调整完，切到下一阶段又得重新展开。这里用模块级 Map 按
 * 「需求 id : 阶段 id」记住展开过的卡片，同一会话内切回仍保持展开，
 * 刷新页面则回到默认收起（避免把折叠状态变成需要管理的持久化偏好）。
 *
 * 用 useSyncExternalStore 而不是 useState + 事件：多个组件（卡片 / 页脚锚点）
 * 共享同一份状态，且 SSR / StrictMode 下快照一致。
 */
const openKeys = new Map<string, boolean>();
const listeners = new Set<() => void>();

function subscribe(cb: () => void) {
  listeners.add(cb);
  return () => { listeners.delete(cb); };
}

function emit() {
  listeners.forEach((fn) => fn());
}

/** 展开状态的 key：需求 + 阶段（不同需求的同名阶段互不干扰） */
export function modelPlanKey(requirementId?: string | null, stageId?: string): string {
  return `${requirementId ?? ""}:${stageId ?? ""}`;
}

export function useModelPlanDisclosure(key: string) {
  const open = useSyncExternalStore(
    subscribe,
    () => openKeys.get(key) === true,
    () => false,
  );
  const setOpen = useCallback((v: boolean) => {
    if (v) openKeys.set(key, true);
    else openKeys.delete(key);
    emit();
  }, [key]);
  // 从 store 直接读当前值，避免 toggle 闭包捕获到上一次渲染的 open
  const toggle = useCallback(() => {
    setOpen(!(openKeys.get(key) === true));
  }, [key, setOpen]);
  return { open, setOpen, toggle };
}

/** 仅供测试隔离用例之间互相污染 */
export function resetModelPlanDisclosure() {
  openKeys.clear();
  emit();
}
