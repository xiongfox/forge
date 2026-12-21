// 认证与用户管理（由 api.ts 机械拆分而来，方法体零改写）。

import { setToken } from "./http";
import type {
  User,
} from "./types";

export const userApi = {
  // ---- 认证 ----
  login: async (username: string, password: string): Promise<User> => {
    const r = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `登录失败 ${r.status}`);
    setToken(body.token);
    return body.user as User;
  },

  logout: async (): Promise<void> => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } catch {
      /* 忽略网络错误，本地清空令牌即可 */
    }
    setToken(null);
  },

  // 当前登录用户（依赖后端中间件注入，无需传 token）
  me: async (): Promise<User> => {
    const r = await fetch("/api/auth/me");
    if (!r.ok) throw new Error("未登录");
    const d = await r.json();
    return d.user as User;
  },

  // ---- 用户管理（list 任意已登录可读，用于协作人选择；增删改需 admin）----
  listUsers: async (): Promise<User[]> => {
    const r = await fetch("/api/users");
    if (!r.ok) throw new Error((await r.json()).detail || `获取用户失败 ${r.status}`);
    const d = await r.json();
    return d.users as User[];
  },

  createUser: async (spec: {
    username: string;
    password: string;
    display_name?: string;
    role?: "admin" | "member";
  }): Promise<User> => {
    const r = await fetch("/api/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(spec),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `创建用户失败 ${r.status}`);
    return (await r.json()).user as User;
  },

  updateUser: async (
    id: string,
    patch: {
      display_name?: string;
      password?: string;
      role?: "admin" | "member";
      disabled?: boolean;
    },
  ): Promise<User> => {
    const r = await fetch(`/api/users/${encodeURIComponent(id)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `更新用户失败 ${r.status}`);
    return (await r.json()).user as User;
  },

  deleteUser: async (id: string): Promise<void> => {
    const r = await fetch(`/api/users/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!r.ok) throw new Error((await r.json()).detail || `删除用户失败 ${r.status}`);
  },
};
