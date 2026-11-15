"""forge · ledger API 路由（从 server.py 拆分，端点契约不变）"""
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
from ..stage_ledger import (
    ledger_auto_ingest_allowed, ledger_pending_cards, ledger_confirmed_cards,
)
from ..stage_orchestrator import UpstreamPendingError
from ..stage_store import StageStateStore, ForgeDB, record_id_to_str, _sys_suffix
from ..llm_client import LLMClient, DEFAULT_PROXY_URL

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ledger"])

@router.get("/api/requirements/{requirement_id}/interaction-ledger")
async def get_interaction_ledger(requirement_id: str,
                                 codebase_id: Optional[str] = Query(None),
                                 auto_ingest: bool = Query(True),
                                 request: Request = None):
    """读取台账：条目 / 待确认项 / 已确认项 / 整体状态。

    auto_ingest=true 且台账从未入过账（且未被主动清空）时做一次懒入账（兼容「功能上线前
    research 已确认」的需求）；正常情况下入账发生在各系统 research 确认时
    （confirm_stage → ingest_interaction_ledger）。用户点过「清空台账」后不再自动回填。
    """
    await _require_requirement_access(request, requirement_id)
    enabled = orchestrator.ledger_enabled()
    summary: Dict[str, Any] = {}
    if enabled:
        try:
            st0 = await orchestrator.get_ledger_state(requirement_id)
            if auto_ingest and ledger_auto_ingest_allowed(st0):
                summary = await orchestrator.ingest_interaction_ledger(requirement_id)
        except Exception as e:
            logger.warning(f"交互契约台账懒入账失败: {e}")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    entries = orchestrator.entries_with_status(st)
    # 当前绑定代码库 id 集合（前端据此判断哪些条目「对端未绑定」= 悬空，给出提醒）
    bound_system_ids: List[str] = []
    try:
        bound_system_ids = [b.get("id") for b in await orchestrator.ledger_bindings(requirement_id)
                            if b.get("id")]
    except Exception:
        pass
    # 条目归属系统名（前端展示用；entries 里已有 name，这里补一份 id→name 便于筛选）
    systems: List[Dict[str, str]] = []
    try:
        for b in await orchestrator.ledger_bindings(requirement_id):
            if any((b.get("id") or "") in (e.get("systems") or []) for e in entries):
                systems.append({"id": b.get("id") or "", "name": b.get("name") or "未命名"})
    except Exception:
        pass
    content = st.get("draft_content") or st.get("confirmed_content") or ""
    unclosed = [e for e in entries if (e.get("status") or "draft") != "confirmed"]
    confirmed_entries = [e for e in entries if (e.get("status") or "") == "confirmed"]
    return {
        "enabled": enabled,
        "stage": LEDGER_STAGE_ID,
        "virtual": True,
        "status": st.get("status") or "pending",
        "revision": st.get("revision") or 0,
        "content": content,
        "entries": entries,
        "systems": systems,
        "total": len(entries),
        "unclosed": len(unclosed),
        # 卡片数据直接以结构化条目为事实源（一条条目一张卡），不再反解 markdown，
        # 避免一条实体条目被拆成多张已确认卡片。
        "pending_items": ledger_pending_cards(entries),
        "confirmed_items": ledger_confirmed_cards(confirmed_entries),
        "gate": orchestrator.ledger_gate_enabled(),
        "consumers": orchestrator.ledger_consumer_stages(),
        "updated_at": st.get("updated_at"),
        "confirmed_at": st.get("confirmed_at"),
        # 清空状态：前端据此显示「已清空，待重建」而不是「暂无条目（等 research）」
        "cleared_at": st.get("cleared_at"),
        "cleared_by": st.get("cleared_by"),
        "archived_len": len(st.get("archived_content") or ""),
        "removed_count": len(st.get("removed_history") or []),
        "bound_system_ids": bound_system_ids,
        "ingest": summary,
    }




@router.post("/api/requirements/{requirement_id}/interaction-ledger/ingest")
async def ingest_interaction_ledger(requirement_id: str,
                                    force: bool = Query(False),
                                    request: Request = None):
    """手动重新归并入账（各系统 research 重新确认 / 历史数据补齐时使用）。"""
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400,
                            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        summary = await orchestrator.ingest_interaction_ledger(requirement_id, force=force)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"归并失败：{e}")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    return {"success": True, **{k: v for k, v in summary.items() if k != "content"},
            "status": st.get("status") or "pending"}


# ============ 台账条目级确认 / 争议裁决 ============


