"""forge · requirements API 路由（从 server.py 拆分，端点契约不变）"""
import json
import re
import asyncio
import uuid
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

from fastapi import (
    APIRouter, HTTPException, Query, UploadFile, File, Form, Request,
)
from pydantic import BaseModel

from .state import orchestrator, state, db
from .deps import (
    _require_requirement_access, _require_admin, _norm_collaborators,
)
from ..stage_config import (
    HUMAN_CONFIRMED_ITEMS_KEY,
)
from ..repo_state import cached_local_state
from ..ledger.evidence import invalidate_bindings as _invalidate_evidence_index
from ..stage_store import (
    norm_mid,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["requirements"])

REQUIREMENTS_DIR = Path(__file__).parent.parent.parent / "requirements"
REQUIREMENTS_DIR.mkdir(parents=True, exist_ok=True)

# ---- 需求文档上传约束 ----------------------------------------------------
# 文档解析在浏览器侧完成（webui/src/lib/docConvert.ts：docx/pdf → Markdown），
# 后端只接收「已转换为 Markdown 的纯文本」，无需服务端重量级解析依赖。
# 这里的职责只是挡住误传二进制 / 超大文件 / 空内容，避免 decode(errors="replace")
# 把乱码写进需求正文并落盘。
MAX_REQ_DOC_BYTES = 20 * 1024 * 1024
_REQ_DOC_READ_CHUNK = 64 * 1024
# 明确不应出现在 file 字段里的「原始二进制」格式：提醒调用方先转换再传
_BINARY_DOC_EXT = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".zip", ".rar", ".7z", ".exe", ".bin",
}


async def _read_requirement_markdown(file: UploadFile) -> str:
    """读取「已转换为 Markdown 的需求文档」，做大小 / 类型 / 编码 / 空内容校验。"""
    name = str(file.filename or "")
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext in _BINARY_DOC_EXT:
        raise HTTPException(
            status_code=400,
            detail="请先由前端把文档转换为 Markdown 再上传，后端不接收原始二进制文档",
        )
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_REQ_DOC_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_REQ_DOC_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"需求文档超出 {MAX_REQ_DOC_BYTES // (1024 * 1024)}MB 上限，请拆分后再上传",
            )
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data.strip():
        raise HTTPException(status_code=400, detail="需求文档内容为空")
    if b"\x00" in data:
        raise HTTPException(status_code=400, detail="需求文档含二进制内容，请先转换为 Markdown 文本")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="需求文档不是有效的 UTF-8 文本，请重新转换")
    if not text.strip():
        raise HTTPException(status_code=400, detail="需求文档内容为空")
    return text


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


# 前端由 webui/（React SPA）提供，构建产物由 server.py 的 SPA_DIR 同源托管。




class CodebaseBindingReq(BaseModel):
    name: Optional[str] = None
    git_url: str
    branch: Optional[str] = None
    local_path: Optional[str] = None
    # 系统负责人（协作人 user id 或展示名）；团队协作场景下每个代码库有各自负责人，
    # 前端胶囊系统条据此展示负责人头像、并作为 stale 通知的归属。缺省为空（未指定）。
    owner: Optional[str] = None
    # ---- 构建环境约定（P1，选填；留空走零配置自动探测）----
    # setup：隔离副本内、构建开始前执行的依赖准备命令（如 `npm ci --prefer-offline`）
    setup: Optional[str] = None
    # verify：编译/构建验证命令覆盖（如 `./mvnw -q -DskipTests compile`）
    verify: Optional[str] = None
    # needs：验证前预检的必需工具链（逗号/空白分隔，如 `mvn, node`；也可传数组）
    needs: Optional[Any] = None


def _env_contract(req: CodebaseBindingReq) -> Dict[str, str]:
    """归一化代码库绑定的「构建环境约定」三字段（空串 = 未配置）。

    这些字段会作为 shell 命令在隔离副本中执行（与零配置探测出的命令同一信任级别：
    信任绑定它的需求管理员）。限制长度避免把整段脚本塞进绑定；去除首尾空白。
    """
    limit = 1000
    out: Dict[str, str] = {}
    needs = req.needs
    if isinstance(needs, (list, tuple)):
        needs = ", ".join(str(x).strip() for x in needs if str(x).strip())
    for key, val in (("setup", req.setup), ("verify", req.verify), ("needs", needs)):
        s = (val if isinstance(val, str) else "").strip()
        if len(s) > limit:
            raise HTTPException(status_code=400, detail=f"代码库环境约定 {key} 过长（>{limit} 字符）")
        out[key] = s
    return out




