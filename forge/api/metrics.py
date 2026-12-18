"""forge · run metrics API（P0-4 / M1-2 可观测性底座）。

只读诊断端点：查询 stage_runs 埋点与按报告口径聚合的失败率/拦截率。
这些指标**只用于诊断归因，不进任何考核**——拦截率靠调严阈值就能刷高，
一旦成为优化目标行为必然跑偏（见诊断报告 P0-4）。
"""

import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Query, Request

from .state import db, orchestrator, run_store, state
from .deps import _require_admin
from .. import effect_metrics
from ..store.runs_store import FAILURE_REASONS, INTERCEPT_REASONS, PENDING_FIELDS

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/run-metrics")
async def get_run_metrics(
    request: Request,
    requirement_id: Optional[str] = Query(None, description="按需求过滤（裸 id 或 requirements: 前缀）"),
    stage_id: Optional[str] = Query(None, description="按阶段过滤"),
    limit: int = Query(200, ge=1, le=2000, description="明细返回条数上限"),
):
    """返回按 P0-4 口径聚合的运行指标 + 最近明细。

    需要管理员权限：指标属于诊断数据，含 provider/model 配置与失败原因分布。
    """
    _require_admin(request)
    store = run_store
    if store is None:
        return {
            "available": False,
            "reason": "run_store 未注入（旧版 server 或纯单测环境）",
        }
    stats = await store.stats(requirement_id, stage_id)
    rows = await store.list_runs(requirement_id, stage_id, limit=limit)
    return {
        "available": True,
        "stats": stats,
        "recent_runs": rows,
        "vocabulary": {
            "failure_reasons": sorted(FAILURE_REASONS),
            "intercept_reasons": sorted(INTERCEPT_REASONS),
            "note": "failure_rate 分母已排除 cancelled/intercept/running/interrupted；"
                    "intercept_rate 单独计算；interrupted 是进程重启收敛的遗留运行"
                    "（不可续跑，需手动重跑）；所有指标仅供诊断，不进考核。",
            "pending_fields": list(PENDING_FIELDS),  # 数据源在 P0-5/6/8，本轮未采集
        },
    }


def _baseline_scope(requirement_id: Optional[str]) -> str:
    """全局基线与单需求基线分开存，避免给 A 需求打基线却影响 B 的对比。"""
    return requirement_id or "all"


@router.post("/api/effect-metrics/baseline")
async def set_effect_metrics_baseline(
    request: Request,
    requirement_id: Optional[str] = Query(None, description="只给该需求打基线；缺省为全局基线"),
):
    """把当前累计指标快照记为基线，从这一刻起算「基线以来」的增量。

    仅 admin：基线会决定后续效果结论，普通成员不能重置口径。
    重复调用 = 重新计时（覆盖旧基线）。
    """
    _require_admin(request)
    store = run_store
    stats = await store.stats(requirement_id) if store else {}
    payload = {
        "captured_at": datetime.now().isoformat(),
        "stats": stats,
        "requirement_id": requirement_id,
    }
    getter = getattr(db, "set_metric_baseline", None)
    if not callable(getter):
        return {"available": False, "reason": "当前存储不支持度量基线"}
    saved = await getter(_baseline_scope(requirement_id), payload)
    return {"success": True, "baseline": saved}


@router.get("/api/effect-metrics/baseline")
async def get_effect_metrics_baseline(
    request: Request,
    requirement_id: Optional[str] = Query(None),
):
    """读取当前基线（未设置返回 null），供复查时确认对比起点。"""
    _require_admin(request)
    getter = getattr(db, "get_metric_baseline", None)
    if not callable(getter):
        return {"available": False, "baseline": None,
                "reason": "当前存储不支持度量基线"}
    return {"available": True,
            "baseline": await getter(_baseline_scope(requirement_id))}


@router.delete("/api/effect-metrics/baseline")
async def delete_effect_metrics_baseline(
    request: Request,
    requirement_id: Optional[str] = Query(None),
):
    """清除基线，回到「只有历史累计」的状态。"""
    _require_admin(request)
    deleter = getattr(db, "delete_metric_baseline", None)
    if not callable(deleter):
        return {"available": False, "reason": "当前存储不支持度量基线"}
    await deleter(_baseline_scope(requirement_id))
    return {"success": True}


