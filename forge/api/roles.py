"""forge · 角色注册表 API。

- GET    /api/roles                    列出角色 + 人格 + 被谁引用（任意登录用户可读，
                                      新建阶段的角色关联下拉要用）；
- PUT    /api/admin/roles/{name}/prompt 管理员改人格（写库 + 递增 version + 热生效）；
- PUT    /api/admin/roles/{name}/tools  管理员改工具白名单（**安全字段**：会拼进 CLI 的
                                      `--allowedTools`，绝不能跟人格编辑一起对普通用户放开）；
- POST   /api/admin/roles               管理员新增角色；
- DELETE /api/admin/roles/{name}        管理员删除角色（被引用即拒绝）；
- GET    /api/admin/roles/export        导出为 agents.yaml 文本（用于新环境首启）。

角色 id **不可改**：它是提示词文件名 / 覆盖键 / 依赖图键，改名会静默打断多处。
写库与校验都在 `role_service`，本层只做权限校验与转发（「新逻辑进服务」）。
"""

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from typing import List

from .state import orchestrator
from .deps import _require_admin
from .. import role_service

logger = logging.getLogger(__name__)
router = APIRouter(tags=["roles"])


class RolePromptReq(BaseModel):
    system_prompt: str


class RoleToolsReq(BaseModel):
    allowed_tools: List[str] = []


class RoleCreateReq(BaseModel):
    name: str
    label: str = ""
    system_prompt: str = ""
    allowed_tools: List[str] = []


def _actor_name(admin: dict) -> str:
    """从已校验的管理员会话里取操作者名（写进 `updated_by`，用于回答「谁改的」）。"""
    return str((admin or {}).get("username") or "admin")


async def _resync() -> int:
    """写库后把内存那份换掉，使下一次运行立即用上新值。

    必须走 `sync_roles`（控制面唯一装载入口），不能就地改 `orchestrator.llm.config`：
    两处各写一套，「谁能改角色」的答案就会随调用路径变化。
    """
    return await orchestrator.sync_roles()


@router.get("/api/roles")
async def api_list_roles():
    """列出角色（名称 / 人格 / 引用）。全局配置，任意登录用户可读。"""
    return {"roles": await role_service.list_roles(orchestrator.forge_db)}


@router.put("/api/admin/roles/{name}/prompt")
async def api_update_role_prompt(name: str, body: RolePromptReq, request: Request):
    """管理员编辑角色人格：写库 + 递增版本 + 立即热生效，无需重启后端。"""
    actor = _actor_name(_require_admin(request))
    prompt = body.system_prompt or ""
    # 人格不能清空成纯空白：否则系统消息被跳过，又把角色变成「静默裸跑」。
    # 确需移除人格时应删除角色（会拦引用），而不是留一个空人格。
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="人格内容不能为空")
    try:
        result = await role_service.update_role_prompt(
            orchestrator.forge_db, name, prompt, actor=actor)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    count = await _resync()
    logger.info("角色人格已更新: role=%s by=%s changed=%s roles=%d",
                name, actor, result["changed"], count)
    return {"ok": True, "name": name, "changed": result["changed"],
            "version": result["version"], "roles_loaded": count}


@router.put("/api/admin/roles/{name}/tools")
async def api_update_role_tools(name: str, body: RoleToolsReq, request: Request):
    """管理员改工具白名单（安全字段：build 阶段会拼成 CLI 的 --allowedTools）。"""
    actor = _actor_name(_require_admin(request))
    try:
        result = await role_service.update_role_tools(
            orchestrator.forge_db, name, body.allowed_tools, actor=actor)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    count = await _resync()
    return {"ok": True, "name": name, "changed": result["changed"],
            "version": result["version"], "allowed_tools": body.allowed_tools,
            "roles_loaded": count}


@router.post("/api/admin/roles")
async def api_create_role(body: RoleCreateReq, request: Request):
    """新增角色（builtin=false：人工创建，导出时一并写回种子文件）。"""
    actor = _actor_name(_require_admin(request))
    try:
        result = await role_service.create_role(
            orchestrator.forge_db, body.name, label=body.label,
            system_prompt=body.system_prompt,
            allowed_tools=body.allowed_tools, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    count = await _resync()
    return {"ok": True, **result, "roles_loaded": count}


@router.delete("/api/admin/roles/{name}")
async def api_delete_role(name: str, request: Request):
    """删除角色。被任何阶段 / 模板 / 自定义阶段引用即拒绝（否则该角色静默裸跑）。"""
    _require_admin(request)
    try:
        result = await role_service.delete_role(orchestrator.forge_db, name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        # 引用拦截走 409：这是「当前状态不允许」，不是请求格式错误
        raise HTTPException(status_code=409, detail=str(e))
    count = await _resync()
    return {"ok": True, **result, "roles_loaded": count}


@router.get("/api/admin/roles/export")
async def api_export_roles(request: Request):
    """导出角色注册表为 agents.yaml 文本（不写盘；写盘属运维动作，不放在 GET 里）。"""
    _require_admin(request)
    return await role_service.export_yaml(orchestrator.forge_db)
