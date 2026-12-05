"""forge · review API 路由（从 server.py 拆分，端点契约不变）"""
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
from ..ledger import ledger_auto_ingest_allowed
from ..stage_orchestrator import UpstreamPendingError
from ..stage_store import StageStateStore, ForgeDB, record_id_to_str, _sys_suffix
from ..llm_client import LLMClient, DEFAULT_PROXY_URL

logger = logging.getLogger(__name__)

router = APIRouter(tags=["review"])

@router.get("/api/requirements/{requirement_id}/review-scope")
async def review_scope(requirement_id: str,
                       codebase_id: Optional[str] = Query(None)):
    """返回评审将覆盖的范围（不调 LLM、不含完整 diff）：逐代码库解析出的
    分支 / 模式 / 需求名称关键词匹配情况 / 提交数，以及 4 个待确认事项的确认状态。
    供前端在评审卡片透明展示「会被评审什么」并逐项确认范围。
    无可用代码库绑定时返回 {ok:false, reason:'no_codebase'}。"""
    pairs = await orchestrator.collect_review_scope(
        requirement_id, with_diff=False, codebase_id=codebase_id)
    if not pairs:
        return {"ok": False, "reason": "no_codebase",
                "message": "尚未绑定可用的代码库（需填写本地路径并指向 git 仓库）。"}
    repos = []
    collecteds = []   # 采集成功的库：供评审范围事项 / 签名复用
    for b, collected in pairs:
        if collected.get("ok"):
            collecteds.append(collected)
            repos.append({
                "name": b.get("name"), "local_path": collected["repo"],
                "branch": collected["branch"], "ok": True,
                "mode": collected.get("scope_mode"),
                "since": collected.get("since"), "until": collected.get("until"),
                "requirement_name": collected.get("requirement_name"),
                "keywords": collected.get("keywords"),
                "total_commits": collected.get("total_commits"),
                "matched_commits": collected.get("matched_commits"),
                "excluded_commits": collected.get("excluded_commits"),
                "commit_count": collected.get("commit_count"),
                "file_count": collected.get("file_count"),
                "insertions": collected.get("insertions"),
                "deletions": collected.get("deletions"),
                "truncated": collected.get("truncated"),
                "commits": collected.get("commits"),
                "files": collected.get("files"),
            })
        else:
            repos.append({"name": b.get("name"), "local_path": b.get("local_path"),
                          "branch": b.get("branch"), "ok": False,
                          "error": collected.get("error"), "message": collected.get("message")})
    # 4 个待确认事项（代码分支 / 本地代码库地址 / 代码时间范围 / 提交记录匹配关键字）
    # 及逐项确认状态；签名与已确认状态不一致时 resolve 内部自动重置为未确认。
    items: List[Dict[str, Any]] = []
    confirmed = False
    confirmed_at = None
    if collecteds:
        items, scope_state = await orchestrator.resolve_review_scope_items(
            requirement_id, collecteds, codebase_id=codebase_id)
        confirmed = bool(scope_state.get("all_confirmed"))
        confirmed_at = scope_state.get("confirmed_at")
    return {"ok": True, "repos": repos,
            "total_commit_count": sum(r.get("commit_count", 0) for r in repos if r.get("ok")),
            "items": items,
            "confirmed": confirmed, "confirmed_at": confirmed_at}




@router.post("/api/stage/review/collect")
async def review_collect(requirement_id: str = Query(...),
                         codebase_id: Optional[str] = Query(None),
                         request: Request = None):
    """预览评审采集：按需求绑定的代码库 + 需求名称关键词采集 commit / 文件统计（不调 LLM），
    供前端「预览评审范围」。完整 diff 不入响应（体积可能很大）。
    访问权：admin 或该需求的协作人。"""
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)
    pairs = await orchestrator.collect_review_scope(
        requirement_id, with_diff=True, codebase_id=codebase_id)
    if not pairs:
        raise HTTPException(status_code=400,
                            detail="尚未绑定可用的代码库（需填写本地路径并指向 git 仓库）。")
    collecteds = []
    for b, collected in pairs:
        if not collected.get("ok"):
            raise HTTPException(status_code=400, detail=collected.get("message"))
        collecteds.append(collected)
    return {
        "ok": True,
        "repos": [{
            "name": c.get("requirement_name"), "local_path": c["repo"], "branch": c["branch"],
            "mode": c.get("scope_mode"), "since": c.get("since"), "until": c.get("until"),
            "keywords": c.get("keywords"), "total_commits": c.get("total_commits"),
            "matched_commits": c.get("matched_commits"),
            "excluded_commits": c.get("excluded_commits"),
            "commit_count": c.get("commit_count"), "file_count": c.get("file_count"),
            "insertions": c.get("insertions"), "deletions": c.get("deletions"),
            "truncated": c.get("truncated"), "commits": c.get("commits"), "files": c.get("files"),
        } for c in collecteds],
        "total_commit_count": sum(c.get("commit_count", 0) for c in collecteds),
        "total_diff_chars": sum(len(c.get("diff") or "") for c in collecteds),
        "truncated": any(c.get("truncated") for c in collecteds),
    }




