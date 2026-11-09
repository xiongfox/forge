import { useEffect, useState, useCallback } from "react";
import { api, getToken, setUnauthorizedHandler, type User } from "../lib/api";

/**
 * useAuth：从 App 上帝组件中抽出的认证态 hook。
 *
 * 负责：启动校验已有会话、注册未授权(401)回调、登出、拉取用户列表。
 * 抽出后 App 不再直接持有 token/user 的管理逻辑，降低回归面（P1-4）。
 */
export function useAuth() {
  const [authUser, setAuthUser] = useState<User | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [users, setUsers] = useState<User[]>([]);

  const refreshUsers = useCallback(async () => {
    try {
      const list = await api.listUsers();
      setUsers(list);
    } catch {
      /* 非 admin 或网络异常忽略；协作人选择将在对话框内按需提示 */
    }
  }, []);

  useEffect(() => {
    // 任何 401 都强制回到登录页（清空当前用户 + 标记已校验）
    setUnauthorizedHandler(() => {
      setAuthUser(null);
      setAuthChecked(true);
    });
    let cancelled = false;
    (async () => {
      if (!getToken()) {
        setAuthChecked(true);
        return;
      }
      try {
        const me = await api.me();
        if (cancelled) return;
        setAuthUser(me);
        await refreshUsers();
      } catch {
        if (cancelled) return;
        setAuthUser(null);
      } finally {
        if (!cancelled) setAuthChecked(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [refreshUsers]);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      /* 即使后端注销失败也清本地态 */
    }
    setAuthUser(null);
    setAuthChecked(true);
  }, []);

  return { authUser, authChecked, users, refreshUsers, logout, setAuthUser };
}
