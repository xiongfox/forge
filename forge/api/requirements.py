"""forge · requirements API 路由（从 server.py 拆分，端点契约不变）"""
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
from ..stage_store import (
    StageStateStore, ForgeDB, record_id_to_str, norm_mid, _sys_suffix,
)
from ..llm_client import LLMClient, DEFAULT_PROXY_URL

logger = logging.getLogger(__name__)

router = APIRouter(tags=["requirements"])

REQUIREMENTS_DIR = Path(__file__).parent.parent.parent / "requirements"
REQUIREMENTS_DIR.mkdir(parents=True, exist_ok=True)

def _safe_doc_name(title: str) -> str:
    """把需求名称清洗为合法文件名（去文件系统危险字符 / 折叠空白 / 限长）。"""
    import re
    name = (title or "requirement").strip()
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:120] or "requirement"




def _doc_filename(title: str) -> str:
    return f"{_safe_doc_name(title)}.md"




async def _unique_doc_name(requirement_id: str, title: str) -> str:
    """按需求名称命名；若与「其它需求」已占用的文件名冲突，追加短 id 避免互相覆盖。"""
    base = _doc_filename(title)
    try:
        others = await db.list_requirements()
    except Exception:
        return base
    for o in others:
        if o.get("id") == requirement_id:
            continue
        if o.get("doc_path") == base:
            short = str(requirement_id).split(":")[-1]
            return f"{_safe_doc_name(title)}__{short}.md"
    return base




async def write_requirement_doc(requirement_id: str, md_text: str) -> str:
    """写入/覆盖需求 Markdown 文档，返回文件名。旧文件名（因改名）会被清理。"""
    rec = await db.get_requirement(requirement_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"需求不存在: {requirement_id}")
    title = rec.get("name") or "requirement"
    fname = await _unique_doc_name(requirement_id, title)
    target = REQUIREMENTS_DIR / fname
    old = rec.get("doc_path")
    if old and old != fname and (REQUIREMENTS_DIR / old).exists():
        try:
            (REQUIREMENTS_DIR / old).unlink()
        except OSError as e:
            logger.warning(f"清理旧需求文档失败（{old}）：{e}")
    target.write_text(md_text, encoding="utf-8")
    await db.set_requirement_doc(requirement_id, fname, fname)
    return fname




async def rename_requirement_doc(requirement_id: str, new_title: str) -> Optional[str]:
    """需求名称变更时，把已存在的 Markdown 文档重命名为新名称；无文档则无操作。"""
    rec = await db.get_requirement(requirement_id)
    old = rec.get("doc_path") if rec else None
    if not old:
        return None
    old_path = REQUIREMENTS_DIR / old
    if not old_path.exists():
        return None
    new_name = await _unique_doc_name(requirement_id, new_title)
    if new_name == old:
        return old
    new_path = REQUIREMENTS_DIR / new_name
    old_path.rename(new_path)
    await db.set_requirement_doc(requirement_id, new_name, new_name)
    return new_name




async def delete_requirement_doc(requirement_id: str) -> None:
    """删除需求时一并删除其 Markdown 文档文件。"""
    try:
        rec = await db.get_requirement(requirement_id)
    except Exception:
        rec = None
    old = rec.get("doc_path") if rec else None
    if old and (REQUIREMENTS_DIR / old).exists():
        try:
            (REQUIREMENTS_DIR / old).unlink()
        except OSError as e:
            logger.warning(f"删除需求文档失败（{old}）：{e}")
    try:
        await db.clear_requirement_doc(requirement_id)
    except Exception as e:
        logger.warning(f"清除需求文档路径失败（{requirement_id}）：{e}")


# 前端静态看板（单文件 HTML，与后端同源部署，无需独立前端端口）
# WEB_DIR 由 index/board 页面路由使用，已迁至 server.py




class CodebaseBindingReq(BaseModel):
    name: Optional[str] = None
    git_url: str
    branch: Optional[str] = None
    local_path: Optional[str] = None
    # 系统负责人（协作人 user id 或展示名）；团队协作场景下每个代码库有各自负责人，
    # 前端胶囊系统条据此展示负责人头像、并作为 stale 通知的归属。缺省为空（未指定）。
    owner: Optional[str] = None