@router.post("/api/requirements/{requirement_id}/interaction-ledger/rebuild")
async def rebuild_interaction_ledger(requirement_id: str, request: Request = None):
    """按各系统现有 research 重建台账（清空既有条目，ID 从 C-1 重排）。

    用于历史条目由旧提示词 / 旧解析规则生成的场景：那些条目没有方向、缺代码依据、
    甚至 iface 解析错，无法确认也无法归并（会留下僵尸条目）。旧文档会归档到
    `archived_content`，可追溯。注意：**已确认条目也会被清空**。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400,
                            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        summary = await orchestrator.rebuild_interaction_ledger(requirement_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"重建台账失败：{e}")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    return {"success": True, **{k: v for k, v in summary.items() if k != "content"},
            "total": len(st.get("entries") or []),
            "status": st.get("status") or "pending"}




class LedgerResetReq(BaseModel):
    # 破坏性操作护栏：前端二次确认后必须显式带 confirm=true，避免误调 / 误重放把契约清掉
    confirm: bool = False
    operator: Optional[str] = None     # 操作者（默认 human），写入 cleared_by




@router.post("/api/requirements/{requirement_id}/interaction-ledger/reset")
async def reset_interaction_ledger_api(requirement_id: str,
                                       body: LedgerResetReq = None,
                                       request: Request = None):
    """清空台账（**不**自动重新入账）。

    与 `rebuild` 的分工：
      - rebuild：清空 + 立刻按各系统现有 research 重灌（research 已对，只是条目脏）；
      - reset：只清空，条目从零开始（弃用旧契约 / 想手工维护 / research 要整个重来）。

    清空后：旧文档归档（`archived_content`）、落 `cleared_at` 阻止懒入账回填、
    全部绑定系统自 plan 起标 stale、且台账门禁会拦「已清空未重建」直到重新归并。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400,
                            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    if not (body and body.confirm):
        raise HTTPException(status_code=400,
                            detail="清空台账会丢弃全部契约条目（含已确认）：请二次确认后带 confirm=true 重试")
    try:
        summary = await orchestrator.reset_interaction_ledger(
            requirement_id, operator=(body.operator or "human"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"清空台账失败：{e}")
    return {"success": True, **summary}




class RequirementResetOutputsReq(BaseModel):
    # 破坏性操作护栏：前端二次确认后必须显式带 confirm=true，避免误调 / 误重放把全部产出清掉
    confirm: bool = False
    operator: Optional[str] = None           # 操作者（默认 human）
    clear_ledger: bool = True                # 是否一并清空跨系统交互契约台账（默认清空）




@router.post("/api/requirements/{requirement_id}/outputs/reset")
async def reset_requirement_outputs_api(requirement_id: str,
                                       body: RequirementResetOutputsReq = None,
                                       request: Request = None):
    """一键清空需求全部产出，回到「待运行」干净态（系统打磨阶段推倒重来用）。

    清空范围：六阶段产出文档（含各自待确认 / 已确认事项）+ 跨系统交互契约台账（已确认亦清空、旧条目归档）
    + 评审范围待确认事项；代码库绑定 / 阶段提示词覆盖 / 需求原文 保留。

    破坏性操作，必须二次确认（confirm=true）。
    """
    await _require_requirement_access(request, requirement_id)
    if not (body and body.confirm):
        raise HTTPException(
            status_code=400,
            detail="清空全部产出会丢弃所有阶段文档与跨系统契约：请二次确认后带 confirm=true 重试")
    try:
        summary = await orchestrator.reset_requirement_outputs(
            requirement_id, operator=(body.operator or "human"),
            clear_ledger=bool(body.clear_ledger))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"清空需求全部产出失败：{e}")
    return {"success": True, **summary}




