"""forge · review API 路由（从 server.py 拆分，端点契约不变）"""
import json
import asyncio
import hashlib
import logging
from typing import Optional, List, Dict, Any
from datetime import datetime

from fastapi import (
    APIRouter, HTTPException, Query, Request,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .state import orchestrator, state
from ..review_service import ReviewService
from .deps import (
    _require_requirement_access,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["review"])

@router.get("/api/requirements/{requirement_id}/review-scope")
async def review_scope(requirement_id: str,
                       codebase_id: Optional[str] = Query(None)):
    """评审范围前置条件快照（不调 LLM、不含完整 diff）：逐代码库解析出的分支 /
    时间窗 / 关键词 / 命中提交数 / 文件变更量，以及统一的状态机：

      state = no_codebase | collect_failed | unconfirmed | stale | tuning_error | confirmed

    评审范围是 review 阶段的**前置条件**（独立于阶段产出文档），不再混入
    待确认 / 已确认事项列表；看板顶部的前置条件面板据此展示并一次确认。"""
    return await orchestrator.review_scope_snapshot(
        requirement_id, codebase_id=codebase_id)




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
    """一次性确认（锁定）评审范围：按当前生效值（含已保存的自定义时间窗 /
    关键词）整体确认；确认前先验证自定义参数能成功重采。

    评审范围是 review 的前置条件，调参后需回到未确认状态、重新点本端点确认。
    绑定被改 / 需求名变化 / 交互契约修订导致签名不一致时，确认自动失效。"""
    await _require_requirement_access(request, requirement_id)
    try:
        return await orchestrator.confirm_all_review_scope(
            requirement_id, codebase_id=codebase_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存确认状态失败: {e}")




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


class ScopeItemEditReq(BaseModel):
    scope_key: str                    # "<库序号>:time_range" | "<库序号>:keywords"
    value: str = ""                   # 新值；留空 = 清除自定义值、回到自动建议值
    item_text: str = ""               # 可选：事项文本（用于校验，面板可传空）


@router.post("/api/requirements/{requirement_id}/review-scope/item")
async def edit_review_scope_item(requirement_id: str,
                                 codebase_id: Optional[str] = Query(None),
                                 req: ScopeItemEditReq = None,
                                 request: Request = None):
    """调整单个评审范围参数（时间窗 / 匹配关键词）：立即重采并回显生效值预览，
    但**不记确认**——调参后范围已变，需重新点「确认此范围」才放行运行评审。
    value 留空 = 回到自动建议值；分支 / 本地路径不可在此编辑（由代码库绑定决定）。"""
    await _require_requirement_access(request, requirement_id)
    if not req or not (req.scope_key or "").strip():
        raise HTTPException(status_code=400, detail="需要 scope_key（形如 0:time_range）")
    try:
        res = await orchestrator.edit_review_scope_item(
            requirement_id, req.scope_key.strip(), req.item_text,
            req.value, codebase_id=codebase_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, **res}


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
        # 发现出自 LLM 抽取：路径 / 行号过代码事实校验后再落库，标 unverified 供前端提示
        binds = await state.forge_db.list_codebase_bindings(requirement_id)
        # 事实校验要触盘（is_file / rglob）：异步路径禁直调同步 IO（红线 8）
        findings = await asyncio.to_thread(ReviewService.verify_findings, findings, binds)
        doc = await state.forge_db.save_review_findings(requirement_id, h, findings)
    else:
        # 缓存命中也可能缺校验标记：事实校验上线前抽取的历史发现、以及执行节点
        # 直接回写的 findings（agent_result ③ 不做校验）都没有 `unverified` 字段，
        # 前端 `!!f.unverified` 恒为假 → 假路径发现的按钮仍可点击。读侧补判一次
        # 并回写（只补标记，不重抽取）；绑定的 local_path 是控制面本机路径，
        # 读不到时 verify_findings 全标 unverified，与 run_finding_fix 的口径一致。
        findings = doc.get("findings") or []
        if findings and any(not isinstance(f, dict) or "unverified" not in f
                            for f in findings):
            binds = await state.forge_db.list_codebase_bindings(requirement_id)
            findings = await asyncio.to_thread(ReviewService.verify_findings, findings, binds)
            doc = await state.forge_db.save_review_findings(
                requirement_id, doc.get("content_hash") or h, findings)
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