@router.get("/api/requirements/{requirement_id}/codebases")
async def list_codebases(requirement_id: str):
    try:
        cbs = await state.forge_db.list_codebase_bindings(requirement_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取代码库绑定失败: {e}")
    return {"codebases": cbs}




@router.post("/api/requirements/{requirement_id}/codebases")
async def add_codebase(requirement_id: str, req: CodebaseBindingReq, request: Request = None):
    await _require_requirement_access(request, requirement_id)
    import uuid
    if not req.git_url or not req.git_url.strip():
        raise HTTPException(status_code=400, detail="git 地址不能为空")
    rid = f"requirement_codebases:{uuid.uuid4().hex[:12]}"
    from datetime import datetime
    # requirement_id 归一化后入库（与 list_codebase_bindings 的 _norm_mid 同口径），
    # 响应体也返回归一化值，避免调用方拿裸 id 再查询又对不上。
    data = {
        "requirement_id": state.forge_db._norm_mid(requirement_id),
        "name": (req.name or "").strip() or req.git_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"),
        "git_url": req.git_url.strip(),
        "branch": (req.branch or "").strip(),
        "local_path": (req.local_path or "").strip(),
        "owner": (req.owner or "").strip(),
        "created_at": datetime.now().isoformat(),
    }
    try:
        await state.forge_db.add_codebase_binding(rid, data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"绑定代码库失败: {e}")
    # 代码库绑定变化 → 所有已执行阶段基于旧代码库生成，需重新运行并再次确认
    try:
        marked = await orchestrator.mark_all_stages_stale(requirement_id, "codebase")
        logger.info(f"代码库绑定新增（{rid}）：已标记 {marked} 个阶段 stale")
    except Exception as e:
        logger.warning(f"标记阶段 stale 失败（代码库绑定新增）：{e}")
    return {"success": True, "codebase": {"id": rid, **data}}




@router.delete("/api/requirements/{requirement_id}/codebases/{cb_id}")
async def delete_codebase(requirement_id: str, cb_id: str, request: Request = None):
    await _require_requirement_access(request, requirement_id)
    try:
        await state.forge_db.delete_codebase_binding(cb_id)
    except ValueError as e:
        # 绑定不存在 / 已解绑：404 比 500 更准确（DELETE 对不存在的 record 本会静默成功）
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"解绑代码库失败: {e}")
    # 代码库绑定变化 → 所有已执行阶段基于旧代码库生成，需重新运行并再次确认
    try:
        marked = await orchestrator.mark_all_stages_stale(requirement_id, "codebase", cb_id)
        logger.info(f"代码库解绑（{cb_id}）：已标记 {marked} 个阶段 stale")
    except Exception as e:
        logger.warning(f"标记阶段 stale 失败（代码库解绑）：{e}")
    return {"success": True}




@router.put("/api/requirements/{requirement_id}/codebases/{cb_id}")
async def update_codebase(requirement_id: str, cb_id: str, req: CodebaseBindingReq):
    """编辑已绑定的代码库（名称 / git 地址 / 分支 / 本地路径 / 负责人）。

    git_url 必填（与新增同口径）：把地址改空会让运行期代码库上下文失效，直接拒绝。
    绑定内容变化同样会触发 stale —— 已执行阶段是基于旧代码库生成的，需重新运行再确认。
    """
    await _require_requirement_access(request, requirement_id)
    git_url = (req.git_url or "").strip()
    if not git_url:
        raise HTTPException(status_code=400, detail="git_url 不能为空")
    data = {
        "name": (req.name or "").strip() or git_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"),
        "git_url": git_url,
        "branch": (req.branch or "").strip(),
        "local_path": (req.local_path or "").strip(),
        "owner": (req.owner or "").strip(),
    }
    try:
        await state.forge_db.update_codebase_binding(cb_id, data)
    except ValueError as e:
        # 绑定不存在 → 404（与 delete 同口径；「无字段可更新」也走这里）
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新代码库绑定失败: {e}")
    # 代码库绑定变化 → 所有已执行阶段基于旧代码库生成，需重新运行并再次确认
    try:
        marked = await orchestrator.mark_all_stages_stale(requirement_id, "codebase", cb_id)
        logger.info(f"代码库绑定更新（{cb_id}）：已标记 {marked} 个阶段 stale")
    except Exception as e:
        logger.warning(f"标记阶段 stale 失败（代码库绑定更新）：{e}")
    # requirement_id 归一化返回，避免调用方拿裸 id 再查询对不上（与 add 一致）
    return {
        "success": True,
        "codebase": {
            "id": cb_id,
            "requirement_id": state.forge_db._norm_mid(requirement_id),
            **data,
        },
    }