@router.get("/api/effect-metrics")
async def get_effect_metrics(
    request: Request,
    requirement_id: Optional[str] = Query(None, description="只统计该需求；缺省聚合全部需求"),
    max_requirements: int = Query(20, ge=1, le=200,
                                  description="聚合时最多覆盖的需求数（契约核验要读代码，防拖慢）"),
):
    """机制效果度量：一次通过率 / 拦截命中率 / 返工积压 / 契约核实与失效。

    与 `/api/run-metrics` 的分工：那边是**运行明细口径**（失败率、失败原因分布、最近明细），
    这边回答「这套机制到底有没有用」——四个维度各给定义、样本量与低样本标记。

    需要管理员权限：聚合跨需求数据（含契约条目），同样**仅供归因，不进考核**。

    为什么不全量扫：契约核验要读绑定代码库，需求多了会拖慢；因此聚合时按
    `max_requirements` 封顶，并在 `scope.requirements_covered` 里如实说明覆盖了多少条。
    """
    _require_admin(request)
    store = run_store
    run_stats = await store.stats(requirement_id) if store else {}

    # 需求列表：指定需求就只算它；否则按创建顺序取前 N 个（覆盖数如实回报）
    rids = []
    if requirement_id:
        rids = [requirement_id]
    else:
        try:
            rows = await db.list_requirements()
            rids = [r.get("id") or "" for r in rows if r.get("id")][:max_requirements]
        except Exception as e:
            logger.warning(f"列举需求失败，效果度量仅返回运行维度: {e}")

    states = []
    reports = []
    # 台账准确性指标的数据源：条目（假阳 / 假分歧）+ 漏写清单的人工决定（假阴）。
    # 只读已有记录，不重扫仓库、不重跑核验——度量端点不能变成第二个「扫描器」。
    ledger_entries: list = []
    ledger_decisions: dict = {}
    for rid in rids:
        try:
            per = await state.list_states(rid)
            states.extend((per or {}).values())
        except Exception as e:
            logger.warning(f"读取需求 {rid} 阶段状态失败（跳过）: {e}")
        # 契约维度只在台账启用时才算：否则每条需求都白跑一次遍历
        try:
            if orchestrator.ledger_enabled():
                rep = await orchestrator.check_contract_regression(rid)
                if rep.get("checked"):
                    reports.append(rep)
        except Exception as e:
            logger.warning(f"需求 {rid} 契约核验失败（跳过）: {e}")
        try:
            if orchestrator.ledger_enabled():
                ledger_entries.extend(await orchestrator.get_ledger_entries(rid) or [])
                lst = await orchestrator.get_ledger_state(rid) or {}
                ledger_decisions.update(lst.get("discover_decisions") or {})
        except Exception as e:
            logger.warning(f"需求 {rid} 台账条目读取失败（跳过）: {e}")

    report = effect_metrics.assemble(
        states=states,
        run_stats=run_stats,
        regression_reports=reports,
        ledger={"entries": ledger_entries, "decisions": ledger_decisions},
        scope={
            "requirement_id": requirement_id,
            "requirements_covered": len(rids),
            "requirements_with_contract_check": len(reports),
            "state_records": len(states),
            "ledger_entries": len(ledger_entries),
            "max_requirements": max_requirements,
        },
    )
    # 没打基线时只给累计值，并明确说明它不能证明改动效果——避免再次出现
    # 「指标没变 = 改进没效果」这类把历史累计误当实验组的结论。
    baseline = None
    getter = getattr(db, "get_metric_baseline", None)
    if callable(getter):
        try:
            baseline = await getter(_baseline_scope(requirement_id))
        except Exception as e:
            logger.warning(f"读取效果度量基线失败（跳过对比）: {e}")
    since_stats: dict = {}
    if baseline and baseline.get("captured_at") and store:
        try:
            since_stats = await store.stats(requirement_id, since=baseline["captured_at"])
        except Exception as e:
            logger.warning(f"计算基线以来运行指标失败（跳过对比）: {e}")
    report["comparison"] = effect_metrics.baseline_comparison(
        baseline, run_stats, since_stats)
    return report
