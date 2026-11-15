"""forge · 管理员阶段模板 API（仅内置阶段的内容字段：prompt / acceptance / skills）。

管理员维护的模板仅作为「新需求模板」：在创建需求时播种到该需求的阶段覆盖层
（仅写入与 sdlc.yaml 默认不同的内容字段），不影响已存在需求，也不在运行时即时全局生效。
所有端点须管理员权限（_require_admin）；自定义阶段由创建人维护，不走本接口。

**roles 不在模板维护范围内**：角色是执行该阶段的 agent 人设（`run_agent_stream(roles[0])`），
属于运行期配置，由 sdlc.yaml 决定；把它放进「新需求模板」只会让同一阶段在不同需求里
换个 agent，没有实际收益，所以这个字段已从编辑面撤掉（也不再生效播种）。
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .state import orchestrator, db
from .deps import _require_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["stage-templates"])

# 管理员只能维护「内容字段」；结构字段（name / order / kind / enabled 等）由 sdlc.yaml 管控。
# roles 已下线（见模块 docstring），这里不再列出。
_CONTENT_FIELDS = ("prompts", "acceptance", "skills")


class StageTemplateReq(BaseModel):
    prompts: Optional[Dict[str, str]] = None   # key(main/子阶段角色) -> 提示词；与默认逐项合并
    acceptance: Optional[List[str]] = None     # 整体替换；null=恢复默认
    skills: Optional[List[str]] = None         # 整体替换；null=恢复默认


def _catalog_prompt_items(stage: dict) -> List[Dict[str, Any]]:
    """把某内置阶段的默认提示词展开为 [{key, role, label, default_prompt}] 列表。

    `role` 只对 multi_doc 有值：它既是提示词存储键，也是界面上「这条提示词挂在哪个
    子阶段」的锚点（doc 阶段固定为 main，没有角色概念）。
    """
    if stage.get("kind") == "multi_doc":
        return [
            {"key": ph["role"], "role": ph["role"],
             "label": f"子阶段 · {ph.get('label') or ph['role']}",
             "default_prompt": ph.get("prompt", "")}
            for ph in stage.get("phases", [])
        ]
    return [{"key": "main", "role": None, "label": "主提示词",
             "default_prompt": stage.get("prompt", "")}]


def _placeholders(sid: str, stage: dict, name_of: Callable[[str], str]) -> List[Dict[str, str]]:
    """该阶段提示词里可用的占位符清单（供管理界面「点一下就插入」）。

    与运行期替换口径一致：
    - `{requirement_content}` 需求正文；
    - `{inputs.<上游阶段>}` 上游已确认产出（按**默认流程**的依赖，需求里改了 DAG 后会更多）；
    - `{phase.<前序子阶段 role>}` 多角色文档中前序子阶段的产出；
    - `{code_changes}` 仅评审阶段：按代码库 / 分支 / 时间窗采集到的 git 变更。
    """
    out: List[Dict[str, str]] = [
        {"token": "{requirement_content}", "desc": "需求正文（Markdown）"},
    ]
    for up in stage.get("input_doc_types") or []:
        out.append({
            "token": f"{{inputs.{up}}}",
            "desc": f"上游「{name_of(up)}」的已确认产出",
        })
    if stage.get("kind") == "multi_doc":
        for ph in stage.get("phases") or []:
            out.append({
                "token": f"{{phase.{ph['role']}}}",
                "desc": f"前序子阶段「{ph.get('label') or ph['role']}」的产出",
            })
    if sid == "review":
        out.append({
            "token": "{code_changes}",
            "desc": "本次评审的代码变更（按代码库 / 分支 / 时间窗采集）",
        })
    return out


def _field_view(default_val: Any, tpl_val: Any) -> Dict[str, Any]:
    """单个内容字段的默认值 / 模板值 / 是否已定制视图。"""
    return {
        "default": default_val,
        "template": tpl_val,
        "customized": tpl_val is not None and tpl_val != default_val,
    }


@router.get("/api/admin/stage-templates")
async def list_stage_templates(request: Request):
    """列出全部内置阶段 + 其模板内容（与 sdlc.yaml 默认合并展示）。

    返回每阶段：prompts（逐项，含 role / 健康检查）/ acceptance / skills 的默认值与
    模板值、阶段级 placeholders（可用占位符），以及整体是否已定制。
    一次拿全，便于管理员面板渲染——编辑提示词时不希望再为「能写哪些变量」来回翻文档。
    """
    _require_admin(request)
    templates = {t.get("stage_id"): t for t in (await db.list_stage_templates() or [])}
    name_of = lambda up: (orchestrator.stages.get(up) or {}).get("name") or up  # noqa: E731
    out = []
    for s in orchestrator.stage_order:
        sid = s["id"]
        stage = orchestrator.stages.get(sid)
        if not stage:
            continue
        tpl = templates.get(sid) or {}
        prompt_items = _catalog_prompt_items(stage)
        tpl_prompts = tpl.get("prompts") or {}
        for it in prompt_items:
            tp = tpl_prompts.get(it["key"])
            it["template_prompt"] = tp
            it["customized"] = tp is not None and tp != it["default_prompt"]
            # 与「阶段定制」同一套健康检查：漏掉系统注入占位符 → 运行期能力静默失效，
            # 在这里当场提示，避免管理员改完要等跑一次才发现。
            it["health"] = orchestrator._prompt_health(it["default_prompt"], tp or "")
        acc = _field_view(list(stage.get("acceptance", []) or []), tpl.get("acceptance"))
        skills = _field_view(list(stage.get("skills", []) or []), tpl.get("skills"))
        any_cust = (
            any(it["customized"] for it in prompt_items)
            or acc["customized"] or skills["customized"]
        )
        out.append({
            "stage_id": sid,
            "name": stage.get("name"),
            "kind": stage.get("kind", "doc"),
            "prompts": prompt_items,
            "placeholders": _placeholders(sid, stage, name_of),
            "acceptance": acc,
            "skills": skills,
            "customized": any_cust,
        })
    return {"stages": out, "total": len(out)}


@router.put("/api/admin/stage-templates/{stage}")
async def save_stage_template(stage: str, body: StageTemplateReq, request: Request):
    """保存某内置阶段的模板内容字段（仅内置阶段；管理员只能维护内容）。"""
    _require_admin(request)
    if stage not in orchestrator.stages:
        # 自定义阶段由创建人维护，管理员模板只针对系统内置阶段
        raise HTTPException(status_code=400, detail=f"仅内置阶段可被模板化，未知阶段: {stage}")
    patch: Dict[str, Any] = {}
    for f in _CONTENT_FIELDS:
        v = getattr(body, f)
        if v is not None:
            patch[f] = v
    if not patch:
        raise HTTPException(status_code=400, detail="无可保存的内容字段")
    rec = await db.save_stage_template(stage, patch)
    return {"success": True, "stage": stage, "template": rec}


@router.delete("/api/admin/stage-templates/{stage}")
async def delete_stage_template(stage: str, request: Request):
    """删除某内置阶段的模板，恢复为 sdlc.yaml 默认。

    注意：已创建需求在创建时播种的覆盖快照不受影响（仅影响之后新建的需求）。
    """
    _require_admin(request)
    if stage not in orchestrator.stages:
        raise HTTPException(status_code=400, detail=f"未知阶段: {stage}")
    await db.delete_stage_template(stage)
    return {"success": True, "stage": stage, "customized": False}
