"""forge · ledger API 路由（从 server.py 拆分，端点契约不变）"""
import logging
from typing import Optional, List, Dict, Any
from datetime import datetime

from fastapi import (
    APIRouter, HTTPException, Query, Request,
)
from pydantic import BaseModel

from .state import orchestrator
from .deps import (
    _require_requirement_access,
)
from ..stage_config import (
    LEDGER_STAGE_ID,
)
from ..ledger import (
    PHASE_PROVISIONAL,
    _ADMISSION_LABEL,
    binding_display_name,
    ledger_auto_ingest_allowed, ledger_pending_cards, ledger_confirmed_cards,
    decorate_entry, suspect_duplicates, system_pair_coverage, summarize_verdicts,
    unregistered_interactions,
)
from ..ledger.lint import lint as ledger_lint
from ..ledger.discover import item_key as discover_item_key
from ..repo_state import unreliable_bindings
from ..ledger.chain import summarize_chains

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ledger"])

@router.get("/api/requirements/{requirement_id}/interaction-ledger/regression")
async def get_contract_regression(requirement_id: str,
                                  codebase_id: Optional[str] = Query(None),
                                  request: Request = None):
    """构建后契约回归核验报告（只算不落库）。

    与 `/interaction-ledger` 的区别：那边回答「条目现在是什么结论」，这里回答
    「确认过的承诺有没有被后来的实现弄丢」——比的是**确认时快照**与**当前代码事实**。

    纯读接口，不发起核验、不改状态：每次打开都用当前代码重算，所以「重新 clone / 切回
    绑定分支」之后刷新即可看到结论变化。构建确认时若存在承诺失效，会以
    `blocked_by=contract_regression` 的 409 拦住（见 api/confirm.py）。
    """
    await _require_requirement_access(request, requirement_id)
    return await orchestrator.check_contract_regression(requirement_id, codebase_id)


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
    # 绑定信息只查一次：既用于悬空判定 / 系统名，也用于给存量条目补算「按系统证据归属」
    bindings: List[Dict[str, Any]] = []
    try:
        bindings = await orchestrator.ledger_bindings(requirement_id)
    except Exception:
        bindings = []
    # 当前绑定代码库 id 集合（前端据此判断哪些条目「对端未绑定」= 悬空，给出提醒）
    bound_system_ids: List[str] = [b.get("id") for b in bindings if b.get("id")]
    # 条目归属系统名（前端展示用；entries 里已有 name，这里补一份 id→name 便于筛选）
    systems: List[Dict[str, str]] = [
        {"id": b.get("id") or "", "name": binding_display_name(b) or "未命名"}
        for b in bindings
        if any((b.get("id") or "") in (e.get("systems") or []) for e in entries)
    ]
    content = st.get("draft_content") or st.get("confirmed_content") or ""
    bound = {i for i in bound_system_ids if i}
    # 定稿阶段（provisional / frozen）由后端算一次，条目徽标 / 覆盖条 / 门禁共用同一口径：
    # 未定稿时置信度一律回落单侧（对端还没调研过，谈不上「双方共识」）。
    phase = await orchestrator.ledger_phase(requirement_id, bindings=bindings)
    provisional = phase.get("phase") == PHASE_PROVISIONAL
    # 派生字段一律由后端算（needs_action / blocking / confidence / missing / dangling）：
    # 前端本地推导会与门禁口径漂移（历史 bug：前端不认「未验证」，后端拦、前端放）。
    # 传 bindings 是为了给旧口径入库、没有 evidence_sides 的条目补算双侧佐证——
    # 否则已确认条目会被一律标成「单侧待确认」，徽标与正文事实相反。
    entries = [decorate_entry(e, bound, bindings, provisional=provisional) for e in entries]
    # 候选池：还不能算契约的线索（只有一侧命中 / 有库未 clone / 两侧都查不到）。
    # 与 entries 完全分开——不投影、不拦门禁、不能被确认；人工可「转正」或「忽略」。
    candidates = [dict(c) for c in (st.get("candidates") or [])]
    for c in candidates:
        c["admission_label"] = _ADMISSION_LABEL.get(c.get("admission") or "", "候选")
    # 计数只算**需求范围内**的条目：与需求无关的交互（如本条需求里的「离线 POS 订单同步」）
    # 不是「待确认」，把它们计进分母会让用户以为台账还差很多活。条目本身照常下发。
    in_scope = [e for e in entries if (e.get("scope") or "") != "out"]
    unclosed = [e for e in in_scope if e.get("blocking")]
    confirmed_entries = [e for e in entries if (e.get("status") or "") == "confirmed"]
    counts = summarize_verdicts(in_scope)
    # 「跨系统契约」入口胶囊的可见性判据（与门禁 / 投影同源，只读生效 ledger_mode）：
    # 全部生效阶段都 off（或全局关闭）时为 0 → 前端隐藏入口。用户 2026-11-17 选定口径。
    active_stages = await orchestrator.ledger_active_stage_count(requirement_id)
    return {
        "enabled": enabled,
        "active_stages": active_stages,
        "stage": LEDGER_STAGE_ID,
        "virtual": True,
        "status": st.get("status") or "pending",
        "revision": st.get("revision") or 0,
        "content": content,
        "entries": entries,
        # 三态计数（已确认 / 待确认 / 有问题）：概览条与门禁用同一口径，
        # 不再让前端自己数 status 与 confidence（两套口径必然漂移）
        "counts": counts,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "systems": systems,
        "total": len(entries),
        "unclosed": len(unclosed),
        # 多库专用：系统对覆盖（零契约的有向对也列出来，只提示不拦门禁）
        "coverage": system_pair_coverage(entries, bindings),
        # 疑似重复：同一交互被两侧用不同叫法记成两条——提示人工「合并接口」
        "suspects": suspect_duplicates(entries),
        # 台账自检（lint）：同一端点记重 / 挂在未绑定系统 / 方向自相矛盾 / 无证据 /
        # 未裁决争议。只提示不拦门禁——拿它拦会把用户逼去删条目。`duplicate_rate`
        # 与效果度量同一分母来源（`ledger.lint.duplicate_rate`）。
        "lint": ledger_lint(entries, bound),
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
        # 定稿阶段：provisional（还有系统没调研完）→ 条目只有单侧依据，禁止自动闭环；
        # frozen（全部系统调研完）→ 可做终局判定 / 人工确认。
        "phase": phase.get("phase") or "frozen",
        "phase_reason": phase.get("reason") or "",
        "pending_systems": phase.get("pending_systems") or [],
        "bound_systems": phase.get("bound_systems") or 0,
        "source_stage": phase.get("source_stage") or "",
        "frozen_at": st.get("frozen_at"),
        "archived_len": len(st.get("archived_content") or ""),
        "removed_count": len(st.get("removed_history") or []),
        "bound_system_ids": bound_system_ids,
        # 代码核验的可信前提：有条绑定的本地检出与绑定分支不一致（或分支不存在 / HEAD 游离）时，
        # 「接口核到没核到」都只算参考。前端据此在面板顶部挂一条横幅，而不是让结论自己撒谎。
        "binding_health": unreliable_bindings(bindings),
        # 相关性：判据 = 需求链路（research 声明的业务流拓扑），标题特征词只是无链路时的兜底。
        # `chains` 下发给前端做「链路分组 + 每条契约落在第几跳」；out 不是删除，可人工纳入。
        "scope": {
            "terms": st.get("scope_terms") or {},
            "chains": summarize_chains(st.get("chains") or []),
            "out": len([e for e in entries if (e.get("scope") or "") == "out"]),
            "in": len(in_scope),
            "locked": len([e for e in entries if e.get("scope_locked")]),
        },
        "ingest": summary,
    }