@router.post("/api/requirements/{requirement_id}/review-scope/confirm")
async def confirm_review_scope(requirement_id: str,
                               codebase_id: Optional[str] = Query(None),
                               request: Request = None):
    """一键确认评审范围全部待确认事项（按建议值采纳）。

    逐项确认请走标准入口 `POST /api/stage/pending/confirm`（stage=review），
    可对「需输入」类事项（时间范围 / 关键字）填自定义值；本端点用于快速全量确认。
    绑定被改 / 需求名变化导致签名不一致时，确认自动失效，需重新确认。
    """
    await _require_requirement_access(request, requirement_id)
    pairs = await orchestrator.collect_review_scope(
        requirement_id, with_diff=False, codebase_id=codebase_id)
    collecteds = [c for _, c in pairs if c.get("ok")]
    if not collecteds:
        raise HTTPException(status_code=400,
                            detail="尚未绑定可用的代码库（需填写本地路径并指向 git 仓库）。")
    items, scope_state = await orchestrator.resolve_review_scope_items(
        requirement_id, collecteds, codebase_id=codebase_id)
    now = datetime.now().isoformat()
    conf = dict(scope_state.get("items") or {})
    for it in items:
        rec = conf.get(it["scope_key"]) or {}
        rec.setdefault("confirmed_at", now)
        rec.setdefault("confirmation", "")
        conf[it["scope_key"]] = rec
    scope_state["items"] = conf
    scope_state["confirmed_at"] = now
    scope_state["all_confirmed"] = True
    try:
        await state.forge_db.save_review_scope_state(requirement_id, scope_state, codebase_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存确认状态失败: {e}")
    return {"success": True, "confirmed": True, "confirmed_at": now,
            "codebase_id": codebase_id or None, "items": items}




@router.delete("/api/requirements/{requirement_id}/review-scope/confirm")
async def unconfirm_review_scope(requirement_id: str,
                                 codebase_id: Optional[str] = Query(None),
                                 request: Request = None):
    """重置**某系统**的评审范围确认（清空 4 个待确认事项的确认记录，重新逐项确认）。"""
    await _require_requirement_access(request, requirement_id)
    try:
        await state.forge_db.delete_review_scope_state(requirement_id, codebase_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"清除确认状态失败: {e}")
    return {"success": True, "confirmed": False}


# ============ 评审发现（静态审查问题清单结构化抽取）+ 逐条采纳修复 ============
# 服务端按需求加锁，保证同一需求同一时刻只有一条发现在修复（逐条采纳）。
_review_fix_locks: Dict[str, "asyncio.Lock"] = {}




def _fix_lock(requirement_id: str) -> "asyncio.Lock":
    if requirement_id not in _review_fix_locks:
        _review_fix_locks[requirement_id] = asyncio.Lock()
    return _review_fix_locks[requirement_id]




@router.get("/api/requirements/{requirement_id}/review/findings")
async def review_findings(requirement_id: str,
                          codebase_id: Optional[str] = Query(None)):
    """返回评审阶段「静态审查问题清单」的结构化发现（含逐条修复状态）。

    首次或评审报告变更（content_hash 不一致）时，由 LLM 抽取并缓存；否则直接返回缓存。
    无评审产出时返回 {ok:false, reason:'no_review'}。
    多代码库下按 codebase_id 取该系统的评审产出。
    """
    st = await state.get_state(requirement_id, "review", codebase_id)
    content = (st or {}).get("draft_content") or (st or {}).get("confirmed_content") or ""
    if not content:
        return {"ok": False, "reason": "no_review", "message": "评审尚未产出，无法抽取发现。"}
    h = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    doc = await state.forge_db.get_review_findings(requirement_id)
    if not doc or doc.get("content_hash") != h or doc.get("findings") is None:
        findings = await orchestrator.extract_static_findings(content)
        doc = await state.forge_db.save_review_findings(requirement_id, h, findings)
    return {"ok": True, "findings": doc.get("findings") or [],
            "content_hash": doc.get("content_hash"), "extracted": doc.get("content_hash") != h}




@router.post("/api/requirements/{requirement_id}/review/findings/{finding_id}/adopt")
async def adopt_finding(requirement_id: str, finding_id: str, request: Request = None):
    """流式采纳修复单条评审发现：严格范围受限地用 Claude Code 修改真实代码库。

    返回 text/event-stream：content/tool/diff/done/error/cleanup 事件。服务端按需求加锁，
    已有修复进行中时直接拒绝（逐条采纳）。无 Claude Code CLI / 未绑定代码库时返回清晰错误。
    """
    await _require_requirement_access(request, requirement_id)
    # 先取发现，确认存在
    doc = await state.forge_db.get_review_findings(requirement_id)
    if not doc or doc.get("content_hash") is None:
        raise HTTPException(status_code=400, detail="尚无评审发现，请先打开评审卡片加载发现。")
    finding = next((f for f in doc.get("findings", []) if str(f.get("id")) == str(finding_id)), None)
    if not finding:
        raise HTTPException(status_code=404, detail=f"未发现 id={finding_id} 的评审发现。")

    lock = _fix_lock(requirement_id)
    if lock.locked():
        raise HTTPException(
            status_code=409,
            detail="该需求已有评审发现正在采纳修复中（逐条采纳），请等待当前修复完成后再试。")

    async def sse():
        async with lock:
            failed = False
            try:
                async for chunk in orchestrator.run_finding_fix(requirement_id, finding):
                    if isinstance(chunk, dict):
                        msg = dict(chunk)
                    else:
                        msg = {"content": chunk}
                    # 流内已判定失败时，末尾绝不能再补 done，否则前端会把失败误判为成功。
                    if msg.get("type") == "error" or msg.get("error"):
                        failed = True
                    yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
                if not failed:
                    yield f"data: {json.dumps({'done': True}, ensure_ascii=False)}\n\n"
            except Exception as e:
                logger.error(f"采纳修复流式失败: {e}", exc_info=True)
                # 与流内错误事件统一形态：error 供前端判定，type/text 供日志展示。
                yield f"data: {json.dumps({'type': 'error', 'error': str(e), 'text': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")