# ============ 需求管理 ============


@router.get("/api/requirements")
async def list_requirements(request: Request):
    """需求列表（协作可见性）：admin 看全部；成员仅看自己是协作人的需求。

    协作人为空的需求（如存量需求）= 没有成员可参与 → 仅 admin 可见，
    需由 admin 在编辑弹窗中把成员加为协作人后对方才能看到。
    """
    user = getattr(request.state, "user", None)
    reqs = await db.list_requirements()
    if not (user and user.get("role") == "admin"):
        uid = user.get("id") if user else None
        reqs = [r for r in reqs if uid and uid in _norm_collaborators(r)]
    return {"requirements": reqs}




@router.get("/api/requirements/summary")
async def requirements_summary(request: Request):
    """一次返回每个需求的阶段进度，供前端侧栏做状态标签 / 筛选（避免 N+1）。

    与列表一致按协作可见性过滤：成员只汇总自己可参与协作的需求。
    注意：本路由必须注册在 `/api/requirements/{requirement_id}` 之前——
    FastAPI 按注册顺序匹配，否则 "summary" 会被当作 requirement_id 捕获 → 404。
    """
    user = getattr(request.state, "user", None)
    is_admin = bool(user and user.get("role") == "admin")
    uid = user.get("id") if user else None
    requirements = await db.list_requirements()
    if not is_admin:
        requirements = [r for r in requirements if uid and uid in _norm_collaborators(r)]
    out = []
    for m in requirements:
        mid = m.get("id")
        # 需求级概览：聚合「全部系统」的阶段状态，而非只看 codebase=None 的共享记录。
        # 修复：带代码库运行/保存的阶段（research/plan/...）其状态记录在「具体 codebase_id」
        # 下，若只查共享记录（旧逻辑 list_states_for_system(mid, None)），这些阶段永远不可见，
        # 导致需求状态恒为「未开始」、进度胶囊恒为 0/6。现按 (stage, codebase) 复合键全量列举，
        # 再按 stage 维度聚合：某阶段在任一系统已确认/草稿即计入需求级进度。
        all_states = (await state.list_states(mid)) if mid else {}
        total = len(orchestrator.stage_order)
        per_stage: Dict[str, Dict[str, bool]] = {}
        for (_sid, _cb), rec in all_states.items():
            st = (rec or {}).get("status", "pending")
            agg = per_stage.setdefault(_sid, {"confirmed": False, "draft": False})
            if st == "confirmed":
                agg["confirmed"] = True
            elif st == "draft":
                agg["draft"] = True
        confirmed = sum(
            1 for s in orchestrator.stage_order
            if per_stage.get(s["id"], {}).get("confirmed")
        )
        # 存在「已执行但未确认」的草稿 = 有进行中工作（用于标签从「未开始」切到「进行中」）
        in_progress = any(
            per_stage.get(s["id"], {}).get("draft") for s in orchestrator.stage_order
        )
        last_agg = per_stage.get(orchestrator.stage_order[-1]["id"], {}) if total else {}
        last_status = (
            "confirmed" if last_agg.get("confirmed")
            else "draft" if last_agg.get("draft")
            else "pending"
        )
        out.append({
            "id": mid,
            "name": m.get("name"),
            "created_at": m.get("created_at"),
            "confirmed": confirmed,
            "total": total,
            "last_status": last_status,
            "in_progress": in_progress,
            "collaborators": list(m.get("collaborators") or []),
        })
    # 按创建时间倒序
    out.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return {"summaries": out}




