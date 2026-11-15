"""forge · confirm API 路由（从 server.py 拆分，端点契约不变）"""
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

router = APIRouter(tags=["confirm"])

# 决策确认后的「反思局部重验」是一次真实 LLM 调用（默认读超时 180s）。它只是增强项：
# 确认本身已在 confirm_pending_item 里落库完成，用户点「采纳 / 确认」后必须立刻得到反馈。
# 原实现把重验同步 await 在响应路径上，导致「数据库已写入、HTTP 却几十秒不返回」，
# 前端状态更新又排在 await 之后 → 界面纹丝不动，表现就是按钮失效。
#
# 修复：有界等待 + 超时转后台。
#   - 快速路径（virtual_stage / no_unmet / no_content 等微秒级，或 LLM 恰好很快）→ 原样返回真实结果，行为不变；
#   - 超时 → 立即返回 reason="async"，任务用 shield 保活、在后台继续跑完并自行落库，
#     下次刷新阶段即可看到新结论；绝不因一次重验拖住确认响应。
# 后台 task 用模块级 set 持有强引用，防止事件循环 GC 掉未完成的任务。
_REVAL_WAIT_SECONDS = float(os.environ.get("FORGE_REVAL_WAIT_SECONDS", "2") or "2")
_reval_background: set = set()


async def _run_bounded_revalidation(coro, *, wait_seconds: float = None) -> Dict[str, Any]:
    """跑反思重验，但只等 wait_seconds 秒；超时转后台并立即返回 async 提示。

    coro 必须是协程对象（不是函数名）。内部包一层异常消化，保证后台 task 永不抛出
    「Task exception was never retrieved」，且异常路径与原实现一样返回 reason="error"。
    """
    timeout = _REVAL_WAIT_SECONDS if wait_seconds is None else wait_seconds

    async def _safe() -> Dict[str, Any]:
        try:
            return await coro
        except Exception as e:
            logger.warning(f"决策确认后反思重验失败（不影响确认结果）: {e}", exc_info=True)
            return {"revalidated": False, "reason": "error", "error": str(e)}

    task = asyncio.create_task(_safe())
    _reval_background.add(task)
    task.add_done_callback(_reval_background.discard)
    try:
        # shield：wait_for 超时只取消「等待」，不取消后台重验本身
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        return {
            "revalidated": False,
            "reason": "async",
            "detail": "验收结论正在后台重验，稍后刷新阶段即可看到最新结果",
        }

class ConfirmRequest(BaseModel):
    by: Optional[str] = None
    exempt_reason: Optional[str] = None  # 反思质量门禁（reflection_unmet）的带责确认豁免理由（必填才放行）


# 409 的 blocked_by 优先级（可操作性由高到低）：结构类必须改产出、不可豁免；
# 反思类可豁免。前端按 blocked_by 决定弹哪个对话框，故这里必须有确定性优先级，
# 不能靠「谁最后写谁赢」。
_BLOCKED_BY_PRIORITY = (
    (RESEARCH_SECTIONS_KEY, "research_sections"),
    (LEDGER_RESEARCH_FORMAT_KEY, "research_interaction_format"),
    (LEDGER_STAGE_ID, "interaction_ledger"),
)


def _dominant_blocked_by(pending: Dict[str, Any]) -> Optional[str]:
    """按优先级挑出主阻塞原因（供 409 detail.blocked_by）。

    只决定「提示哪个对话框」；所有阻塞信息仍完整保留在 detail.upstream_pending /
    issues / entries 中，不丢信息。无结构类阻塞时返回 None（保持反思门的 blocked_by）。
    """
    for key, name in _BLOCKED_BY_PRIORITY:
        # 用 `is not None` 而非真值判断：空 dict 也是「该门禁确实拦了」，不能当作没拦
        if (pending or {}).get(key) is not None:
            return name
    return None




