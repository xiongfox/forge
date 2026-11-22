"""forge · overrides API 路由（从 server.py 拆分，端点契约不变）"""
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
    REVIEWER_OVERRIDE_KEYS,
)
from ..code_review import REVIEW_STAGE_ID
from ..ledger import ledger_auto_ingest_allowed
from ..stage_orchestrator import UpstreamPendingError
from ..stage_store import StageStateStore, ForgeDB, record_id_to_str, _sys_suffix
from ..llm_client import LLMClient, DEFAULT_PROXY_URL
from ..stage_constants import SHELL_CLIS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["overrides"])

# 技能目录根（config/skills）：overrides 内的技能有效性 / 工具一致性助手使用
_SKILL_ROOT = Path(__file__).parent.parent.parent / "config" / "skills"

def _parse_skill_frontmatter(text: str) -> Dict[str, Any]:
    """解析 SKILL.md 的 YAML frontmatter（首个 --- … --- 块）。"""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text, re.DOTALL)
    if not m:
        return {}
    try:
        return yaml.safe_load(m.group(1)) or {}
    except Exception:
        return {}




def _valid_skill_names() -> set:
    """返回可供选择的有效技能目录名（有 SKILL.md + 有 name + 非 hidden）。"""
    out: set = set()
    if not _SKILL_ROOT.is_dir():
        return out
    for d in _SKILL_ROOT.iterdir():
        if not d.is_dir():
            continue
        sk = d / "SKILL.md"
        if not sk.is_file():
            continue
        try:
            fm = _parse_skill_frontmatter(sk.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not fm.get("name"):
            continue
        if fm.get("hidden"):
            continue
        out.add(d.name)
    return out




def _skill_allowed_tools(name: str) -> List[str]:
    sk = _SKILL_ROOT / name / "SKILL.md"
    if not sk.is_file():
        return []
    fm = _parse_skill_frontmatter(sk.read_text(encoding="utf-8", errors="replace"))
    at = fm.get("allowed-tools") or []
    # 兼容两种写法：YAML 列表，或逗号分隔的内联字符串（如 "Read, Write, Bash(x:*)"）
    if isinstance(at, str):
        at = [x.strip() for x in at.split(",") if x.strip()]
    return [str(t).strip() for t in at] if isinstance(at, list) else [str(at).strip()]




def _tool_covered(req: str, granted: List[str]) -> bool:
    """判断 granted 工具集是否覆盖技能所需的 req 工具。

    规则：精确匹配；或 granted 为裸 Bash 通配；或 granted 形如 Bash(x:*) 通配，
    覆盖 req 形如 Bash(x…) 的内层前缀（与 Claude Code 的 :* 语义一致）。"""
    req = (req or "").strip()
    for g in granted:
        g = (g or "").strip()
        if g == req:
            return True
        if g == "Bash" and req.startswith("Bash"):
            return True
        gm = re.match(r"^Bash\((.*?):\*\)$", g)
        if gm:
            prefix = gm.group(1)
            rm = re.match(r"^Bash\((.*)\)$", req)
            if rm and rm.group(1).startswith(prefix):
                return True
    return False




def _build_granted_tools() -> List[str]:
    """build 阶段 CLI 实际授予的工具集（agents.yaml 的 dev_engineer.allowed_tools）。"""
    try:
        return list(orchestrator.llm.config.get("dev_engineer", {}).get("allowed_tools", []) or [])
    except Exception:
        return []


# ============ 每需求 × 每阶段 覆盖层（定制提示词 / 模型 / 验收标准） ============


class StageOverrideReq(BaseModel):
    provider: Optional[str] = None       # 空字符串 / 缺省 = 不覆盖；显式 null 由客户端传 JSON null 清除
    model: Optional[str] = None
    execution_mode: Optional[str] = None  # self(自研) / shell(执行器)；null=恢复默认
    shell_cli: Optional[str] = None       # 执行器 CLI：claude；null=恢复默认
    # CLI 内建模型（native 执行器专用）：与上面的 model **不是同一命名空间**，
    # model 是自研 / LiteLLM 别名（chat），shell_model 是 CLI 认的 ID（deepseek-v4-pro）。
    shell_model: Optional[str] = None
    # ---- 验收方案（与执行方案解耦：谁判产出是否达标，可与谁写产出不同）----
    reviewer_execution_mode: Optional[str] = None  # self / shell；""=清除覆盖
    reviewer_shell_cli: Optional[str] = None       # claude；""=清除覆盖
    reviewer_provider: Optional[str] = None        # 供应商；""=清除覆盖
    reviewer_model: Optional[str] = None           # 模型；""=清除覆盖
    reviewer_shell_model: Optional[str] = None     # CLI 内建模型（native 验收执行器）；""=清除
    acceptance: Optional[List[str]] = None   # 每项一行验收标准；null=恢复默认
    prompts: Optional[Dict[str, str]] = None  # key(main/子阶段角色) -> 提示词；null=恢复默认
    skills: Optional[List[str]] = None       # 本阶段生效技能（config/skills 目录名）；[]=不使用任何技能；null=恢复默认




@router.get("/api/requirements/{requirement_id}/stages/{stage}/override")
async def get_stage_override(requirement_id: str, stage: str):
    """读取某需求某阶段的定制覆盖（与 sdlc.yaml 默认合并展示）。
    返回：生效的 provider/model/acceptance、是否已被覆盖，以及各提示词条目。"""
    try:
        orchestrator.get_stage(stage)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        ov = await db.get_stage_override(requirement_id, stage) or {}
    except Exception:
        ov = {}
    sp = await orchestrator.get_stage_prompts(stage, requirement_id=requirement_id)
    # 技能：需求覆盖 > sdlc.yaml 默认；[] 是合法覆盖值（不使用技能），故用 is not None 判定
    st_default_skills = orchestrator.get_stage(stage).get("skills", [])
    ov_skills = ov.get("skills")
    # 可选技能清单：仅返回「有效」技能（有 SKILL.md + name + 非 hidden），不再无脑 iterdir
    valid_names = _valid_skill_names()
    available_skills = sorted(valid_names)
    # 生效技能（需求覆盖 > sdlc.yaml 默认）
    effective_skills = list(st_default_skills if ov_skills is None else ov_skills)
    # 失效引用：已引用但已删除 / 隐藏 / 无 SKILL.md 的技能（前端须提示并移除，保存时拦截）
    invalid_skills = [s for s in effective_skills if s not in valid_names]
    # requires_tools 一致性：仅 build（claude_code）阶段校验——技能声明需要的工具是否被
    # build CLI 授予（dev_engineer.allowed_tools）。缺失则提示（非阻断）。
    incompatible_skills: List[Dict[str, Any]] = []
    if orchestrator.get_stage(stage).get("kind") == "claude_code":
        granted = _build_granted_tools()
        for s in effective_skills:
            if s not in valid_names:
                continue
            missing = [t for t in _skill_allowed_tools(s) if not _tool_covered(t, granted)]
            if missing:
                incompatible_skills.append({"skill": s, "missing_tools": missing})
    # 验收方案（谁判产出是否达标）：需求覆盖 > 阶段定义 acceptance_llm > 全局策略
    # > 跟随执行方案。与上面「执行方案」并列返回，前端据此渲染两行独立选择器。
    st_def = orchestrator.get_stage(stage)
    rv_mode, rv_cli, rv_provider, rv_model, rv_meta = await orchestrator._effective_reviewer(
        st_def, requirement_id)
    return {
        "stage": stage,
        "name": sp.get("name"),
        "kind": sp.get("kind"),
        "roles": sp.get("roles", []),
        "skills": effective_skills,
        "skills_default": st_default_skills,
        "skills_overridden": ov_skills is not None,
        "available_skills": available_skills,
        "invalid_skills": invalid_skills,
        "incompatible_skills": incompatible_skills,
        "provider": ov.get("provider"),
        "model": ov.get("model"),
        "provider_default": orchestrator.get_stage(stage).get("provider"),
        "model_default": orchestrator.get_stage(stage).get("model"),
        "llm_overridden": bool(ov.get("provider") or ov.get("model")),
        "execution_mode": ov.get("execution_mode"),
        "shell_cli": ov.get("shell_cli"),
        "shell_model": ov.get("shell_model"),
        "execution_mode_default": orchestrator.get_stage(stage).get("execution_mode")
        or ("shell" if orchestrator.get_stage(stage).get("kind") == "claude_code" else "self"),
        "shell_cli_default": orchestrator.get_stage(stage).get("shell_cli")
        or ("claude" if (orchestrator.get_stage(stage).get("execution_mode")
                         or ("shell" if orchestrator.get_stage(stage).get("kind") == "claude_code" else "self")) == "shell" else None),
        "execution_mode_overridden": bool(ov.get("execution_mode")),
        "shell_cli_overridden": bool(ov.get("shell_cli")),
        "acceptance_effective": (ov.get("acceptance") if ov.get("acceptance") is not None
                                 else orchestrator.get_stage(stage).get("acceptance", [])),
        "acceptance_default": orchestrator.get_stage(stage).get("acceptance", []),
        "acceptance_overridden": ov.get("acceptance") is not None,
        # ---- 验收方案（执行器 / 供应商 / 模型）：与执行方案完全独立 ----
        "reviewer": {
            "execution_mode": rv_mode,
            "shell_cli": rv_cli,
            "provider": rv_provider,
            "model": rv_model,
            "shell_model": rv_meta.get("shell_model") or "",
            "source": rv_meta.get("source"),
            "source_label": rv_meta.get("source_label"),
            "independent": rv_meta.get("independent"),
            "mode": rv_meta.get("mode"),
            "generator": rv_meta.get("generator"),
        },
        "reviewer_overridden": any(ov.get(k) for k in REVIEWER_OVERRIDE_KEYS),
        "reviewer_override": {k: ov.get(k) for k in REVIEWER_OVERRIDE_KEYS if ov.get(k)},
        "customized": bool(ov),
        "prompts": sp.get("prompts", []),
    }




@router.put("/api/requirements/{requirement_id}/stages/{stage}/override")
async def save_stage_override(requirement_id: str, stage: str, body: StageOverrideReq,
                             request: Request = None):
    """保存（合并）某需求某阶段的覆盖层。仅更新 body 中出现的字段；
    某字段传 JSON null 表示清除该覆盖（恢复默认）。"""
    await _require_requirement_access(request, requirement_id)
    try:
        stage_def = orchestrator.get_stage(stage)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    # 验收标准是反思的判定基准：保存前后各取一次生效值，真的变了才让旧反思失效
    # （同值保存 / 只改提示词技能都不该产生一条「反思已过期」黄条）。
    before_acceptance: Optional[List[str]] = None
    if body.acceptance is not None:
        try:
            before_acceptance = list(
                await orchestrator._effective_acceptance(stage_def, requirement_id) or [])
        except Exception as e:  # noqa: BLE001 —— 取不到就不判，不误标
            logger.warning(f"读取生效验收标准失败（保存前），跳过反思失效判定: {e}")
    patch: Dict[str, Any] = {}
    # 注意：provider/model/acceptance/prompts 为 Optional；用 _has 区分「未传」与「传 null」
    if body.provider is not None:
        patch["provider"] = body.provider or None
    if body.model is not None:
        patch["model"] = body.model or None
    if body.execution_mode is not None:
        # 仅允许 self / shell；空字符串视为清除覆盖（恢复默认）
        em = (body.execution_mode or "").strip()
        patch["execution_mode"] = em if em in ("self", "shell") else None
    if body.shell_cli is not None:
        # 仅允许白名单 CLI；空字符串视为清除覆盖
        sc = (body.shell_cli or "").strip()
        # 白名单由执行器注册表派生（claude / codebuddy / trae / dsh）
        patch["shell_cli"] = sc if sc in SHELL_CLIS else None
    if body.shell_model is not None:
        # CLI 内建模型：不做白名单（各 CLI 的模型 ID 无法在 forge 侧穷举，
        # 也不能用 LiteLLM 别名表校验），空字符串 = 清除覆盖 → 回落到 CLI 默认模型
        sm = (body.shell_model or "").strip()
        patch["shell_model"] = sm or None
    # 验收方案（reviewer_*）：空字符串 / 非白名单值 → 清除该字段（恢复向外回落）
    for field, allowed in (
        ("reviewer_execution_mode", ("self", "shell")),
        ("reviewer_shell_cli", SHELL_CLIS),
        ("reviewer_provider", None),
        ("reviewer_model", None),
        ("reviewer_shell_model", None),
    ):
        val = getattr(body, field)
        if val is None:
            continue
        v = (val or "").strip()
        patch[field] = v if (v and (allowed is None or v in allowed)) else None
    if body.acceptance is not None:
        patch["acceptance"] = body.acceptance
    if body.prompts is not None:
        patch["prompts"] = body.prompts
    # 技能：空列表是合法值（本需求下不使用任何技能），用 is not None 判定；
    # 保存前校验每个技能名必须在「有效技能」清单内，否则 400 拦截（杜绝失效引用入库）
    if body.skills is not None:
        valid = _valid_skill_names()
        bad = [s for s in body.skills if s not in valid]
        if bad:
            raise HTTPException(
                status_code=400,
                detail=f"以下技能不存在或不可用（已删除/隐藏/无 SKILL.md），请先移除：{', '.join(sorted(set(bad)))}",
            )
        patch["skills"] = list(body.skills)
    if not patch:
        raise HTTPException(status_code=400, detail="无可保存字段")
    try:
        rec = await db.save_stage_override(requirement_id, stage, patch)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存覆盖失败: {e}")
    # 判定基准变了 → 既有反思不再代表当前判定，标记过期（确认门会引导「重新反思」）。
    # 复用与「产出被人工编辑」同一条通道，不新造状态；界面上的黄条与入口随之出现。
    invalidated = 0
    if before_acceptance is not None:
        try:
            after_acceptance = list(
                await orchestrator._effective_acceptance(stage_def, requirement_id) or [])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取生效验收标准失败（保存后），跳过反思失效判定: {e}")
            after_acceptance = None
        if after_acceptance is not None and after_acceptance != before_acceptance:
            invalidated = await state.mark_reflection_stale(requirement_id, stage)
    return {"success": True, "stage": stage, "requirement_id": requirement_id,
            "override": rec, "reflection_invalidated": invalidated}




@router.delete("/api/requirements/{requirement_id}/stages/{stage}/override")
async def delete_stage_override(requirement_id: str, stage: str, request: Request = None):
    """清除某需求某阶段的全部定制，恢复 sdlc.yaml 默认。"""
    await _require_requirement_access(request, requirement_id)
    # 清除覆盖也会让验收标准回落默认（判定基准变更）→ 与保存同口径比较前后生效值
    stage_def, before_acceptance = None, None
    try:
        stage_def = orchestrator.get_stage(stage)
        before_acceptance = list(
            await orchestrator._effective_acceptance(stage_def, requirement_id) or [])
    except Exception as e:  # noqa: BLE001 —— 取不到就不判，不误标
        logger.warning(f"读取生效验收标准失败（清除前），跳过反思失效判定: {e}")
    try:
        await db.delete_stage_override(requirement_id, stage)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"清除覆盖失败: {e}")
    invalidated = 0
    if stage_def is not None and before_acceptance is not None:
        try:
            after_acceptance = list(
                await orchestrator._effective_acceptance(stage_def, requirement_id) or [])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取生效验收标准失败（清除后），跳过反思失效判定: {e}")
            after_acceptance = None
        if after_acceptance is not None and after_acceptance != before_acceptance:
            invalidated = await state.mark_reflection_stale(requirement_id, stage)
    return {"success": True, "stage": stage, "requirement_id": requirement_id,
            "customized": False, "reflection_invalidated": invalidated}














# ============ 评审范围（review 阶段：从需求绑定的代码库自动确定） ============
