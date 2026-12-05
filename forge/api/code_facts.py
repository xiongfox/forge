"""forge · 代码事实清单 API（P2-e）：读清单 / 重建 / 人工 pin。

为什么需要这层只读面：清单决定「下游能抄哪些引用」与「门禁判谁造假」，但它此前只存在于
提示词投影里——出了问题（该出现的文件没出现、某条行号明显过期）只能翻 stage_states 文件。
本模块把同一份数据按面板口径摊开，**判据一律复用 `CodeFactsService`**，不在 API 层重算：
在这里再写一遍 tier 归类或存在性判定，就会出现「面板说有、门禁说没有」的两套事实。

授权与 `/interaction-ledger` 同律：读与人工背书都要 `requirement_access`（pin 改的是本需求
的白名单，不是全局配置），不改流程结构所以无需 DAG 复算。
"""

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from .state import orchestrator, state
from .deps import _require_requirement_access
from ..facts import STATE_GONE, count_by_tier, live_facts
from ..facts.common import TIER_LABELS, TIER_ORDER, binding_short_name

logger = logging.getLogger(__name__)

router = APIRouter(tags=["code-facts"])

# snippet 只在面板里当「这行为什么被核中」的旁证，整段回传会让响应体随仓库行数膨胀
_SNIPPET_MAX = 160


class CodeFactPinReq(BaseModel):
    """人工背书一条事实的理由（会随条目落库，事后能回答「谁凭什么说它是真的」）。"""
    note: Optional[str] = None


def _disabled_payload() -> Dict[str, Any]:
    """机制关掉时的空视图——**不是** error：前端据此显示「未启用」，而不是「加载失败」。"""
    return {
        "enabled": False, "gate": False, "status": "disabled", "signature": "",
        "updated_at": "", "derive_error": "", "counts": {t: 0 for t in TIER_ORDER},
        "tier_labels": TIER_LABELS, "systems": [], "total": 0, "returned": 0,
        "offset": 0, "limit": 0, "facts": [], "ref_checks": [], "gaps": [],
        "build_sync": {},
    }


def _fact_row(f: Dict[str, Any]) -> Dict[str, Any]:
    row = {k: (f or {}).get(k) for k in
           ("id", "system", "path", "line", "symbol", "kind", "tier", "src",
            "state", "pinned", "pin_note", "first_seen", "seen_at")}
    snip = str((f or {}).get("snippet") or "")
    if snip:
        row["snippet"] = snip[:_SNIPPET_MAX]
    return row