@router.get("/api/requirements/{requirement_id}")
async def get_requirement(requirement_id: str, request: Request):
    """按 id 取单条需求（含正文 content）。

    P2-1：列表接口已不再返回正文（避免大负载），前端在「选中需求」时按需调用本端点回填正文，
    供编辑器 / 全屏查看使用。
    """
    user = getattr(request.state, "user", None)
    req = await db.get_requirement(requirement_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求不存在")
    # 协作可见性：成员仅能查看自己协作的需求
    if not (user and user.get("role") == "admin"):
        uid = user.get("id") if user else None
        if not (uid and uid in _norm_collaborators(req)):
            raise HTTPException(status_code=403, detail="无权访问该需求")
    return {"requirement": req}




class CreateRequirementReq(BaseModel):
    title: str
    content: str
    # 协作人员（users 表 record id 列表）；不传则为空列表
    collaborators: Optional[List[str]] = None




class UpdateRequirementReq(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    # 需求级「引用」列表（两种类型：本地文件路径 / 外部链接）；不传则不改动既有引用。
    # 引用标记同时内嵌于 content 正文（[文字](ref:<id>)），references 保存 id → 地址 映射。
    references: Optional[List[dict]] = None
    # 协作人员（users 表 record id 列表）；不传则不改动既有协作人。
    collaborators: Optional[List[str]] = None




@router.post("/api/requirements")
async def create_requirement(req: CreateRequirementReq, request: Request):
    import uuid
    mid = f"requirements:{uuid.uuid4().hex[:8]}"
    collabs = list(req.collaborators or [])
    # 创建者自动成为协作人：保证「自己的需求一定出现在自己的列表里」
    # （成员只看得见自己是协作人的需求，漏加会导致创建后即「消失」）
    user = getattr(request.state, "user", None)
    if user and user.get("id") and user["id"] not in collabs:
        collabs.append(user["id"])
    requirement = await db.create_requirement(mid, req.title, req.content, collaborators=collabs)
    return {"success": True, "requirement": requirement}




@router.put("/api/requirements/{requirement_id}")
async def update_requirement(requirement_id: str, req: UpdateRequirementReq, request: Request):
    """更新需求原文 / 标题（两者均可选）。返回更新后的完整记录。

    需求文档内容或标题发生变化 → 所有已执行阶段基于旧需求生成，需重新运行并再次确认。
    仅当确有字段被更新时才标记（前端通常同时传两者；空请求体不应误触发）。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    if req.title is None and req.content is None and req.references is None and req.collaborators is None:
        requirement = await db.get_requirement(requirement_id)
        if requirement is None:
            raise HTTPException(status_code=404, detail=f"需求不存在: {requirement_id}")
        return {"success": True, "requirement": requirement, "unchanged": True}
    # 取改名前的名称，用于判断是否触发文档文件联动重命名
    old_rec = await db.get_requirement(requirement_id)
    old_title = old_rec.get("name") if old_rec else None
    # 引用（references）/ 协作人员（collaborators）随需求正文一起持久化；引用标记内嵌于 content。
    requirement = await db.update_requirement(
        requirement_id, title=req.title, content=req.content,
        references=req.references, collaborators=req.collaborators)
    # 需求名称变更 → Markdown 文档文件名联动重命名（文件内容不变）
    if req.title is not None and old_title is not None and req.title != old_title:
        try:
            await rename_requirement_doc(requirement_id, req.title)
        except Exception as e:
            logger.warning(f"需求文档重命名失败（{requirement_id}）：{e}")
    # 需求文档变化（标题/正文）→ 所有已执行阶段基于旧需求生成，需重新运行并再次确认。
    # 仅改协作人/引用不影响阶段产出，不标记 stale。
    if req.title is not None or req.content is not None:
        try:
            marked = await orchestrator.mark_all_stages_stale(requirement_id, "requirement")
            logger.info(f"需求文档更新（{requirement_id}）：已标记 {marked} 个阶段 stale")
        except Exception as e:
            logger.warning(f"标记阶段 stale 失败（需求更新）：{e}")
    # URL 引用快照预取（服务端预取 + 快照缓存）：更新后后台并发抓取「尚无有效快照」
    # 的 url 引用，抓完逐条写回 references。不阻塞响应；失败留痕（status=failed），
    # 前端可见、可手动刷新，不自动重试（避免反复打一个坏地址）。
    try:
        _spawn_snapshot_prefetch(requirement_id, list(requirement.get("references") or []))
    except Exception as e:
        logger.warning(f"URL 快照预取调度失败（{requirement_id}）：{e}")
    return {"success": True, "requirement": requirement}


# 正在预取的需求集合（防重入：同一需求同一时刻最多一轮预取任务在跑）
_snapshot_prefetch_inflight: set = set()




def _spawn_snapshot_prefetch(requirement_id: str, references: list) -> None:
    """调度一轮后台快照预取（防重入）。"""
    if requirement_id in _snapshot_prefetch_inflight:
        return
    _snapshot_prefetch_inflight.add(requirement_id)

    async def _run():
        try:
            from ..url_snapshot import prefetch_missing_snapshots
            await prefetch_missing_snapshots(
                requirement_id, references, db.update_reference_snapshot)
        except Exception as e:
            logger.warning(f"URL 快照后台预取异常（{requirement_id}）：{e}")
        finally:
            _snapshot_prefetch_inflight.discard(requirement_id)

    asyncio.create_task(_run())




@router.post("/api/requirements/{requirement_id}/references/{ref_id}/refresh")
async def refresh_reference_snapshot(requirement_id: str, ref_id: str, request: Request):
    """手动刷新单条 url 引用的快照（服务端重新抓取并落库）。

    用于：预取失败后重试 / 页面内容已变化需要更新快照。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    rec = await db.get_requirement(requirement_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"需求不存在: {requirement_id}")
    ref = next((r for r in (rec.get("references") or [])
                if (r or {}).get("id") == ref_id), None)
    if ref is None:
        raise HTTPException(status_code=404, detail=f"引用不存在: {ref_id}")
    if ref.get("kind") != "url":
        raise HTTPException(status_code=400, detail="仅外部链接（url）引用支持快照刷新")
    from ..url_snapshot import fetch_snapshot
    snap = await fetch_snapshot(ref.get("url") or "")
    await db.update_reference_snapshot(requirement_id, ref_id, snap)
    return {"success": True, "reference_id": ref_id, "snapshot": snap}




@router.post("/api/requirements/{requirement_id}/doc")
async def upload_requirement_doc(requirement_id: str, request: Request, file: UploadFile = File(...)):
    """上传需求文档：转换为 Markdown 后落地为「<需求名称>.md」，覆盖写。

    - 文件内容（已是前端转换后的 Markdown）写入磁盘并同步回写需求 content；
    - 文件名按需求名称命名，重复上传直接覆盖同一文件；
    - 需求文档变化 → 所有已执行阶段标记为需重新运行并确认。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    data = await file.read()
    md_text = data.decode("utf-8", errors="replace")
    # 同步回写需求原文（看板展示与下游管道以 content 为准）
    await db.update_requirement(requirement_id, content=md_text)
    doc_name = await write_requirement_doc(requirement_id, md_text)
    try:
        marked = await orchestrator.mark_all_stages_stale(requirement_id, "requirement")
        logger.info(f"需求文档上传（{requirement_id}）：已标记 {marked} 个阶段 stale")
    except Exception as e:
        logger.warning(f"标记阶段 stale 失败（需求文档上传）：{e}")
    requirement = await db.get_requirement(requirement_id)
    if requirement and requirement.get("id") is not None and not isinstance(requirement["id"], str):
        requirement["id"] = str(requirement["id"])
    return {"success": True, "requirement": requirement, "doc_path": doc_name, "doc_name": doc_name}




@router.delete("/api/requirements/{requirement_id}")
async def delete_requirement(requirement_id: str, request: Request):
    """删除需求实体，并级联清掉它的全部需求级记录（阶段状态 / 代码库绑定 / 覆盖层 /
    评审配置 / 评审发现 / 评审范围确认 / 交互契约台账）。

    级联清理不可省：这些记录都以需求 id 为归属，需求实体一旦消失就再没有任何入口能
    命中它们，只能永久留在库里（历史缺口曾积下 77 条孤儿阶段状态）。
    清理是尽力而为——单表失败只告警，不阻断需求删除本身。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    mid = norm_mid(requirement_id)
    purged = {}
    try:
        await delete_requirement_doc(mid)
        purged = await state.purge_orphan_requirement_records(mid)
    except Exception as e:
        logger.warning(f"级联清理需求关联数据失败（{mid}，继续删主体）: {e}")
    try:
        await db.delete_requirement(mid)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除需求失败: {e}")
    return {"success": True, "id": mid, "purged": purged}


