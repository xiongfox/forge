"""forge · 管理员阶段模板 API（仅内置阶段的内容字段：prompt / acceptance / skills）。

管理员维护的模板仅作为「新需求模板」：在创建需求时播种到该需求的阶段覆盖层
（仅写入与 sdlc.yaml 默认不同的内容字段），不影响已存在需求，也不在运行时即时全局生效。
所有端点须管理员权限（_require_admin）；自定义阶段由创建人维护，不走本接口。

**执行配置（执行器 / 模型 + 反思验收方案）在模板维护范围内**：同一内置阶段在不同需求里
绑定不同执行器 / 模型有了真实收益（如临时切换供应商），故纳入模板播种；播种时与
sdlc.yaml 默认比对，仅差异写入需求覆盖层（执行器 / 模型由 prompts_service.effective_llm /
effective_mode 消费；反思验收的 reviewer_* 由 effective_reviewer 消费）。

**执行角色（roles）单独维护，不属于执行配置**：角色是执行人设（人格在「角色管理」
维护），与执行器 / 模型正交；播种经 pipeline_service 合并进生效阶段定义。

**不维护 shell_model（CLI 内建模型）**：该字段是外部 CLI 的原生模型 ID，与 LiteLLM
别名不同命名空间；阶段模板层无真实收益，且需求级覆盖层仍保留该字段供个别需求微调。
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
    # ---- 执行角色（与执行配置正交；播种进需求覆盖层 roles）----
    roles: Optional[List[str]] = None          # doc 阶段取首个作执行人设
    # ---- 子阶段角色绑定（仅 multi_doc；key=子阶段 role，value=新角色 id）----
    # 语义是「换人设不换任务」：生效时写进 phases[].agent（运行侧 run_agent_stream
    # 的人设），子阶段提示词仍按原 role 键解析、{phase.*} 占位符锚点不变。
    phase_roles: Optional[Dict[str, str]] = None   # 整体替换；null=清除全部绑定
    # ---- 执行配置：执行器 / 模型（新建需求时播种进需求覆盖层）----
    # 区分「未传」与「显式 null」：走 model_fields_set——显式 null = 清除该模板覆盖，
    # 未传 = 不动。非空值会在播种时与 sdlc.yaml 默认比对，不同才写入需求覆盖层。
    execution_mode: Optional[str] = None       # self(自研) / shell(执行器)
    shell_cli: Optional[str] = None            # 执行器 CLI（claude）
    provider: Optional[str] = None             # 供应商（providers.yaml 注册名）
    model: Optional[str] = None                # 模型 / 别名
    # ---- 反思验收方案（谁判产出是否达标；与执行方案解耦）----
    # 字段名与需求覆盖层 reviewer_* 一致；effective_reviewer 逐字段回落消费。
    reviewer_execution_mode: Optional[str] = None
    reviewer_shell_cli: Optional[str] = None
    reviewer_provider: Optional[str] = None
    reviewer_model: Optional[str] = None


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


def _default_exec_mode(stage: dict) -> str:
    """与 prompts_service.effective_mode 同一口径的阶段默认执行模式。"""
    return stage.get("execution_mode") or (
        "shell" if stage.get("kind") == "claude_code" else "self")


def _phase_roles_view(stage: dict, tpl: dict) -> Optional[Dict[str, Dict[str, Any]]]:
    """子阶段角色绑定视图（仅 multi_doc 返回；doc 阶段为 None，前端按阶段级绑定渲染）。

    key = 子阶段 role（提示词存储键 / {phase.*} 占位符锚点，不可改）；
    default = 子阶段当前声明的角色，template = 模板绑定的新角色（None = 未绑定）。
    """
    phases = stage.get("phases") or []
    if not phases:
        return None
    tpl_map = tpl.get("phase_roles") if isinstance(tpl.get("phase_roles"), dict) else {}
    out: Dict[str, Dict[str, Any]] = {}
    for ph in phases:
        key = str(ph.get("role") or "").strip()
        if not key:
            continue
        default = str(ph.get("agent") or ph.get("role") or "").strip()
        tval = str(tpl_map.get(key) or "").strip() or None
        out[key] = {
            "label": ph.get("label") or key,
            "role": key,
            "default": default,
            "template": tval,
            "customized": tval is not None and tval != default,
        }
    return out


def _exec_view(stage: dict, tpl: dict) -> Dict[str, Any]:
    """执行配置视图：执行角色 / 执行器 / 模型 / 反思验收方案的默认值与模板值。

    模板值 falsy = 未设置（回落阶段默认）。执行角色单独一组，与执行配置正交。
    反思验收默认取阶段 `acceptance_llm` 声明；未声明时为空串 = 跟随执行方案
    （与 prompts_service.effective_reviewer 的兜底语义一致）。
    """
    tpl_roles = tpl.get("roles")
    tpl_roles = [str(r).strip() for r in tpl_roles if str(r).strip()] \
        if isinstance(tpl_roles, (list, tuple)) else None
    al = stage.get("acceptance_llm") or {}
    al = al if isinstance(al, dict) else {}
    return {
        # 执行角色（单独维护，不属于执行配置）
        "roles": _field_view(list(stage.get("roles") or []), tpl_roles),
        # 子阶段角色绑定（multi_doc 专属；doc = None → 前端按阶段级 roles 绑定）
        "phase_roles": _phase_roles_view(stage, tpl),
        # 执行配置：执行器 / 模型
        "execution_mode": _field_view(_default_exec_mode(stage),
                                      (tpl.get("execution_mode") or "").strip() or None),
        "shell_cli": _field_view(stage.get("shell_cli") or "",
                                 (tpl.get("shell_cli") or "").strip() or None),
        "provider": _field_view(stage.get("provider") or "",
                                (tpl.get("provider") or "").strip() or None),
        "model": _field_view(stage.get("model") or "",
                             (tpl.get("model") or "").strip() or None),
        # 反思验收方案（谁判产出是否达标；跟随执行方案时默认空串）
        "reviewer_execution_mode": _field_view(
            str(al.get("execution_mode") or ""),
            (tpl.get("reviewer_execution_mode") or "").strip() or None),
        "reviewer_shell_cli": _field_view(
            str(al.get("shell_cli") or ""),
            (tpl.get("reviewer_shell_cli") or "").strip() or None),
        "reviewer_provider": _field_view(
            str(al.get("provider") or ""),
            (tpl.get("reviewer_provider") or "").strip() or None),
        "reviewer_model": _field_view(
            str(al.get("model") or ""),
            (tpl.get("reviewer_model") or "").strip() or None),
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
        exec_view = _exec_view(stage, tpl)
        # phase_roles 是「子阶段 → 绑定视图」的嵌套 dict，不是 field view，单独聚合
        phase_roles_view = exec_view.pop("phase_roles")
        phase_roles_cust = any(v["customized"] for v in (phase_roles_view or {}).values())
        any_cust = (
            any(it["customized"] for it in prompt_items)
            or acc["customized"] or skills["customized"]
            or phase_roles_cust
            or any(v["customized"] for v in exec_view.values())
        )
        out.append({
            "stage_id": sid,
            "name": stage.get("name"),
            "kind": stage.get("kind", "doc"),
            "prompts": prompt_items,
            "placeholders": _placeholders(sid, stage, name_of),
            "acceptance": acc,
            "skills": skills,
            "exec": exec_view,
            "phase_roles": phase_roles_view,
            "customized": any_cust,
        })
    return {"stages": out, "total": len(out)}


_EXEC_FIELDS = (
    "roles", "phase_roles",
    "execution_mode", "shell_cli", "provider", "model",
    "reviewer_execution_mode", "reviewer_shell_cli", "reviewer_provider", "reviewer_model",
)


def _normalize_exec_value(field: str, v: Any) -> Any:
    """执行配置字段入存储前的规范化：空值统一为 None（=清除该模板覆盖）。"""
    if field == "roles":
        if not isinstance(v, (list, tuple)):
            return None
        out = [str(r).strip() for r in v if str(r).strip()]
        return out or None
    if field == "phase_roles":
        # 整体替换语义：只保留非空绑定；全空 = None（清除全部子阶段绑定）
        if not isinstance(v, dict):
            return None
        out = {str(k).strip(): str(val).strip()
               for k, val in v.items() if str(k).strip() and str(val).strip()}
        return out or None
    s = str(v).strip() if v is not None else ""
    return s or None


@router.put("/api/admin/stage-templates/{stage}")
async def save_stage_template(stage: str, body: StageTemplateReq, request: Request):
    """保存某内置阶段的模板字段（仅内置阶段；管理员维护内容 + 执行配置）。

    执行配置字段三态：未传 = 不动；显式 null = 清除模板覆盖；设值 = 写入。
    显式 null 与未传的区分依赖 model_fields_set（Pydantic v2）。
    """
    _require_admin(request)
    if stage not in orchestrator.stages:
        # 自定义阶段由创建人维护，管理员模板只针对系统内置阶段
        raise HTTPException(status_code=400, detail=f"仅内置阶段可被模板化，未知阶段: {stage}")
    patch: Dict[str, Any] = {}
    for f in _CONTENT_FIELDS:
        v = getattr(body, f)
        if v is not None:
            patch[f] = v
    # 执行配置：仅处理客户端显式传入的字段（含显式 null = 清除）
    sent = body.model_fields_set
    for f in _EXEC_FIELDS:
        if f not in sent:
            continue
        patch[f] = _normalize_exec_value(f, getattr(body, f))

    # 写入即合法：角色在注册表、执行模式枚举、CLI 白名单、供应商已注册。
    # 角色清单取自编排器内存里的那一份（与运行时同源）：读 agents.yaml 会漏掉
    # 管理员在界面上新增的角色，出现「界面里能选、保存时报未知角色」。
    valid_roles = orchestrator.role_ids()
    if isinstance(patch.get("roles"), list):
        unknown = [r for r in patch["roles"] if r not in valid_roles]
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"未知角色: {', '.join(unknown)}（请在角色管理中确认）")
    if patch.get("phase_roles") is not None:
        phases = orchestrator.stages[stage].get("phases") or []
        phase_keys = {str(ph.get("role") or "").strip() for ph in phases}
        if not phase_keys:
            raise HTTPException(status_code=400,
                                detail=f"阶段 {stage} 没有子阶段，不支持子阶段角色绑定（请用阶段级执行角色）")
        bad_keys = [k for k in patch["phase_roles"] if k not in phase_keys]
        if bad_keys:
            raise HTTPException(status_code=400,
                                detail=f"未知子阶段: {', '.join(sorted(bad_keys))}（key 须为该阶段 phases 声明的角色）")
        unknown = [r for r in patch["phase_roles"].values() if r not in valid_roles]
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"未知角色: {', '.join(unknown)}（请在角色管理中确认）")
    # 执行方案 + 反思验收方案共用同一套枚举 / 白名单校验（字段名不同，口径一致）。
    from ..stage_constants import SHELL_CLIS
    for mode_field in ("execution_mode", "reviewer_execution_mode"):
        if patch.get(mode_field) is not None and patch[mode_field] not in ("self", "shell"):
            raise HTTPException(status_code=400,
                                detail=f"{mode_field} 仅支持 self / shell，收到: {patch[mode_field]}")
    for cli_field in ("shell_cli", "reviewer_shell_cli"):
        if patch.get(cli_field) is not None and patch[cli_field] not in SHELL_CLIS:
            raise HTTPException(status_code=400,
                                detail=f"{cli_field} 不在 CLI 白名单: {patch[cli_field]}")
    provider_values = [v for f in ("provider", "reviewer_provider")
                       if (v := patch.get(f)) is not None]
    if provider_values:
        # 与自定义阶段校验同源：复用 pipeline._provider_names（读不到时返回 None → 跳过校验）
        from .pipeline import _provider_names
        names = _provider_names()
        unknown = [v for v in provider_values if names and v not in names]
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"未知供应商: {', '.join(unknown)}（须在 LLM 配置中注册）")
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