@router.delete("/api/requirements/{requirement_id}/interaction-ledger/entries/{entry_id}")
async def delete_ledger_entry(requirement_id: str, entry_id: str,
                              allow_confirmed: bool = Query(False),
                              codebase_id: Optional[str] = Query(None),
                              request: Request = None):
    """删除单条台账条目（脏数据 / 重复入账的最小粒度清理）。

    已确认条目须显式 `allow_confirmed=true`——删掉它等于单方面废弃一条已对齐的契约，
    且会传导：全部系统自 plan 起标 stale。被删的 `C-x` 编号不再复用。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400,
                            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        res = await orchestrator.remove_interaction_entry(
            requirement_id, entry_id, codebase_id=codebase_id,
            allow_confirmed=allow_confirmed)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除条目失败：{e}")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    return {"success": True, **res,
            "status": st.get("status") or "pending"}




class LedgerEntryConfirmReq(BaseModel):
    resolution: Optional[str] = None   # 争议裁决 / 契约修订后的正确契约（可选，非空则版本 +1）
    codebase_id: Optional[str] = None  # 发起系统：用于排除「自己」不被自己的修订标 stale
    iface: Optional[str] = None        # 修订时改写「接口/事件」名称（如去掉「（待定）」标注）




@router.post("/api/requirements/{requirement_id}/interaction/{entry_id}/confirm")
async def confirm_interaction_entry(requirement_id: str, entry_id: str,
                                   body: LedgerEntryConfirmReq = None,
                                   request: Request = None):
    """确认单条跨系统契约条目（draft / conflict → confirmed），可选带入人工裁决契约。

    与「POST /api/stage/pending/confirm + stage=interaction_ledger」等价的两条入口：
    前者走勾选清单（逐条点确认），本接口按条目 ID 直连（前端表格行内「确认 / 裁决」按钮），
    裁决时 `resolution` 覆盖契约要点并把版本 +1，进而触发对端系统 stale 与评审范围失效。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        res = await orchestrator.confirm_interaction_entry(
            requirement_id, entry_id,
            resolution=(body.resolution if body else None),
            codebase_id=(body.codebase_id if body else None),
            iface=(body.iface if body else None),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, **{k: v for k, v in res.items() if k != "content"}}


class LedgerEntryEditReq(BaseModel):
    iface: Optional[str] = None      # 改写「接口/事件」名称（留空 = 不改）
    detail: Optional[str] = None     # 改写契约要点（留空 = 不改）
    direction: Optional[str] = None  # `调用方 → 被调方`（留空 = 不改）
    codebase_id: Optional[str] = None  # 操作方系统：自己不被自己的编辑标 stale


@router.patch("/api/requirements/{requirement_id}/interaction/entries/{entry_id}")
async def edit_interaction_entry(requirement_id: str, entry_id: str,
                                 body: LedgerEntryEditReq = None,
                                 request: Request = None):
    """编辑单条契约的内容（接口名 / 契约要点 / 调用方向），**不**顺带确认。

    与「补正 / 裁决」（POST /interaction/{id}/confirm 带 resolution）的区别：
      - 补正 / 裁决 = 改内容 + 拍板，一步到已确认（补方向、补证据、裁争议）；
      - 编辑 = 只改内容，状态回落待确认——契约是下游施工依据，内容变了必须重确认。

    服务端会做三件联动（避免改完后阶段确认环节读到过期信息）：
      1. 版本 +1；原本已确认 → 对端系统（含被换掉的旧对端）自 plan 起 stale；
      2. 下游文档里该条目的 `[C-x]` 引用项与旧投影块一并摘除；
      3. 台账文档重渲染，表格与待确认 / 已确认清单随即对齐。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    if body is None:
        raise HTTPException(status_code=400, detail="缺少请求体")
    try:
        res = await orchestrator.update_interaction_entry(
            requirement_id, entry_id,
            iface=body.iface, detail=body.detail, direction=body.direction,
            codebase_id=body.codebase_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"编辑条目失败：{e}")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    return {"success": True, **res, "status": st.get("status") or "pending"}


class LedgerEntryMergeReq(BaseModel):
    primary_id: str                     # 保留的主条目（接口名沿用主条目）
    duplicate_id: str                   # 被合并删除的重复条目
    codebase_id: Optional[str] = None   # 发起系统：用于排除「自己」不被自己的合并标 stale


@router.post("/api/requirements/{requirement_id}/interaction/merge")
async def merge_interaction_entries(requirement_id: str, body: LedgerEntryMergeReq,
                                   request: Request = None):
    """合并两条「其实是同一个接口」的契约（保留主条目 primary_id，删除重复条目 duplicate_id）。

    同一逻辑接口因 research 写法不同（代码符号 `XxxController.method()` 与 URL 路径 `pos/pay`）
    被解析成两条契约时，用本接口显式归并——比自动模糊合并安全（不会误并两条不同接口）。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        res = await orchestrator.merge_interaction_entries(
            requirement_id, body.primary_id, body.duplicate_id,
            codebase_id=body.codebase_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"合并条目失败：{e}")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    return {"success": True, **{k: v for k, v in res.items() if k != "content"},
            "status": st.get("status") or "pending"}


# ============ 读取阶段产出 ============
