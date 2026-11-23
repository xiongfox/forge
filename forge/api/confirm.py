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
    CONTRACT_REGRESSION_KEY,
    LEDGER_PROVISIONAL_KEY, LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID, REFLECTION_GATE_KEY,
    RESEARCH_SECTIONS_KEY, ITERATION_KEY, REFLECTION_HISTORY_KEY, REFLECTION_STALE_KEY,
    REFLECTION_STALLED_KEY, FIX_MODE_KEY, CONFIRM_EXEMPTIONS_KEY, SECTION_FILL_KEY,
    BUILD_CHANGE_KEY,
)
from ..code_review import REVIEW_STAGE_ID
from ..ledger import ledger_auto_ingest_allowed
from ..stage_orchestrator import UpstreamPendingError
from ..stage_reflection import reflection_has_judgment, reflection_empty_hint
from ..gate_service import gate_result_fresh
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
    # 构建后契约回归核验的带责放行：承诺失效但仍要确认时，必须显式置 True 并给理由
    # （只解回归这一条，其余门禁照常拦；留痕写入阶段状态 contract_regression_ack）。
    accept_regression: Optional[bool] = None
    accept_regression_reason: Optional[str] = None


# 409 的 blocked_by 优先级（可操作性由高到低）：结构类必须改产出、不可豁免；
# 反思类可豁免。前端按 blocked_by 决定弹哪个对话框，故这里必须有确定性优先级，
# 不能靠「谁最后写谁赢」。
_BLOCKED_BY_PRIORITY = (
    (RESEARCH_SECTIONS_KEY, "research_sections"),
    (LEDGER_RESEARCH_FORMAT_KEY, "research_interaction_format"),
    # 台账未定稿（还有系统没调研完）排在「条目未闭环」之前：调研没齐备时逐条确认是伪动作，
    # 用户面对的是单侧编造的说法，无从判断真假。
    (LEDGER_PROVISIONAL_KEY, "ledger_provisional"),
    (LEDGER_STAGE_ID, "interaction_ledger"),
    # 回归核验排在台账之后：条目本身已闭环，是「实现把承诺弄丢了」，动作是补实现 / 修订契约
    (CONTRACT_REGRESSION_KEY, "contract_regression"),
    # 变更一致性排在回归核验之后：改了码但契约弄丢（回归）比「根本没改码」（变更）更值得先看
    (BUILD_CHANGE_KEY, "build_change"),
)


