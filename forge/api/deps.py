"""forge · 共享依赖（认证 / 会话缓存 / 公开用户视图），供各 router 复用"""
import logging
import time
from typing import Optional, Dict, Any

from fastapi import Request, HTTPException

from .. import auth as auth_mod
from ..stage_store import record_id_to_str
from .state import orchestrator, state, db, run_manager

logger = logging.getLogger(__name__)

# P1-2：进程内 token→user 短 TTL 缓存（与 server.py 的 auth_middleware 共享同一份，
# 故随 _session_cache_* 助手一并放在本模块；仅作读放大优化，不参与鉴权决策）。
_SESSION_CACHE_TTL = 30.0  # 秒
_session_cache: Dict[str, tuple] = {}

def _session_cache_get(token: str):
    if not token:
        return None
    item = _session_cache.get(token)
    if item is None:
        return None
    ts, user = item
    if (time.monotonic() - ts) > _SESSION_CACHE_TTL:
        _session_cache.pop(token, None)
        return None
    return user




def _session_cache_set(token: str, user) -> None:
    if token and user is not None:
        _session_cache[token] = (time.monotonic(), user)




def _session_cache_invalidate(token: str) -> None:
    _session_cache.pop(token, None)




def _public_user(u: dict) -> dict:
    """去掉 password_hash，统一对外暴露用户结构。"""
    uid = u.get("id")
    if uid is not None and not isinstance(uid, str):
        uid = record_id_to_str(uid)
    return {
        "id": uid,
        "username": u.get("username"),
        "display_name": u.get("display_name"),
        "role": u.get("role", "member"),
        "disabled": bool(u.get("disabled", False)),
        "created_at": u.get("created_at"),
        "updated_at": u.get("updated_at"),
    }




def _norm_collaborators(rec: dict) -> set:
    """需求记录中的协作人 id 归一化为字符串集合（兼容 RecordID 对象 / None）。"""
    out = set()
    for c in (rec.get("collaborators") or []):
        out.add(c if isinstance(c, str) else record_id_to_str(c))
    return out




async def _require_requirement_access(request: Request, requirement_id: str) -> dict:
    """需求访问权校验（协作可见性）：admin 或该需求的协作人方可继续。

    - 需求不存在 → 404；
    - 已登录但既非 admin 也非协作人 → 403（前端提示后应刷新列表）；
    - 通过则返回需求记录本身（调用方可直接复用，避免重复查询）。
    """
    rec = await db.get_requirement(requirement_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"需求不存在: {requirement_id}")
    user = getattr(request.state, "user", None)
    if user and user.get("role") == "admin":
        return rec
    uid = user.get("id") if user else None
    if uid and uid in _norm_collaborators(rec):
        return rec
    raise HTTPException(status_code=403, detail="无权访问该需求：你不在该需求的协作人员中")




def _require_admin(request: Request):
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


# ============ 登录安全（P2-4）============
# 单 worker 进程内内存态限速：键为「用户名|客户端IP」，窗口内失败次数超阈值即拒绝。
# 注意：多 worker 时各进程独立计数（与 P3-4 单 worker 设计一致），非分布式限速。
# 登录失败限速的内存态（_LOGIN_FAIL_WINDOW_S / _LOGIN_FAIL_MAX / _login_fails）已迁至
# forge/api/users.py（随 _login_rate_* 助手一并放在使用侧）。