class KeepFindingReq(BaseModel):
    revert: Optional[bool] = False   # True 时撤销「保持现状」，回到待处理




@router.post("/api/requirements/{requirement_id}/review/findings/{finding_id}/keep")
async def keep_finding(requirement_id: str, finding_id: str, req: Optional[KeepFindingReq] = None,
                       request: Request = None):
    """标记单条评审发现「保持现状」（不采纳建议、不改代码）。

    仅翻转该发现的 fix_status（kept / 撤销 revert 回 pending），不触碰代码库；
    与采纳修复互不冲突，但前端在其它发现修复进行中会禁用本按钮以统一「逐条」体验。
    """
    await _require_requirement_access(request, requirement_id)
    doc = await state.forge_db.get_review_findings(requirement_id)
    if not doc or doc.get("content_hash") is None:
        raise HTTPException(status_code=400, detail="尚无评审发现，请先打开评审卡片加载发现。")
    finding = next((f for f in doc.get("findings", []) if str(f.get("id")) == str(finding_id)), None)
    if not finding:
        raise HTTPException(status_code=404, detail=f"未发现 id={finding_id} 的评审发现。")
    revert = bool(req and req.revert)
    new_status = "pending" if revert else "kept"
    patch = {"fix_status": new_status,
             "fix_at": None if revert else datetime.now().isoformat()}
    if not revert:
        patch["fix_error"] = None   # 清空历史失败信息，标记为有意保持
    await state.forge_db.patch_review_finding(requirement_id, finding_id, patch)
    return {"ok": True, "finding_id": finding_id, "fix_status": new_status}


# ============ 需求 ↔ 代码库绑定（可多个：git 地址 + 分支 + 可选本地路径） ============
