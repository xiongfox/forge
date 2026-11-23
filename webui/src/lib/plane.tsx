/**
 * 部署角色（控制面 / 执行面）的前端判据。
 *
 * 后端 `/health` 返回 `{"status":"ok","role":"control"|"standalone"}`。
 * 控制面实例没有本机代码库 / 执行器，执行类端点会返回 501
 * （`forge/plane.py` 是那一侧的唯一判据）。这里只做**镜像**：把能力差异提前显示出来，
 * 不让用户点一个注定失败的按钮。真正的门禁仍在服务端——前端禁用只是体验，
 * 不是安全边界。
 *
 * 默认值 `executionAvailable: true`：未加载完成、请求失败、或组件在单测里脱离 Provider
 * 渲染时，行为与改造前完全一致（不隐藏任何入口）。宁可短暂多显示一个按钮，
 * 也不要因为探针失败就把单机版的功能藏起来。
 */
import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "./api";

export type PlaneRole = string | null;

export interface PlaneView {
  role: PlaneRole;
  /** 当前实例能否在本机执行（运行阶段、评审采集、改本机配置等）。 */
  executionAvailable: boolean;
}

export const PlaneContext = createContext<PlaneView>({ role: null, executionAvailable: true });

/** 唯一的角色判定：只有明确的 control 才关执行入口，其它取值一律按可用处理。 */
export function isControlRole(role: PlaneRole): boolean {
  return typeof role === "string" && role.trim().toLowerCase() === "control";
}

export function usePlane(): PlaneView {
  return useContext(PlaneContext);
}

/** 拉一次 /health 并把角色广播给整棵树。登录前也能拉（该探针在后端鉴权白名单里）。 */
export function PlaneProvider({ children }: { children: ReactNode }) {
  const [role, setRole] = useState<PlaneRole>(null);

  useEffect(() => {
    let cancelled = false;
    // Promise.resolve 包裹：api 在测试里常被 vi.mock 成返回 undefined，不能让探针把渲染炸掉。
    Promise.resolve(api.getHealth?.())
      .then((d) => { if (!cancelled) setRole(d?.role ?? "standalone"); })
      .catch(() => { /* 探针失败按单机处理：不藏功能 */ });
    return () => { cancelled = true; };
  }, []);

  const value = useMemo<PlaneView>(
    () => ({ role, executionAvailable: !isControlRole(role) }),
    [role],
  );
  return <PlaneContext.Provider value={value}>{children}</PlaneContext.Provider>;
}