@router.post("/api/stage/confirm/{stage}")
async def confirm_stage(stage: str, requirement_id: str = Query(...),
                        codebase_id: Optional[str] = Query(None),
                        body: ConfirmRequest = None,
                        request: Request = None):
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)
    by = body.by if body else None
    exempt_reason = body.exempt_reason if body else None
    # allow_without_run=True：build 等配置了 confirm_without_run 的阶段，即使从未在
    # forge 内运行（无 draft）也允许直接确认——使用者可能已通过外部工具完成。
    try:
        # 多代码库：确认的是「(阶段, 系统)」这一份产出，各系统独立确认互不影响
        st = await orchestrator.confirm_stage(requirement_id, stage, by=by,
                                              allow_without_run=True,
                                              codebase_id=codebase_id,
                                              exempt_reason=exempt_reason)
    except UpstreamPendingError as e:
        # 409：上一阶段（上游）尚有未确认的待确认事项。detail 带结构化清单，
        # 供前端弹出门禁弹窗逐项确认（与运行门禁 blocked_pending 同一交互）。
        detail: Dict[str, Any] = {
            "message": str(e),
            "upstream_pending": e.pending,
        }
        ledger_info = e.pending.get(LEDGER_STAGE_ID)
        if ledger_info:
            # 跨系统交互契约门禁：给出结构化条目清单，前端可直接跳到台账面板逐条确认。
            # 规格：{code: 409, blocked_by: "interaction_ledger", entries: [{id, iface, status}]}
            detail.update({
                "code": 409,
                "blocked_by": "interaction_ledger",
                "entries": ledger_info.get("entries") or [],
            })
            if ledger_info.get("cleared"):
                # 清空后未重建：entries 为空，靠 reason 告诉用户该做什么，避免「0 条未闭环」的空提示
                detail["cleared"] = True
                detail["reason"] = ledger_info.get("reason") or ""
        fmt_info = e.pending.get(LEDGER_RESEARCH_FORMAT_KEY)
        if fmt_info:
            # research 产出未达验收标准（缺专章 / 缺指定表头 / 对端名匹配不上）：
            # 与「上游待确认」不同，这是本阶段自身产出不合格，需要补产出而不是逐条确认。
            detail.update({
                "code": 409,
                "blocked_by": "research_interaction_format",
                "issues": fmt_info.get("issues") or [],
            })
        sections_info = e.pending.get(RESEARCH_SECTIONS_KEY)
        if sections_info:
            # 章节契约门禁：本阶段必备章节缺失（结构项，确定性校验）。与交互格式门禁同属
            # 「本阶段自身产出不合格」，但给出的是「缺哪章、怎么补」的精确清单。
            sec_entries = sections_info.get("entries") or []
            detail.update({
                "code": 409,
                "blocked_by": "research_sections",
                "issues": [s.get("guidance", "") for s in sec_entries],
                # 结构化条目（含 kind）：前端据此判定是否可「自动补章」——
                # 仅当所有失败项 kind=="missing"（纯缺章）时才提供自愈入口；
                # 任一 malformed（有标题但形态不符）则需人工补写，不兜底自动。
                "entries": [{"section_id": s.get("section_id"), "guidance": s.get("guidance", ""),
                             "kind": s.get("kind")} for s in sec_entries],
            })
        refl_info = e.pending.get(REFLECTION_GATE_KEY)
        if refl_info:
            # 验收反思确认门（F3）：reflection_stale（产出已编辑、反思过期）或
            # reflection_unmet（反思质量未达标、存在未满足项）。前者引导 re-reflect；
            # 后者可由前端豁免对话框携带 exempt_reason 带责放行（见 confirm 接口）。
            detail.update({
                "code": 409,
                "blocked_by": refl_info.get("blocked_by") or "reflection_unmet",
                "stale": bool(refl_info.get("stale")),
                "items": refl_info.get("items") or [],
                "suggestions": refl_info.get("suggestions") or [],
            })
        # blocked_by 优先级：硬结构阻断（章节契约 > 交互格式 > 台账）优先于可豁免的反思门。
        # 上面的 update 是「后写覆盖」，反思门排在最后会抢走 blocked_by——于是同时存在缺章与
        # reflection_stale/unmet 时，前端被反复引导去「重新反思 / 带责豁免」，却始终看不到真正
        # 拦下确认的缺章清单；且豁免也解不掉（其余阻塞仍在，见 stage_gate 的 other_blocks 判定），
        # 用户会陷入「点了豁免还是 409、提示词没变」的死循环。这里按可操作性重排：
        # 结构类（必须改产出、不可豁免）优先，反思类（可豁免）仅在无结构阻塞时作为主因。
        dominant = _dominant_blocked_by(e.pending)
        if dominant:
            detail["blocked_by"] = dominant
        raise HTTPException(status_code=409, detail=detail)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"success": True, "stage": stage, "status": "confirmed",
            "external_confirm": bool(st.get("external_confirm"))}


# ============ 重新反思（F5 保鲜） ============