@router.get("/api/requirements/{requirement_id}/interaction-ledger/unregistered")
async def get_unregistered_interactions(requirement_id: str,
                                        force: bool = Query(False),
                                        request: Request = None):
    """代码里有、台账没记的跨系统交互（只读、只提示、不拦门禁）。

    单独一个端点，而不是并进主接口：反查要把每个绑定仓库 walk 一遍，冷启动几秒；
    主面板每次打开都会调，不能为了一个「可能漏写」的提示把面板拖慢。这里按仓库缓存
    600s，`force=true` 强制重扫（用户刚补完代码 / 切换分支时用）。

    为什么不做成门禁：交叉验证的可靠前提是「对端能解析成另一个绑定系统」。Feign 的
    `name` 常常是注册中心里的服务名（`order-service`），与仓库名（`t-order`）对不上，
    强行拦会把大量正常调用判成「漏写」。所以只提示，补录仍走人的确认。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用跨系统交互契约台账"
                   "（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    st = await orchestrator.get_ledger_state(requirement_id) or {}
    entries = orchestrator.entries_with_status(st)
    bindings = await orchestrator.ledger_bindings(requirement_id)
    return unregistered_interactions(bindings, entries, force=force,
                                     decisions=st.get("discover_decisions") or {})


class DiscoverDecisionReq(BaseModel):
    """漏写清单的人工决定：`adopted`（要补录）/ `ignored`（不是漏写）/ `clear`（撤销）。"""
    kind: str = ""
    caller_id: str = ""
    callee_id: str = ""
    iface: str = ""
    decision: str = "ignored"
    operator: Optional[str] = None


@router.post("/api/requirements/{requirement_id}/interaction-ledger/unregistered/decisions")
async def set_unregistered_decision(requirement_id: str,
                                    body: DiscoverDecisionReq,
                                    request: Request = None):
    """记录「漏写清单」条目的采纳 / 忽略（唯一写入点）。

    为什么必须留痕：没有这两个动作，`discover_adopt_rate` 永远没有分母，
    「反查准不准」也就永远无法回答——只能靠体感说「提示太多了」。
    决定按稳定键（kind + 双端系统 + 接口）存进台账状态的 `discover_decisions`，
    文件改名 / 重扫都不会让人的判断失效。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400,
                            detail="未启用跨系统交互契约台账"
                                   "（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    decision = (body.decision or "").strip()
    if decision not in ("adopted", "ignored", "clear"):
        raise HTTPException(status_code=400, detail="decision 只能是 adopted / ignored / clear")
    key = discover_item_key(body.kind, body.caller_id, body.callee_id, body.iface)
    if not key.strip("|"):
        raise HTTPException(status_code=400, detail="条目键为空：kind / caller_id / callee_id / iface 至少给一项")
    async with orchestrator._ledger_lock(requirement_id):
        st = await orchestrator.get_ledger_state(requirement_id) or {}
        decisions = dict(st.get("discover_decisions") or {})
        if decision == "clear":
            decisions.pop(key, None)
        else:
            decisions[key] = {
                "decision": decision,
                "at": datetime.now().isoformat(),
                "by": (body.operator or "human"),
                "iface": body.iface,
                "caller_id": body.caller_id,
                "callee_id": body.callee_id,
            }
        # 只留最近 200 条：这是提示的留痕，不是审计日志；无限增长会让台账状态越来越重
        if len(decisions) > 200:
            ordered = sorted(decisions.items(), key=lambda kv: (kv[1] or {}).get("at") or "")
            decisions = dict(ordered[-200:])
        st["discover_decisions"] = decisions
        st["updated_at"] = datetime.now().isoformat()
        await orchestrator._save_ledger_state(requirement_id, st)
    adopted = sum(1 for v in decisions.values() if (v or {}).get("decision") == "adopted")
    ignored = sum(1 for v in decisions.values() if (v or {}).get("decision") == "ignored")
    return {"success": True, "key": key, "decision": decision,
            "adopted": adopted, "ignored": ignored, "total": len(decisions)}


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


