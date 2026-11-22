"""forge · 角色人格管理 API。

- GET  /api/roles                 列出内置角色 + 人格 + 被哪些内置阶段引用（任意登录用户可读，
                                  供新建阶段的角色关联下拉使用）；
- PUT  /api/admin/roles/{name}/prompt  管理员编辑某角色人格（写回 agents.yaml + 热重载）。

角色**只能改人格文本，不能改 id**（role 名是提示词文件名 / 覆盖键 / 依赖图键）。
写盘与 YAML 处理在 role_service，本层只做权限校验与转发（符合「新逻辑进服务」）。
"""

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .state import orchestrator
from .deps import _require_admin
from .. import role_service

logger = logging.getLogger(__name__)
router = APIRouter(tags=["roles"])


class RolePromptReq(BaseModel):
    system_prompt: str


@router.get("/api/roles")
async def api_list_roles():
    """列出内置角色（名称 / 人格 / 内置阶段引用）。全局配置，任意登录用户可读。"""
    return {"roles": role_service.list_roles()}


@router.put("/api/admin/roles/{name}/prompt")
async def api_update_role_prompt(name: str, body: RolePromptReq, request: Request):
    """管理员编辑角色人格：写回 agents.yaml（保留注释）+ 立即热重载，无需重启后端。"""
    admin = _require_admin(request)
    prompt = body.system_prompt or ""
    # 人格不能清空成纯空白：否则系统消息被跳过，又把角色变成「静默裸跑」。
    # 若确需移除人格，应改走配置文件并同步删掉阶段关联，这里只接受有内容的文本。
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="人格内容不能为空")
    try:
        result = role_service.update_role_prompt(name, prompt)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (OSError, ValueError) as e:
        raise HTTPException(status_code=500, detail=f"人格写回失败: {e}")

    # 写盘成功后热重载内存，使下一次阶段运行立即用上新人格。
    count = orchestrator.llm.reload_agents()
    logger.info("角色人格已更新: role=%s by=%s changed=%s roles=%d",
                name, admin.get("username"), result["changed"], count)
    return {"ok": True, "name": name, "changed": result["changed"], "roles_loaded": count}