@router.post("/api/stages/{stage}/re-reflect")
async def re_reflect_stage(stage: str, requirement_id: str = Query(...),
                          codebase_id: Optional[str] = Query(None),
                          request: Request = None):
    """仅对当前 draft_content 重跑验收反思一次，更新 reflection 并清 stale。

    与确认运行（run_stage）的区别：不动产出、不动状态机、不触发 stale 传导、不追加收敛轨迹
    （刷新最后一条轨迹）。用于「产出已编辑 / 反思过期」后快速刷新判定，或模型偶发漏判时纠正。
    访问权：admin 或该需求的协作人。
    """
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)
    try:
        stage_def = orchestrator.get_stage(stage)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    st_state = await state.get_state(requirement_id, stage, codebase_id) or {}
    content = st_state.get("draft_content") or st_state.get("confirmed_content") or ""
    if not content:
        raise HTTPException(status_code=400, detail=f"阶段 {stage} 尚无产出，无法重新反思")
    # 解析生效的供应商/模型（re-reflect 用与运行一致的评审通道）
    try:
        provider, model = await orchestrator._effective_llm(stage_def, requirement_id)
    except Exception:
        provider, model = None, None
    acceptance = await orchestrator._effective_acceptance(stage_def, requirement_id)
    if not acceptance:
        raise HTTPException(status_code=400, detail=f"阶段 {stage} 未配置验收标准，无可反思内容")
    reflection = None
    async for _ev in orchestrator._reflect_on_acceptance(
            stage_def, requirement_id, content, acceptance,
            provider, model, verifications=None):
        # 结论随事件流返回（不读单例属性）：同一阶段多系统并发反思时属性会被互相覆盖
        if _ev.get("type") == "reflection_result":
            reflection = _ev.get("data")
    if not reflection:
        raise HTTPException(status_code=500, detail="重新反思失败（未生成反思结论）")
    await state.update_reflection(requirement_id, stage, reflection, codebase_id=codebase_id)
    return {"success": True, "stage": stage, "reflection": reflection,
            "reflection_stale": False}


# ============ 驳回 ============


class RejectRequest(BaseModel):
    reason: Optional[str] = ""




@router.post("/api/stage/reject/{stage}")
async def reject_stage(stage: str, requirement_id: str = Query(...),
                       codebase_id: Optional[str] = Query(None),
                       body: RejectRequest = None,
                       request: Request = None):
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)
    reason = body.reason if body else ""
    await state.reject(requirement_id, stage, reason, codebase_id=codebase_id)
    return {"success": True, "stage": stage, "status": "rejected",
            "codebase_id": codebase_id or None}


# ============ 确认单项待确认事项（勾除上游已闭环的 - [ ] 项，解锁下游） ============


class PendingConfirmReq(BaseModel):
    stage: str          # 待确认项所属阶段（通常是被拦截阶段的上游）
    text: str           # 待确认项原文（与文档中 - [ ] 后的文本精确匹配）
    input: Optional[str] = None   # 「需输入」类事项由用户填入的具体信息（如标准字典对照），可选




@router.post("/api/stage/pending/confirm")
async def confirm_pending(req: PendingConfirmReq, requirement_id: str = Query(...),
                          codebase_id: Optional[str] = Query(None),
                          request: Request = None):
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)
    try:
        res = await orchestrator.confirm_pending_item(
            requirement_id, req.stage, req.text, confirmation_input=req.input,
            codebase_id=codebase_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 决策闭环后自动「局部重验」：反思结论是在该事项尚未拍板时算出的，若不更新，
    # reflection_unmet 确认门会拿旧的未达标项继续拦截，用户陷入「已确认决策却仍无法
    # 确认阶段」的死结。重验只针对未达标项，已通过项不动；失败绝不影响确认结果。
    # 覆盖常规确认、已确认事项重新确认、review 评审范围确认（同一入口路由）。
    #
    # 重验是一次真实 LLM 调用（默认读超时 180s），而确认此刻已落库完成。
    # 绝不能把它同步 await 在响应路径上——否则用户点「采纳 / 确认」后要等几十秒
    # 才看到界面变化，表现就是「按钮失效」。改为有界等待 + 超时转后台（见
    # _run_bounded_revalidation）：快速路径行为不变，慢路径立即返回 async 提示。
    reval = await _run_bounded_revalidation(
        orchestrator.revalidate_unmet_reflection(
            requirement_id, req.stage, codebase_id=codebase_id,
            item_text=req.text, decision=req.input or ""))
    return {"success": True, **res, "reflection_revalidation": reval}


# ============ 跨系统交互契约台账（需求级虚拟阶段 interaction_ledger） ============
# 台账不是管道阶段：不在 /api/stages 的六阶段里，而是需求级共享产物（codebase_id=None）。
# 条目级确认复用上面的 POST /api/stage/pending/confirm（stage=interaction_ledger）。