async def _validated_gate_pending(requirement_id: str, stage: str,
                                  codebase_id: Optional[str]) -> Optional[dict]:
    """双轨判据：读取节点上报的完整门禁结论，校验有效性与时效性。

    返回还原的 pending（供 confirm_stage 的 pending_override 消费），或 None 表示
    「无有效结论」→ 回落服务端现算判据。有效性三条：
    1. scope == "confirm"（排除运行前的「上游确认」门禁结论）；
    2. input_fingerprint 存在（老记录没有 → 回落）；
    3. 指纹与当前服务端状态一致（产出/反思/台账在节点跑完后又变了 → 失配 → 回落）。

    任何异常都 fail-open 到 None（回落服务端判据），绝不因读结论失败而阻断确认。
    """
    try:
        result = await db.get_gate_result(requirement_id, stage, codebase_id)
        if not result or result.get("scope") != "confirm":
            return None
        states = await state.list_states(requirement_id)
        # 指纹有效性唯一判据（与 UI 的 gate-results 端点同源）：过期/无指纹一律回落服务端现算。
        if not gate_result_fresh(result, states):
            logger.info("门禁结论不新鲜（%s/%s），回落服务端判据", stage, codebase_id)
            return None
        # blockers 还原成 pending：confirm_stage 的豁免/409 逻辑消费的就是这个结构
        pending: Dict[str, Any] = {}
        for b in (result.get("blockers") or []):
            if not isinstance(b, dict):
                continue
            key = b.get("code") or "unknown"
            if b.get("upstream_stage"):
                key = b["upstream_stage"]
            pending[key] = {
                "name": b.get("detail") or key,
                "blocked_by": b.get("blocked_by"),
                "items": b.get("items") or [],
                "entries": b.get("entries") or [],
                "reason": b.get("detail") or "",
            }
        return pending
    except Exception as e:
        logger.warning("读取门禁结论失败，回落服务端判据：%s", e)
        return None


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
    accept_regression = bool(body.accept_regression) if body else False
    accept_regression_reason = body.accept_regression_reason if body else None
    # allow_without_run=True：build 等配置了 confirm_without_run 的阶段，即使从未在
    # forge 内运行（无 draft）也允许直接确认——使用者可能已通过外部工具完成。
    # 双轨判据：优先消费节点上报的有效门禁结论（pending_override），无结论/指纹失配
    # 则传 None 回落服务端现算——单机部署与外部完成路径零回归（方案 §22.3）。
    pending_override = await _validated_gate_pending(requirement_id, stage, codebase_id)
    try:
        # 多代码库：确认的是「(阶段, 系统)」这一份产出，各系统独立确认互不影响
        st = await orchestrator.confirm_stage(requirement_id, stage, by=by,
                                              allow_without_run=True,
                                              codebase_id=codebase_id,
                                              exempt_reason=exempt_reason,
                                              accept_regression=accept_regression,
                                              accept_regression_reason=accept_regression_reason,
                                              pending_override=pending_override)
    except UpstreamPendingError as e:
        # 409：上一阶段（上游）尚有未确认的待确认事项。detail 带结构化清单，
        # 供前端弹出门禁弹窗逐项确认（与运行门禁 blocked_pending 同一交互）。
        detail: Dict[str, Any] = {
            "message": str(e),
            "upstream_pending": e.pending,
        }
        prov_info = e.pending.get(LEDGER_PROVISIONAL_KEY)
        if prov_info:
            # 台账未定稿：还有绑定系统没完成来源阶段调研。这不是「条目没确认」，而是
            # 「契约还不成立」——动作是去把那几个系统跑完，不是在台账里逐条点确认。
            detail.update({
                "code": 409,
                "blocked_by": "ledger_provisional",
                "pending_systems": prov_info.get("systems") or [],
                "reason": prov_info.get("reason") or "",
            })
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
        reg_info = e.pending.get(CONTRACT_REGRESSION_KEY)
        if reg_info:
            # 构建后契约回归核验：已闭环的契约在改码后核不到了。动作是「补实现 / 修订契约」，
            # 与台账未闭环（去逐条确认）是两回事，必须走不同弹窗文案。
            detail.update({
                "code": 409,
                "blocked_by": "contract_regression",
                "entries": reg_info.get("entries") or [],
                "warnings": reg_info.get("warnings") or [],
                "reason": reg_info.get("reason") or "",
                "summary": reg_info.get("summary") or "",
            })
        change_info = e.pending.get(BUILD_CHANGE_KEY)
        if change_info:
            # 构建变更一致性：执行器声称完成但 git 工作区零变更。这是确定性事实、不可豁免，
            # 动作是「重跑构建」，不是「带责放行」（零变更不存在放行的判断空间）。
            detail.update({
                "code": 409,
                "blocked_by": "build_change",
                "items": change_info.get("items") or [],
                "reason": change_info.get("reason") or "",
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
    llm_err = ""
    # LLM 失败要翻译成可操作提示再返回：裸抛会让前端只看到 "Internal Server Error"，
    # 用户不知道该换模型、调 timeout 还是走豁免（2026-11-15 反思超时排查时实测）。
    try:
        async for _ev in orchestrator._reflect_on_acceptance(
                stage_def, requirement_id, content, acceptance,
                provider, model, verifications=None):
            # 结论随事件流返回（不读单例属性）：同一阶段多系统并发反思时属性会被互相覆盖
            if _ev.get("type") == "reflection_result":
                reflection = _ev.get("data")
            elif _ev.get("type") == "error" and not llm_err:
                llm_err = (_ev.get("text") or "").strip()
    except Exception as e:  # LLM 客户端偶发未包装异常（网络断开等）
        llm_err = llm_err or f"{type(e).__name__}: {e}"
    if not reflection:
        hint = ("可操作建议：① 在「模型方案」把验收侧换成大上下文模型；"
                "② 调大 providers.yaml 对应供应商的 timeout；"
                "③ 若已人工核对过产出，可在确认对话框填写理由走「带责豁免」。")
        msg = (llm_err or "未生成反思结论") + "\n" + hint
        raise HTTPException(status_code=502, detail=msg)
    # 零判定 ≠ 判定通过：模型返回了 JSON 却没有一条 criterion（执行器只回叙述、把外层
    # 包装字段当结论……）。据此落库会把旧结论覆盖成空、还清掉「反思过期」标记，
    # 用户看到「已重新反思」但卡片毫无变化 —— 这就是 2026-11-21「点重新反思无进展」。
    # 故：不写库、不清 stale，如实报错并给出原文摘录。
    if not reflection_has_judgment(reflection):
        raise HTTPException(status_code=502, detail=reflection_empty_hint(reflection))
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
    # 构建被驳回：隔离副本里的改动一并丢弃（原检出从来没被改过，所以「回滚」= 删副本）。
    # 放在驳回之后：即便清理失败，状态机也已经回退，不影响用户重跑。
    discarded = None
    try:
        from ..build_sandbox import discard_all
        discarded = await asyncio.to_thread(discard_all, requirement_id, codebase_id)
    except Exception as e:
        logger.warning(f"丢弃构建隔离副本失败（非致命，可在构建沙箱接口手动清理）: {e}")
    return {"success": True, "stage": stage, "status": "rejected",
            "codebase_id": codebase_id or None,
            "sandbox_discarded": bool((discarded or {}).get("discarded"))}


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


# ============ 构建隔离沙箱（worktree 副本） ============
# 为什么单独暴露这三个接口：合入 / 丢弃原本绑定在确认与驳回上，但用户也可能需要
# 「先看一眼副本里有什么」「合不进去时手动处理」。只读状态 + 两个显式动作，
# 不做自动清理（自动删副本会让人以为改动丢了）。


@router.get("/api/requirements/{requirement_id}/build-sandbox")
async def get_build_sandbox(requirement_id: str, request: Request = None):
    """当前构建隔离副本状态：路径 / 临时分支 / 未提交改动 / 领先基线几个提交。"""
    await _require_requirement_access(request, requirement_id)
    from ..build_sandbox import status
    return await asyncio.to_thread(status, requirement_id)


@router.post("/api/requirements/{requirement_id}/build-sandbox/apply")
async def apply_build_sandbox(requirement_id: str,
                              codebase_id: Optional[str] = Query(None),
                              request: Request = None):
    """把副本改动提交并快进合入原分支（确认构建时会自动做，这里给手动入口）。

    返回 `applied/reason/details`：`ff_failed` 表示原分支已前进或有本地改动，
    **不会**强行 merge，副本保留（`details[].path` 给出位置）。
    """
    await _require_requirement_access(request, requirement_id)
    from ..build_sandbox import apply as apply_sandboxes
    res = await asyncio.to_thread(apply_sandboxes, requirement_id, codebase_id,
                                 f"forge: 手动合入构建产物（{requirement_id}）")
    if res.get("reason") == "ff_failed":
        raise HTTPException(status_code=409, detail={
            "message": res.get("message") or "无法快进合入原分支",
            "blocked_by": "build_sandbox_ff",
            "details": res.get("details") or [],
        })
    return res


@router.post("/api/requirements/{requirement_id}/build-sandbox/discard")
async def discard_build_sandbox(requirement_id: str,
                                codebase_id: Optional[str] = Query(None),
                                request: Request = None):
    """丢弃构建副本与临时分支。原检出从未被修改，所以这里没有「回滚」风险。"""
    await _require_requirement_access(request, requirement_id)
    from ..build_sandbox import discard_all
    return await asyncio.to_thread(discard_all, requirement_id, codebase_id)
