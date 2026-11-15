"""forge · users API 路由（从 server.py 拆分，端点契约不变）"""
import os
import json
import re
import yaml
import asyncio
import uuid
import time
import hashlib
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

from fastapi import (
    APIRouter, HTTPException, Query, UploadFile, File, Request, Response,
    Header, Depends, BackgroundTasks,
)
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from pydantic import BaseModel

from .state import orchestrator, state, db, run_manager
from .deps import (
    _require_requirement_access, _require_admin, _public_user, _norm_collaborators,
    _session_cache_get, _session_cache_set, _session_cache_invalidate,
)
from .. import auth as auth_mod
from ..stage_config import (
    LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID, REFLECTION_GATE_KEY,
    RESEARCH_SECTIONS_KEY, ITERATION_KEY, REFLECTION_HISTORY_KEY, REFLECTION_STALE_KEY,
    REFLECTION_STALLED_KEY, FIX_MODE_KEY, CONFIRM_EXEMPTIONS_KEY, SECTION_FILL_KEY,
)
from ..code_review import REVIEW_STAGE_ID
from ..stage_ledger import ledger_auto_ingest_allowed
from ..stage_orchestrator import UpstreamPendingError
from ..stage_store import StageStateStore, ForgeDB, record_id_to_str, _sys_suffix
from ..llm_client import LLMClient, DEFAULT_PROXY_URL

logger = logging.getLogger(__name__)

router = APIRouter(tags=["users"])

# 登录安全（P2-4）：单 worker 进程内内存态限速（键 = 用户名|客户端IP，窗口内失败超阈值即拒绝）。
_LOGIN_FAIL_WINDOW_S = 60
_LOGIN_FAIL_MAX = 5
_login_fails: Dict[str, list] = {}  # key -> [fail_timestamp, ...]

class LoginRequest(BaseModel):
    username: str
    password: str




class CreateUserRequest(BaseModel):
    username: str
    password: str
    display_name: Optional[str] = None
    role: str = "member"      # admin | member




class UpdateUserRequest(BaseModel):
    display_name: Optional[str] = None
    password: Optional[str] = None   # 传则改密码
    role: Optional[str] = None
    disabled: Optional[bool] = None




def _login_rate_key(username: str, request: Request) -> str:
    client = request.client.host if request.client else "unknown"
    return f"{username}|{client}"




def _login_rate_limited(key: str) -> bool:
    now = time.time()
    stamps = _login_fails.get(key)
    if not stamps:
        return False
    stamps = [t for t in stamps if now - t < _LOGIN_FAIL_WINDOW_S]
    _login_fails[key] = stamps
    return len(stamps) >= _LOGIN_FAIL_MAX




def _record_login_failure(key: str) -> None:
    _login_fails.setdefault(key, []).append(time.time())




def _clear_login_failures(key: str) -> None:
    _login_fails.pop(key, None)


MIN_PASSWORD_LEN = 8




def _validate_password(pw: Optional[str]) -> None:
    if pw is None:
        return
    if len(pw) < MIN_PASSWORD_LEN:
        raise HTTPException(status_code=400, detail=f"密码长度至少 {MIN_PASSWORD_LEN} 位")




@router.post("/api/auth/login")
async def auth_login(req: LoginRequest, request: Request):
    """用户名 + 密码登录。成功返回会话令牌与用户（脱敏）。
    P2-4：窗口内失败次数超阈值触发限流（默认 60s 内 5 次），防口令爆破。"""
    key = _login_rate_key(req.username, request)
    if _login_rate_limited(key):
        raise HTTPException(
            status_code=429,
            detail="登录失败次数过多，请稍后再试",
            headers={"Retry-After": str(_LOGIN_FAIL_WINDOW_S)},
        )
    user = await db.get_user_by_username(req.username)
    if not user or user.get("disabled"):
        _record_login_failure(key)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not auth_mod.verify_password(req.password, user.get("password_hash")):
        _record_login_failure(key)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    _clear_login_failures(key)
    token = auth_mod.generate_token()
    await db.create_session(user.get("id"), token)
    return {"success": True, "token": token, "user": _public_user(user)}




@router.post("/api/auth/logout")
async def auth_logout(request: Request):
    """注销当前会话（令牌即时失效）。"""
    token = getattr(request.state, "token", "") or ""
    _session_cache_invalidate(token)  # 即时清缓存，避免登出后缓存仍命中旧用户
    await db.delete_session(token)
    return {"success": True}




@router.get("/api/auth/me")
async def auth_me(request: Request):
    """返回当前登录用户（脱敏）。依赖中间件注入的 request.state.user。"""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return {"user": _public_user(user)}




@router.get("/api/users")
async def list_users(request: Request):
    """列出全部用户（脱敏）。任意已登录用户可读（协作人选择需要）。"""
    if not getattr(request.state, "user", None):
        raise HTTPException(status_code=401, detail="未登录")
    users = await db.list_users()
    return {"users": [_public_user(u) for u in users]}




@router.post("/api/users")
async def create_user(req: CreateUserRequest, request: Request):
    """新建用户（admin 专用）。"""
    _require_admin(request)
    _validate_password(req.password)
    try:
        user = await db.create_user(
            req.username.strip(), req.password, display_name=req.display_name, role=req.role
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "user": _public_user(user)}




@router.put("/api/users/{user_id}")
async def update_user(user_id: str, req: UpdateUserRequest, request: Request):
    """更新用户（admin 专用）。"""
    _require_admin(request)
    # 不允许把唯一管理员降级 / 禁用导致系统无可用 admin——但允许多 admin，仅防止「最后一个 admin 被改成非 admin 或禁用」
    if req.role == "member" or req.disabled is True:
        target = await db.get_user(user_id)
        if target and target.get("role") == "admin":
            # 统计仍有几个可用 admin
            admins = [u for u in await db.list_users()
                      if u.get("role") == "admin" and not u.get("disabled")]
            if len(admins) <= 1:
                raise HTTPException(status_code=400, detail="至少需保留一名可用的管理员")
    try:
        _validate_password(req.password)
        user = await db.update_user(
            user_id, display_name=req.display_name, password=req.password,
            role=req.role, disabled=req.disabled,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"success": True, "user": _public_user(user)}




@router.delete("/api/users/{user_id}")
async def delete_user(user_id: str, request: Request):
    """删除用户（admin 专用，不可删除自己；不可删除最后一个管理员）。"""
    _require_admin(request)
    me = getattr(request.state, "user", None)
    if me and db._user_rid(me.get("id")) == db._user_rid(user_id):
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    target = await db.get_user(user_id)
    if target and target.get("role") == "admin":
        admins = [u for u in await db.list_users()
                  if u.get("role") == "admin" and not u.get("disabled")]
        if len(admins) <= 1:
            raise HTTPException(status_code=400, detail="至少需保留一名可用的管理员")
    await db.delete_user(user_id)
    # 级联清理需求里的协作人引用：旧实现只删账号与会话（sessions 由 db 层清理），
    # 需求中的悬空 id 会让侧栏继续显示这个协作者、而协作人多选框又没有对应按钮，
    # 表现为「无法删除协作人员」。db 替身无该方法时跳过，不影响既有测试。
    cleanup = getattr(db, "remove_collaborator_everywhere", None)
    if callable(cleanup):
        try:
            await cleanup(str(user_id))
        except Exception as e:
            logging.getLogger(__name__).warning(
                "清理协作人引用失败（%s）：%s", user_id, e)
    # 一并清理该用户的会话
    return {"success": True}


# ============ 人工确认 ============