@router.post("/api/requirements/{requirement_id}/interaction-ledger/rejudge")
async def rejudge_interaction_ledger_api(requirement_id: str,
                                         dry_run: bool = Query(True),
                                         propagate: bool = Query(True),
                                         request: Request = None):
    """按「双方系统代码佐证」口径重判全部条目状态（存量校准）。

    用于规则变更后的历史数据：旧口径「方向 + 有代码依据」只检查产出方一侧，
    于是出现「状态已确认、正文却写着对端未验证」的条目（C-3/C-4/C-5）。
    默认 `dry_run=true` 只回报影响面；确认后再以 `dry_run=false` 落库。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400,
                            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        summary = await orchestrator.rejudge_interaction_ledger(
            requirement_id, dry_run=dry_run, propagate=propagate)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"状态重判失败：{e}")
    return {"success": True, **summary}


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
    clear_ledger: bool = True                # 是否一并删除跨系统交互契约台账记录（默认删除）




@router.post("/api/requirements/{requirement_id}/outputs/reset")
async def reset_requirement_outputs_api(requirement_id: str,
                                       body: RequirementResetOutputsReq = None,
                                       request: Request = None):
    """一键清空需求全部产出，回到「待运行」干净态（系统打磨阶段推倒重来用）。

    清空范围：六阶段产出文档（含各自待确认 / 已确认事项）+ 跨系统交互契约台账
    （记录整条删除：条目 / 候选 / 墓碑 / 归档 / 定稿标记一并清空，不留「已清空 · 待重建」中间态）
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