@router.get("/api/requirements/{requirement_id}/codebases")
async def list_codebases(requirement_id: str):
    """需求绑定的代码库（附本地实况）。

    `local_state` 是**算出来的**不是存的：路径在不在、是不是 git 仓、检出分支是否等于绑定分支。
    上一版前端把「local_path 非空」渲染成绿色「本地就绪」，于是绑着 `yas-master_yeshang`、
    工作区停在 `yas-master_jpy` 时界面照样一片绿——台账拿错分支核验，从头到尾没有痕迹。
    """
    try:
        cbs = await state.forge_db.list_codebase_bindings(requirement_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取代码库绑定失败: {e}")
    for cb in cbs:
        try:
            cb["local_state"] = cached_local_state(cb.get("local_path") or "", cb.get("branch") or "")
        except Exception as ex:   # 实况只做提示，算不出来不能连绑定都打不开
            logger.warning(f"计算代码库本地实况失败（{cb.get('id')}）：{ex}")
    return {"codebases": cbs}


@router.get("/api/requirements/{requirement_id}/codebases/env-preview")
async def preview_codebase_env(
    requirement_id: str,
    local_path: str = "",
    verify: str = "",
    needs: str = "",
    request: Request = None,
):
    """构建环境约定的即时预览（绑定编辑表单用）：自动识别工程类型 / 验证命令 / 缺哪些工具。

    只读探测、不执行命令。让「留空会发生什么」在表单里直接可见，而不是靠一段说明文字猜。
    """
    await _require_requirement_access(request, requirement_id)
    from ..runners.runners_verify import preview_build_environment
    return preview_build_environment(local_path=local_path, verify=verify, needs=needs)


def _drop_evidence_index() -> None:
    """绑定增删改后让证据索引（进程级「仓库里有哪些文件」缓存）失效。

    不失效的后果：换绑到另一个目录 / 解绑后重跑 research，核验还在用旧目录的文件清单，
    真实存在的引用会被判成「臆造路径」。只清缓存、不做别的——清缓存失败不该让绑定接口 500。
    """
    try:
        _invalidate_evidence_index(None)
    except Exception as e:
        logger.warning(f"证据索引失效失败（不影响绑定变更）：{e}")


@router.post("/api/requirements/{requirement_id}/codebases")
async def add_codebase(requirement_id: str, req: CodebaseBindingReq, request: Request = None):
    await _require_requirement_access(request, requirement_id)
    import uuid
    if not req.git_url or not req.git_url.strip():
        raise HTTPException(status_code=400, detail="git 地址不能为空")
    rid = f"requirement_codebases:{uuid.uuid4().hex[:12]}"
    # requirement_id 归一化后入库（与 list_codebase_bindings 的 _norm_mid 同口径），
    # 响应体也返回归一化值，避免调用方拿裸 id 再查询又对不上。
    env = _env_contract(req)
    data = {
        "requirement_id": state.forge_db._norm_mid(requirement_id),
        "name": (req.name or "").strip() or req.git_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"),
        "git_url": req.git_url.strip(),
        "branch": (req.branch or "").strip(),
        "local_path": (req.local_path or "").strip(),
        "owner": (req.owner or "").strip(),
        **env,
        "created_at": datetime.now().isoformat(),
    }
    try:
        await state.forge_db.add_codebase_binding(rid, data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"绑定代码库失败: {e}")
    # 代码库绑定变化 → 所有已执行阶段基于旧代码库生成，需重新运行并再次确认
    _drop_evidence_index()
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
    _drop_evidence_index()
    try:
        marked = await orchestrator.mark_all_stages_stale(requirement_id, "codebase", cb_id)
        logger.info(f"代码库解绑（{cb_id}）：已标记 {marked} 个阶段 stale")
    except Exception as e:
        logger.warning(f"标记阶段 stale 失败（代码库解绑）：{e}")
    return {"success": True}




def _same_codebase_id(a: Any, b: Any) -> bool:
    """比较绑定 id（容忍裸 id 与带 requirement_codebases: 前缀两种写法）。"""
    sa, sb = str(a or "").strip(), str(b or "").strip()
    if not sa or not sb:
        return False
    return sa == sb or sa.split(":")[-1] == sb.split(":")[-1]


@router.put("/api/requirements/{requirement_id}/codebases/{cb_id}")
async def update_codebase(requirement_id: str, cb_id: str, req: CodebaseBindingReq, request: Request = None):
    """编辑已绑定的代码库（名称 / git 地址 / 分支 / 本地路径 / 负责人 / 构建环境约定）。

    git_url 必填（与新增同口径）：把地址改空会让运行期代码库上下文失效，直接拒绝。
    stale 只由「绑定内容变化」（名称 / git 地址 / 分支 / 本地路径 / 负责人）触发——
    只改构建环境约定（setup / verify / needs）不影响已生成的研究/方案/设计产出，
    不该让它们全部作废（2026-12-19 修复：此前无条件标 stale，改一条验证命令就
    把全部已确认阶段打回待重跑）。
    """
    await _require_requirement_access(request, requirement_id)
    git_url = (req.git_url or "").strip()
    if not git_url:
        raise HTTPException(status_code=400, detail="git_url 不能为空")
    env = _env_contract(req)
    data = {
        "name": (req.name or "").strip() or git_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"),
        "git_url": git_url,
        "branch": (req.branch or "").strip(),
        "local_path": (req.local_path or "").strip(),
        "owner": (req.owner or "").strip(),
        **env,
    }
    # 先读旧绑定判断「内容字段」是否变化（读不到时保守按变化处理，维持旧行为）
    existing = None
    try:
        for b in await state.forge_db.list_codebase_bindings(requirement_id):
            if isinstance(b, dict) and _same_codebase_id(b.get("id"), cb_id):
                existing = b
                break
    except Exception as e:
        logger.warning(f"读取旧代码库绑定失败（{cb_id}），按有变更处理：{e}")
    content_changed = existing is None or any(
        str(existing.get(k) or "").strip() != str(data.get(k) or "").strip()
        for k in ("name", "git_url", "branch", "local_path", "owner")
    )
    try:
        await state.forge_db.update_codebase_binding(cb_id, data)
    except ValueError as e:
        # 绑定不存在 → 404（与 delete 同口径；「无字段可更新」也走这里）
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新代码库绑定失败: {e}")
    if content_changed:
        # 代码库绑定内容变化 → 所有已执行阶段基于旧代码库生成，需重新运行并再次确认
        _drop_evidence_index()
        try:
            marked = await orchestrator.mark_all_stages_stale(requirement_id, "codebase", cb_id)
            logger.info(f"代码库绑定更新（{cb_id}）：已标记 {marked} 个阶段 stale")
        except Exception as e:
            logger.warning(f"标记阶段 stale 失败（代码库绑定更新）：{e}")
    else:
        logger.info(f"代码库绑定更新（{cb_id}）：仅构建环境约定变更，不标记阶段 stale")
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
    # 归档需求默认不进列表（软删语义）；通过回收站查看 / 恢复。
    reqs = [r for r in reqs if (r or {}).get("status") != "archived"]
    if not (user and user.get("role") == "admin"):
        uid = user.get("id") if user else None
        reqs = [r for r in reqs if uid and uid in _norm_collaborators(r)]
    return {"requirements": reqs}




@router.get("/api/requirements/archived")
async def list_archived_requirements(request: Request):
    """回收站：列出被软删（status=archived）的需求，供前端恢复。

    与列表口径一致按协作可见性过滤：归档不改协作人，谁能看到原需求谁就能恢复。
    路由必须注册在 `/api/requirements/{requirement_id}` 之前——否则 "archived"
    会被当作 requirement_id 捕获 → 404。
    """
    user = getattr(request.state, "user", None)
    reqs = await db.list_archived_requirements()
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
    # 归档需求不进进度汇总（与列表口径一致）
    requirements = [r for r in requirements if (r or {}).get("status") != "archived"]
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
        # 需求级有效管道：只统计该需求实际生效的阶段（顺序 / 停用 / 自定义阶段均由
        # effective_pipeline 决定）。未定制需求 = catalog 原 6 阶段，行为不变。
        try:
            eff = await orchestrator.effective_pipeline(mid)
            eff_order = list(eff["order"])
            # 管道定义摘要：供侧栏需求卡片常显「这个需求走什么流程」（顺序 / 自定义 / 停用）
            pipeline_digest = {
                "total": len(eff_order),
                "custom_count": len(eff["custom"]),
                "disabled_count": len(eff["disabled"]),
                "labels": [
                    str((eff["stages"].get(sid) or {}).get("label")
                        or (eff["stages"].get(sid) or {}).get("name") or sid)
                    for sid in eff_order
                ],
            }
        except Exception as e:
            logger.warning(f"需求 {mid} 有效管道解析失败（回落 catalog）: {e}")
            eff_order = [s["id"] for s in orchestrator.stage_order]
            pipeline_digest = {
                "total": len(eff_order),
                "custom_count": 0,
                "disabled_count": 0,
                "labels": [str(s.get("label") or s.get("name") or s["id"])
                           for s in orchestrator.stage_order],
            }
        total = len(eff_order)
        per_stage: Dict[str, Dict[str, bool]] = {}
        for (_sid, _cb), rec in all_states.items():
            st = (rec or {}).get("status", "pending")
            agg = per_stage.setdefault(_sid, {"confirmed": False, "draft": False})
            if st == "confirmed":
                agg["confirmed"] = True
            elif st == "draft":
                agg["draft"] = True
        confirmed = sum(
            1 for sid in eff_order
            if per_stage.get(sid, {}).get("confirmed")
        )
        # 存在「已执行但未确认」的草稿 = 有进行中工作（用于标签从「未开始」切到「进行中」）
        in_progress = any(
            per_stage.get(sid, {}).get("draft") for sid in eff_order
        )
        last_agg = per_stage.get(eff_order[-1], {}) if total else {}
        last_status = (
            "confirmed" if last_agg.get("confirmed")
            else "draft" if last_agg.get("draft")
            else "pending"
        )
        # 「待我处理」聚合（跨系统取并集，供首页工作台 / 侧栏卡点提示）：
        # - stale_count：任一系统标 stale 的生效阶段数（上游变更 / 需求文档变更 → 需重跑）
        # - pending_count：尚未确认阶段里待确认事项总数。已确认阶段不再计入——那些事项
        #   已经处理过，重复统计只会让「待我处理」永远清零不了。
        # - pending_stage：首个有待确认事项的阶段 id，点进去直接定位到卡点
        # 成本：只对待确认事项做正则解析（orchestrator.extract_pending_items），
        # 每阶段最多解析一份产出（多系统取条数最多者），不额外查库。
        pending_count = 0
        stale_count = 0
        pending_stage = None
        for sid in eff_order:
            recs = [rec for (s, _cb), rec in all_states.items() if s == sid and rec]
            if not recs:
                continue
            if any(r.get("stale") for r in recs):
                stale_count += 1
            if per_stage.get(sid, {}).get("confirmed"):
                continue
            stage_pending = 0
            for r in recs:
                content = r.get("draft_content") or r.get("confirmed_content") or ""
                if not content:
                    continue
                try:
                    # 与门禁同一判据：只认人工确认痕（模型自勾选同样计入待我处理）
                    stage_pending = max(stage_pending, len(orchestrator.derive_pending_items(
                        content, r.get(HUMAN_CONFIRMED_ITEMS_KEY))))
                except Exception as _pending_err:
                    # 抽取失败会让待确认计数偏低（门禁口径失真），不能无声跳过。
                    logger.debug("[diag] 统计待确认项时抽取失败（记为 0）: %r", _pending_err)
                    continue
            if stage_pending:
                pending_count += stage_pending
                if pending_stage is None:
                    pending_stage = sid
        out.append({
            "id": mid,
            "name": m.get("name"),
            "created_at": m.get("created_at"),
            "confirmed": confirmed,
            "total": total,
            "last_status": last_status,
            "in_progress": in_progress,
            "collaborators": list(m.get("collaborators") or []),
            "pipeline": pipeline_digest,
            # 「待我处理」三件套：待确认项数 / 需重跑阶段数 / 首个卡点阶段
            "pending_count": pending_count,
            "stale_count": stale_count,
            "pending_stage": pending_stage,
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
    # 负责人（users 表 record id）；不传则留空
    owner: Optional[str] = None
    # 优先级：low / normal / high / urgent；不传默认 normal
    priority: Optional[str] = None
    # 截止时间（ISO 8601 日期）；不传则无截止
    due: Optional[str] = None


class UpdateRequirementReq(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    # 需求级「引用」列表（两种类型：本地文件路径 / 外部链接）；不传则不改动既有引用。
    # 引用标记同时内嵌于 content 正文（[文字](ref:<id>)），references 保存 id → 地址 映射。
    references: Optional[List[dict]] = None
    # 协作人员（users 表 record id 列表）；不传则不改动既有协作人。
    collaborators: Optional[List[str]] = None
    # 生命周期字段（均可选，仅更新传入字段）：
    owner: Optional[str] = None
    priority: Optional[str] = None
    due: Optional[str] = None
    # 状态：open / closed / archived；不传不改动
    status: Optional[str] = None
    # 关闭/归档原因（status 为 closed/archived 时建议填写）
    closed_reason: Optional[str] = None




# ---------------------------------------------------------------------------
# 创建需求时播种管理员阶段模板（仅新需求；仅写入与 sdlc 默认不同的内容字段）
# ---------------------------------------------------------------------------
def _catalog_prompt_dict(stage: dict) -> Dict[str, str]:
    """把某内置阶段的默认提示词展开为 {key: prompt} 字典（用于与模板逐项比对）。"""
    if stage.get("kind") == "multi_doc":
        return {ph["role"]: ph.get("prompt", "") for ph in stage.get("phases", [])}
    return {"main": stage.get("prompt", "")}


def _default_exec_mode(stage: dict) -> str:
    """与 prompts_service.effective_mode 同一口径的阶段默认执行模式（播种比对用）。"""
    return stage.get("execution_mode") or (
        "shell" if stage.get("kind") == "claude_code" else "self")


def _diff_template_vs_catalog(stage: dict, tpl: dict) -> Dict[str, Any]:
    """比较阶段模板与 sdlc 默认，返回仅含差异的字段（内容 + 执行配置）。

    只写「与默认不同」的字段——管理员从没改过的阶段不会凭空生成覆盖记录，
    避免「所有新需求都被标记为已定制」的副作用。执行配置字段（roles / 执行器 /
    模型）模板值为空 = 未设置，不播种。
    """
    patch: Dict[str, Any] = {}
    cat_prompts = _catalog_prompt_dict(stage)
    tpl_prompts = tpl.get("prompts") or {}
    if isinstance(tpl_prompts, dict):
        diff_prompts = {}
        for k, v in cat_prompts.items():
            # 模板未指定该 key（缺省）→ 用默认，不写入覆盖；仅当模板显式给出且不同于默认时才播种
            if k in tpl_prompts and tpl_prompts[k] != v:
                diff_prompts[k] = tpl_prompts[k]
        if diff_prompts:
            patch["prompts"] = diff_prompts
    cat_acc = list(stage.get("acceptance", []) or [])
    tpl_acc = tpl.get("acceptance")
    if tpl_acc is not None and list(tpl_acc) != cat_acc:
        patch["acceptance"] = list(tpl_acc)
    cat_skills = list(stage.get("skills", []) or [])
    tpl_skills = tpl.get("skills")
    if tpl_skills is not None and list(tpl_skills) != cat_skills:
        patch["skills"] = list(tpl_skills)
    # ---- 执行角色（与执行配置正交；空模板值 = 未设置，不播种）----
    # 与 catalog 默认比对，差异经 pipeline_service 合并进生效阶段定义。
    tpl_roles = tpl.get("roles")
    if isinstance(tpl_roles, (list, tuple)):
        roles = [str(r).strip() for r in tpl_roles if str(r).strip()]
        if roles and roles != list(stage.get("roles") or []):
            patch["roles"] = roles
    # ---- 子阶段角色绑定（multi_doc；与 catalog phases 声明比对，仅差异播种）----
    # key = 子阶段 role（提示词键锚点，播种不改键），value = 新角色 id；
    # 生效时写进 phases[].agent（换人设不换任务），与阶段默认相同的绑定不播种。
    tpl_phase_roles = tpl.get("phase_roles")
    if isinstance(tpl_phase_roles, dict) and stage.get("phases"):
        cat_phase_roles = {str(ph.get("role") or "").strip(): str(ph.get("agent")
                           or ph.get("role") or "").strip()
                           for ph in stage["phases"] if str(ph.get("role") or "").strip()}
        diff_phase = {}
        for k, v in tpl_phase_roles.items():
            key = str(k).strip()
            val = str(v).strip()
            if key and val and cat_phase_roles.get(key) != val:
                diff_phase[key] = val
        if diff_phase:
            patch["phase_roles"] = diff_phase
    # ---- 执行配置：执行器 / 模型（与阶段定义字段比对，口径同 effective_llm / effective_mode）----
    for f, cat_default in (
        ("execution_mode", _default_exec_mode(stage)),
        ("shell_cli", stage.get("shell_cli") or ""),
        ("provider", stage.get("provider") or ""),
        ("model", stage.get("model") or ""),
    ):
        v = (tpl.get(f) or "").strip() if isinstance(tpl.get(f), str) else tpl.get(f)
        if v and str(v) != str(cat_default):
            patch[f] = str(v)
    # ---- 反思验收方案：与阶段 acceptance_llm 声明比对，差异写入需求覆盖层 reviewer_*
    # 字段名与 effective_reviewer 消费的需求覆盖键一致，播种后即被反思环节读取。
    al = stage.get("acceptance_llm") or {}
    al = al if isinstance(al, dict) else {}
    for field, al_key in (
        ("reviewer_execution_mode", "execution_mode"),
        ("reviewer_shell_cli", "shell_cli"),
        ("reviewer_provider", "provider"),
        ("reviewer_model", "model"),
    ):
        v = (tpl.get(field) or "").strip() if isinstance(tpl.get(field), str) else tpl.get(field)
        if v and str(v) != str(al.get(al_key) or ""):
            patch[field] = str(v)
    return patch


async def _seed_stage_templates(requirement_id: str) -> None:
    """把管理员阶段模板播种到新需求的覆盖层。

    语义：管理员维护的模板只作为「新需求模板」——新建需求时套用；已存在需求不受影响
    （本函数只在创建需求路径调用一次）。之后管理员再改模板，已创建需求的快照不变。
    播种失败不影响需求创建本身（仅记 warning）。
    """
    try:
        templates = await db.list_stage_templates()
    except Exception as e:
        logger.warning("读取阶段模板失败（跳过播种）：%s", e)
        return
    if not templates:
        return
    by_stage = {t.get("stage_id"): t for t in templates}
    for sid, stage in orchestrator.stages.items():
        tpl = by_stage.get(sid)
        if not tpl:
            continue
        patch = _diff_template_vs_catalog(stage, tpl)
        if not patch:
            continue
        try:
            await db.save_stage_override(requirement_id, sid, patch)
        except Exception as e:
            logger.warning("播种阶段模板失败（%s/%s，跳过该项）：%s", requirement_id, sid, e)


async def _sanitize_collaborators(ids: Optional[List[str]]) -> Optional[List[str]]:
    """写入前规范化协作人 id：只保留仍存在的 users 记录 id。

    历史数据里存在两类「幽灵协作人」：账号被删后残留的 id、以及早期写入的裸用户名
    （如 "admin"）。它们在协作人多选框里没有对应按钮，用户既看不见也删不掉，
    还会一直占用协作可见性判定。写入时统一处理：
    - `users:xxx` 且账号仍在 → 保留；
    - 裸用户名 → 按 username 回查真实 record id（自愈历史脏数据）；
    - 查不到 / 账号已删除 → 丢弃；
    - 去重并保持顺序。
    None 表示「本次不更新协作人」，原样返回；用户列表不可用时降级为原样写入，
    避免因 DB 替身或瞬时故障阻断创建 / 保存。
    """
    if ids is None:
        return None
    list_users = getattr(db, "list_users", None)
    if not callable(list_users):
        return list(ids)
    try:
        valid = {str(u.get("id")) for u in await list_users() if u.get("id")}
    except Exception as e:
        logger.warning("协作人校验跳过（用户列表不可用）：%s", e)
        return list(ids)
    out: List[str] = []
    for raw in ids:
        s = str(raw).strip()
        if not s:
            continue
        rid = s if s.startswith("users:") else f"users:{s}"
        candidate = rid if rid in valid else ""
        if not candidate and not s.startswith("users:"):
            getter = getattr(db, "get_user_by_username", None)
            found = None
            if callable(getter):
                try:
                    found = await getter(s)
                except Exception:
                    found = None
            candidate = str(found.get("id")) if found and found.get("id") else ""
        if not candidate:
            logger.warning("忽略无效协作人 id：%s", s)
            continue
        if candidate not in out:
            out.append(candidate)
    return out


async def _create_requirement_core(
    request: Request, title: str, content: str,
    collaborators: Optional[List[str]] = None,
    doc_md: Optional[str] = None,
    owner: Optional[str] = None,
    priority: Optional[str] = None,
    due: Optional[str] = None,
) -> Dict[str, Any]:
    """创建需求主记录 + 播种阶段模板；doc_md 非空时同步落盘为 Markdown 文档。

    「一步式上传创建」的关键：落盘失败时回滚刚建好的主记录，绝不留下
    「需求已创建、文档却没落盘」的半截状态（旧两步式提交的真实缺陷）。
    """
    mid = f"requirements:{uuid.uuid4().hex[:8]}"
    collabs = list(await _sanitize_collaborators(collaborators) or [])
    # 创建者自动成为协作人：保证「自己的需求一定出现在自己的列表里」
    # （成员只看得见自己是协作人的需求，漏加会导致创建后即「消失」）
    user = getattr(request.state, "user", None)
    uid = str(user.get("id")) if user and user.get("id") else ""
    if uid and not uid.startswith("users:"):
        uid = f"users:{uid}"
    if uid and uid not in collabs:
        collabs.append(uid)
    requirement = await db.create_requirement(
        mid, title, content, collaborators=collabs,
        owner=owner, priority=priority, due=due,
    )
    doc_name: Optional[str] = None
    if doc_md is not None:
        try:
            doc_name = await write_requirement_doc(mid, doc_md)
        except Exception as e:
            logger.warning("需求文档落盘失败，回滚新建需求（%s）：%s", mid, e)
            try:
                await db.delete_requirement(mid)
            except Exception as de:
                logger.warning("回滚需求主记录失败（%s）：%s", mid, de)
            raise HTTPException(status_code=500, detail=f"需求文档写入失败，已回滚创建：{e}")
        requirement["doc_path"] = doc_name
        requirement["doc_name"] = doc_name
    # 播种管理员阶段模板到新需求（仅新需求；已存在需求不受影响）
    try:
        await _seed_stage_templates(mid)
    except Exception as e:
        logger.warning("播种阶段模板失败（不影响创建，%s）：%s", mid, e)
    return requirement


@router.post("/api/requirements")
async def create_requirement(req: CreateRequirementReq, request: Request):
    """粘贴 / 纯文本方式新建需求（不带文档文件）。"""
    requirement = await _create_requirement_core(
        request, req.title, req.content, req.collaborators,
        owner=req.owner, priority=req.priority, due=req.due)
    return {"success": True, "requirement": requirement}


@router.post("/api/requirements/from-doc")
async def create_requirement_from_doc(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(""),
    collaborators: str = Form("[]"),
    source_name: str = Form(""),
):
    """一步式「上传文档 → 新建需求」：创建主记录 + 播种模板 + 落盘 Markdown 一次完成。

    multipart 字段：
    - `file`：前端已转换为 Markdown 的纯文本（docx / pdf 的转换在浏览器侧完成）；
    - `title`：需求标题，留空时用 source_name / file.filename 去扩展名兜底；
    - `collaborators`：JSON 字符串数组（multipart 无法直接传数组）；
    - `source_name`：用户选择的原始文件名（如 `PRD.docx`），仅用于标题兜底与日志。

    静态路径 + POST 方法，不与 GET /api/requirements/{requirement_id} 冲突。
    """
    md_text = await _read_requirement_markdown(file)
    t = (title or "").strip()
    if not t:
        base = (source_name or file.filename or "需求文档")
        t = re.sub(r"\.[^.]+$", "", Path(base).name).strip() or "需求文档"
    try:
        collabs = json.loads(collaborators or "[]")
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="协作人员格式非法：应为 JSON 字符串数组")
    if not isinstance(collabs, list) or not all(isinstance(x, str) for x in collabs):
        raise HTTPException(status_code=400, detail="协作人员须为字符串数组")
    requirement = await _create_requirement_core(
        request, t, md_text, collabs, doc_md=md_text)
    return {
        "success": True, "requirement": requirement,
        "doc_path": requirement.get("doc_path"),
        "doc_name": requirement.get("doc_name"),
    }




@router.put("/api/requirements/{requirement_id}")
async def update_requirement(requirement_id: str, req: UpdateRequirementReq, request: Request):
    """更新需求原文 / 标题（两者均可选）。返回更新后的完整记录。

    需求文档内容或标题发生变化 → 所有已执行阶段基于旧需求生成，需重新运行并再次确认。
    仅当确有字段被更新时才标记（前端通常同时传两者；空请求体不应误触发）。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    if (req.title is None and req.content is None and req.references is None
            and req.collaborators is None and req.owner is None and req.priority is None
            and req.due is None and req.status is None and req.closed_reason is None):
        requirement = await db.get_requirement(requirement_id)
        if requirement is None:
            raise HTTPException(status_code=404, detail=f"需求不存在: {requirement_id}")
        return {"success": True, "requirement": requirement, "unchanged": True}
    # 取改名前的名称，用于判断是否触发文档文件联动重命名
    old_rec = await db.get_requirement(requirement_id)
    old_title = old_rec.get("name") if old_rec else None
    # 引用（references）/ 协作人员（collaborators）随需求正文一起持久化；引用标记内嵌于 content。
    # 协作人先过规范化：空数组必须原样落库（用户移除全部协作人），无效 / 残留 id 顺带清掉，
    # 避免它们成为前端选不中、也删不掉的「幽灵协作人」。
    collabs = await _sanitize_collaborators(req.collaborators)
    requirement = await db.update_requirement(
        requirement_id, title=req.title, content=req.content,
        references=req.references, collaborators=collabs,
        owner=req.owner, priority=req.priority, due=req.due,
        status=req.status, closed_reason=req.closed_reason)
    # 需求名称变更 → Markdown 文档文件名联动重命名（文件内容不变）
    if req.title is not None and old_title is not None and req.title != old_title:
        try:
            await rename_requirement_doc(requirement_id, req.title)
        except Exception as e:
            logger.warning(f"需求文档重命名失败（{requirement_id}）：{e}")
    # 正文变化 → 同步重写「已存在」的 Markdown 文档：文件是需求原文的镜像。
    # 仅当该需求本来就有文档时才写，避免纯粘贴创建的需求凭空多出文件、进而
    # 误触发侧栏「✨ AI 上下文就绪」徽标（由 doc_path / doc_name 派生）。
    # 顺序上排在重命名之后，write_requirement_doc 会按新标题算出同一个文件名。
    if req.content is not None and old_rec and old_rec.get("doc_path"):
        try:
            await write_requirement_doc(requirement_id, req.content)
        except Exception as e:
            logger.warning(f"同步需求文档文件失败（{requirement_id}）：{e}")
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
    # 旧实现一次性 read() + decode(errors="replace")：超大文件无上限、二进制会被
    # 替换成乱码写进正文并落盘。统一走校验层（大小 / 二进制 / 编码 / 空内容）。
    md_text = await _read_requirement_markdown(file)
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
async def delete_requirement(requirement_id: str, request: Request,
                             reason: Optional[str] = Query(None),
                             permanent: bool = Query(False)):
    """删除需求。默认**软删**（status=archived），保留全部关联数据，可在回收站恢复。

    - `permanent=true`（仅 admin）才走物理删除 + 级联清空阶段状态 / 代码库绑定 / 台账等。
      软删不触发任何级联清理，阶段产出与确认记录原样保留，恢复即回到原状。
    - `reason`：软删的归档原因，落入 closed_reason，供回收站展示。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    mid = norm_mid(requirement_id)
    if not permanent:
        try:
            archived = await db.archive_requirement(mid, reason=reason)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"归档需求失败: {e}")
        return {"success": True, "id": mid, "archived": True,
                "status": archived.get("status"), "closed_reason": archived.get("closed_reason")}
    # 物理删除：仅 admin 可执行
    _require_admin(request)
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
    # 自定义阶段定义已随级联清理删除，同步刷新实例缓存，避免 get_stage 命中残留定义
    try:
        await orchestrator.refresh_custom_stages()
    except Exception as e:
        logger.warning(f"刷新自定义阶段缓存失败（{mid}）: {e}")
    return {"success": True, "id": mid, "archived": False, "purged": purged}


@router.post("/api/requirements/{requirement_id}/restore")
async def restore_requirement(requirement_id: str, request: Request):
    """从回收站恢复被软删（status=archived）的需求，回到 open 状态。

    关联数据（阶段状态 / 台账 / 代码库绑定）在软删时未被触碰，恢复即原样可见。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    mid = norm_mid(requirement_id)
    try:
        restored = await db.update_requirement(mid, status="open")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"恢复需求失败: {e}")
    return {"success": True, "id": mid, "restored": True,
            "status": restored.get("status")}