@router.get("/api/requirements/{requirement_id}/code-facts")
async def get_code_facts_api(requirement_id: str,
                             codebase_id: Optional[str] = Query(None),
                             tier: Optional[str] = Query(None),
                             view: str = Query("live", pattern="^(live|gone|all)$"),
                             limit: int = Query(200, ge=1, le=1000),
                             offset: int = Query(0, ge=0),
                             request: Request = None):
    """读需求级代码事实清单（默认只给活条目）。

    `view=gone` 看**已失效**条目：它们不再投影、也不再给门禁当依据，但保留 ID 与失效时间，
    回答的是「这条引用曾经为真、什么时候被构建/重构弄没的」。
    `counts` 始终按**全量活条目**算，与分页无关——面板上的徽标不能因为翻页而变少。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.facts_enabled():
        return _disabled_payload()
    st = await orchestrator.get_code_facts_state(requirement_id) or {}
    all_facts = [f for f in (st.get("facts") or []) if f]
    live = [f for f in all_facts if (f or {}).get("state") != STATE_GONE]
    gone = [f for f in all_facts if (f or {}).get("state") == STATE_GONE]
    pool = {"live": live, "gone": gone, "all": all_facts}.get(view, live)
    if codebase_id:
        pool = [f for f in pool if str((f or {}).get("system") or "") == codebase_id]
    if tier:
        pool = [f for f in pool if str((f or {}).get("tier") or "") == tier]
    systems: List[Dict[str, Any]] = []
    try:
        for b in await orchestrator.ledger_bindings(requirement_id) or []:
            systems.append({"id": (b or {}).get("id") or "",
                            "name": binding_short_name(b) or "未命名",
                            "local": bool((b or {}).get("local_path"))})
    except Exception as e:   # 绑定读不到只影响「为什么没核」这句解释，不该让清单整体打不开
        logger.warning(f"代码事实清单读取绑定失败（req={requirement_id}）: {e}")
    page = pool[offset:offset + limit]
    return {
        "enabled": True,
        "gate": bool(orchestrator.facts_gate_enabled()),
        "status": st.get("status") or "pending",
        "signature": st.get("signature") or "",
        "updated_at": st.get("updated_at") or "",
        # 未物化时现算，别让首屏拿到一个空 counts 还以为清单真的空
        "counts": st.get("counts") or count_by_tier(live_facts(all_facts)),
        "tier_labels": TIER_LABELS,
        "systems": systems,
        "live_total": len(live), "gone_total": len(gone),
        "total": len(pool), "returned": len(page), "offset": offset, "limit": limit,
        "facts": [_fact_row(f) for f in page],
        # 引用判定的落库快照（P2-d 度量的数据源）：原样回传，不在这里折成比例
        "ref_checks": st.get("ref_checks") or [],
        "gaps": st.get("gaps") or [],
        "build_sync": st.get("build_sync") or {},
        "derive_error": st.get("derive_error") or "",
        "bound_systems": st.get("bound_systems") or len(systems),
    }


@router.post("/api/requirements/{requirement_id}/code-facts/rebuild")
async def rebuild_code_facts_api(requirement_id: str,
                                 codebase_id: Optional[str] = Query(None),
                                 request: Request = None):
    """强制重算清单（绕开「签名未变即短路」的幂等保护）。

    用在**仓库外部变了**的时候：切了分支、重新 clone、别人推了新提交——这些都不进签名，
    正常链路不会触发重算，于是清单里继续留着已经不存在的文件。`codebase_id` 给定时只重算
    该系统，其余系统条目原样保留（A 库重算不该把 B 库的事实标成失效）。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.facts_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用代码事实清单（config/sdlc.yaml → sdlc.policies.code_facts.enabled）")
    scope = [codebase_id] if codebase_id else None
    res = await orchestrator.derive_code_facts(requirement_id, force=True, scope=scope)
    if (res or {}).get("skipped"):
        raise HTTPException(status_code=400,
                            detail=f"清单重算未执行：{res['skipped']}")
    st = await orchestrator.get_code_facts_state(requirement_id) or {}
    return {"success": True, **(res or {}),
            "live": len(live_facts(st.get("facts") or [])),
            "counts": st.get("counts") or {}}


@router.post("/api/requirements/{requirement_id}/code-facts/{fact_id}/pin")
async def pin_code_fact_api(requirement_id: str, fact_id: str,
                            body: CodeFactPinReq = None, request: Request = None):
    """人工背书一条事实：后续重算不会把它判失效。

    只允许 pin **清单里已有**的条目（404 表示没有）。往清单里塞一条仓库里查不到的名字，
    等于给下游发一张「可以照抄的假引用」——那正是本机制要防的行为，所以这里不开这个口子。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.facts_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用代码事实清单（config/sdlc.yaml → sdlc.policies.code_facts.enabled）")
    res = await orchestrator.pin_code_fact(
        requirement_id, fact_id, note=(body.note if body else "") or "")
    if not res.get("ok"):
        raise HTTPException(status_code=404,
                            detail=f"清单里没有 {fact_id}（人工只能背书已核到的条目，"
                                   "补录请改来源产出后重跑调研）")
    return {"success": True, "fact": _fact_row(res.get("fact") or {})}


@router.delete("/api/requirements/{requirement_id}/code-facts/{fact_id}/pin")
async def unpin_code_fact_api(requirement_id: str, fact_id: str, request: Request = None):
    """撤掉人工背书：条目回到「由系统每轮重新核验」的状态（可能在下一轮被判失效）。"""
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.facts_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用代码事实清单（config/sdlc.yaml → sdlc.policies.code_facts.enabled）")
    res = await orchestrator.unpin_code_fact(requirement_id, fact_id)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=f"清单里没有 {fact_id}")
    return {"success": True, "fact": _fact_row(res.get("fact") or {})}