class LedgerEntryScopeReq(BaseModel):
    scope: str   # in = 纳入本需求范围 / out = 与本次需求无关 / auto = 交回链路判定


@router.post("/api/requirements/{requirement_id}/interaction-ledger/entries/{entry_id}/scope")
async def set_ledger_entry_scope(requirement_id: str, entry_id: str,
                                body: LedgerEntryScopeReq, request: Request = None):
    """人工改判一条契约是否属于本需求范围（`in` / `out` / `auto`）。

    相关性由**需求链路**判定（research 声明的 `flow X = A → B → C`，见 `ledger/chain.py`），
    它只是提示：链路没声明到、或同一条边上还有别的业务动作时，人必须能改。改判打
    `scope_locked`，之后重新归并不覆盖；`auto` 撤掉人工结论交回链路判定。`out` 的条目不投影、
    不拦门禁、不计入概览；不是删除——随时可以再 `in`。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        res = await orchestrator.set_entry_scope(requirement_id, entry_id, body.scope)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.warning(f"设置台账条目范围失败: {e}")
        raise HTTPException(status_code=500, detail=f"设置范围失败：{e}")
    return {"success": True, **res}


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


class LedgerCandidateActionReq(BaseModel):
    codebase_id: Optional[str] = None   # 发起系统（仅用于留痕 / 传导排除）


@router.post("/api/requirements/{requirement_id}/interaction/candidates/{candidate_id}/promote")
async def promote_interaction_candidate(requirement_id: str, candidate_id: str,
                                        body: Optional[LedgerCandidateActionReq] = None,
                                        request: Request = None):
    """候选 → 正式契约（人工转正）。

    候选池放的是「证据不足以称为契约」的线索（只有一侧命中 / 有库未 clone / 两侧都查不到）。
    代码补齐后下次入账会自动转正；这里给人工一条显式通道——人看过对端文档、确认过接口约定，
    可以直接背书。转正后仍不自动闭环，要走正常确认。
    """
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(
            status_code=400,
            detail="未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）")
    try:
        res = await orchestrator.promote_interaction_candidate(requirement_id, candidate_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"候选转正失败：{e}")
    return {"success": True, **res}


@router.delete("/api/requirements/{requirement_id}/interaction/candidates/{candidate_id}")
async def dismiss_interaction_candidate(requirement_id: str, candidate_id: str,
                                        request: Request = None):
    """忽略一条候选（它本就不是契约，重跑 research 再出现是合理的，不写墓碑）。"""
    await _require_requirement_access(request, requirement_id)
    if not orchestrator.ledger_enabled():
        raise HTTPException(status_code=400, detail="未启用跨系统交互契约台账")
    try:
        res = await orchestrator.dismiss_interaction_candidate(requirement_id, candidate_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"忽略候选失败：{e}")
    return {"success": True, **res}


# ============ 读取阶段产出 ============
