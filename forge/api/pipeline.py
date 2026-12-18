"""forge · 需求级管道定制 API（顺序 / 启停 / 自定义阶段）。

写端点一律挂 `_require_requirement_access`（对齐 A3 写端点授权纪律）。
所有结构变更经 `orchestrator.effective_pipeline` 复算，保证门禁 / stale / 总览口径统一。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from .state import orchestrator, state, db
from .agent import _ACTIVE_TASK_STATUS
from .deps import _require_requirement_access, _require_admin
from ..stage_config import (
    FACTS_MODE_LABELS, FACTS_MODES, LEDGER_MODE_LABELS, LEDGER_MODES,
)
from ..store.common import norm_mid

logger = logging.getLogger(__name__)

router = APIRouter(tags=["pipeline"])


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class PipelineOrderReq(BaseModel):
    """stage_id -> 有效顺序；值为 None 表示清除覆盖（恢复 catalog order）。"""
    orders: Dict[str, Optional[float]]


class PipelineEnabledReq(BaseModel):
    stage_id: str
    enabled: bool


class PipelineParallelReq(BaseModel):
    """阶段级并行声明：true = 与上一阶段同层（上游取上一阶段的上游）。"""
    stage_id: str
    parallel: bool


class PipelineNeedsReq(BaseModel):
    """阶段级显式上游（DAG 的边）。

    `needs=[]` / `needs=None` 都是「无上游」——默认没有依赖，每个阶段是独立节点；
    只有显式列出上游才产生边。
    """
    stage_id: str
    needs: Optional[List[str]] = None


class PipelineNeedsBulkReq(BaseModel):
    """批量重排依赖：`chain` = 按当前顺序串成线性链，`clear` = 全部断开（独立节点）。"""
    mode: str


class PipelineLedgerModeReq(BaseModel):
    """阶段级「跨系统契约台账」参与模式。

    off / consume / require；空串或 None = 清除覆盖，回到阶段定义 / 全局默认口径。
    走覆盖记录（requirement_stage_overrides）而非改定义：内置阶段没有可写的定义，
    自定义阶段的定义属于「模板」，同一份模板被多个需求复用时不该被其中一个需求改掉。
    """
    stage_id: str
    mode: Optional[str] = None


class PipelineFactsModeReq(BaseModel):
    """阶段级「代码事实清单」参与模式。

    off / consume / strict；空串或 None = 清除覆盖，回到「阶段定义 > 全局默认」解析链。
    与 ledger-mode 同走覆盖记录：改的是「本需求这个阶段」，不动共享模板里的阶段定义。
    """
    stage_id: str
    mode: Optional[str] = None


class CustomStageReq(BaseModel):
    """自定义阶段定义（字段与 sdlc.yaml 的 stage_catalog 阶段定义同构）。

    注意：**没有 input_doc_types**。阶段依赖由 `effective_pipeline` 按编排顺序即时推导，
    不在新建 / 编辑时固定；旧客户端若仍传入该字段，Pydantic 会忽略（extra=ignore）。

    `phases` 仅 kind=multi_doc 时有效：[{role, label?, prompt}]。子阶段提示词随定义
    落库（内置阶段的提示词才外置到 config/stage_content/），由 `_prompt_tpl` 按 role 取词。
    """
    id: str
    name: str
    label: Optional[str] = None
    order: Optional[float] = None
    kind: str = "doc"
    execution_mode: Optional[str] = None
    shell_cli: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    prompt: Optional[str] = None
    phases: Optional[List[Dict[str, Any]]] = None
    acceptance: Optional[List[str]] = None
    # 阶段级验收方案（执行器 / 供应商 / 模型）：与执行方案解耦，决定「谁判本阶段达标」。
    # 未声明 = 逐字段向外回落（全局策略 → 跟随执行方案）。
    acceptance_llm: Optional[Dict[str, Any]] = None
    required_sections: Optional[List[Dict[str, Any]]] = None
    # doc_type 为只读派生字段：产出实际按 stage_id 存取，后端一律强制 = id，
    # 请求体传入的值会被忽略（字段保留仅为兼容旧客户端）。
    doc_type: Optional[str] = None
    roles: Optional[List[str]] = None
    # 阶段级人格覆盖：自定义阶段可关联内置角色（roles），也可用本字段写专属人格全文。
    # 仅 kind=doc 有效；运行优先级见 forge.doc_roles.resolve_persona。
    persona_override: Optional[str] = None
    skills: Optional[List[str]] = None
    # 阶段级引擎策略：与 stage_catalog 对齐，让自定义阶段同样能受台账门禁 /
    # 定制反思闭环，而不是被「只读 catalog」静默降级。
    accept_role: Optional[str] = None
    reflection_policy: Optional[Dict[str, Any]] = None
    require_ledger_confirmed: Optional[bool] = None
    # 契约台账参与模式（off / consume / require）：作为该阶段的**定义默认值**，
    # 可被单个需求的流程编排覆盖（PipelineLedgerModeReq）。不写 = 全局默认口径。
    ledger_mode: Optional[str] = None
    confirm_without_run: Optional[bool] = None
    # 共享范围三态（2026-11-14）：
    #   requirement = 仅当前需求可用（默认，旧数据的 shared=false）
    #   private     = 创建人自己的所有需求可用（共享库仅对创建人可见）
    #   public      = 所有人的所有需求可用（旧数据的 shared=true）
    # `shared` 保留为兼容字段，恒由 shared_scope 派生（public ⇔ shared=true）。
    # 旧客户端只传 shared 时，API 层会推导 scope，避免新 scope 被旧 bool 反向覆盖。
    shared_scope: Optional[str] = None
    shared: Optional[bool] = None


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _provider_names() -> Optional[set]:
    """从 providers.yaml 读注册表名称；读不到返回 None（调用方跳过校验，避免误拒）。"""
    try:
        p = Path(__file__).resolve().parents[2] / "config" / "providers.yaml"
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        names = set((cfg.get("providers") or {}).keys())
        return names or None
    except Exception as e:
        logger.warning("读取 providers.yaml 失败（跳过供应商校验）: %s", e)
        return None


def _actor(request: Request) -> str:
    """当前登录用户标识（共享阶段归属展示用；不信任请求体传入的 created_by）。"""
    user = getattr(request.state, "user", None) or {}
    return str(user.get("username") or user.get("display_name") or user.get("id") or "")


SHARE_SCOPES = ("requirement", "private", "public")


def _scope_of(d: Dict[str, Any]) -> str:
    """共享范围归一化：新字段优先，旧 bool 数据按 true→public / false→requirement 兼容。"""
    raw = str((d or {}).get("shared_scope") or "").strip()
    if raw in SHARE_SCOPES:
        return raw
    return "public" if bool((d or {}).get("shared", False)) else "requirement"


def _sharing_meta(d: Dict[str, Any], requirement_id: str) -> Dict[str, Any]:
    """自定义阶段的共享元数据（供配置面板展示与共享库复用）。"""
    return {
        "shared_scope": _scope_of(d),
        "shared": bool(d.get("shared", False)),
        "created_by": str(d.get("created_by") or ""),
        "source_requirement_id": str(d.get("requirement_id") or requirement_id),
        "roles": d.get("roles") or [],
        "skills": d.get("skills") or [],
        "shell_cli": d.get("shell_cli") or "",
        "confirm_without_run": bool(d.get("confirm_without_run", False)),
    }


async def _active_run_stages(requirement_id: str) -> set:
    """该需求当前有 Agent 任务在跑的阶段集合（运行态唯一数据源：任务表）。

    旧实现读进程内 run_manager 会话；本地通道下线后与前端订阅同一事实源。
    查询失败按「无运行中」展示（只影响流程图配色，不能把面板整体拖 500）。
    """
    try:
        rows = await db.list_agent_tasks(requirement_id=requirement_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("查询阶段任务失败（流程图按无运行中展示）: %s", e)
        return set()
    return {
        str(r.get("stage") or "") for r in (rows or [])
        if str(r.get("type") or "") == "stage_run"
        and str(r.get("status") or "") in _ACTIVE_TASK_STATUS
    }


async def _stage_run_status(requirement_id: str,
                            stage_ids: List[str]) -> Dict[str, str]:
    """按阶段聚合运行 / 确认状态，供编排面板给流程图节点上色。

    多系统需求下同一阶段可以有多条 (阶段, 系统) 记录，这里收敛成一个「整体进度」：

    - `running`：任一系统正在跑（运行态取自 Agent 任务表）；
    - `stale`：有产出但上游 / 需求已变，需要重跑；
    - `draft`：有草稿未确认（或已驳回）；
    - `confirmed`：至少一个系统已确认，且没有任何系统停留在草稿；
    - `pending`：从未运行过该阶段。

    只用于展示——门禁、依赖推进、stale 传导仍然按 (阶段, 系统) 精确判定，不受这里影响。
    """
    out: Dict[str, str] = {}
    try:
        all_states = await state.list_states(requirement_id)
    except Exception as e:          # 读状态失败不该让整个编排面板打不开
        logger.warning("读取阶段状态失败（流程图不上色）: %s", e)
        return out
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for (sid, _cb), rec in (all_states or {}).items():
        grouped.setdefault(sid, []).append(rec or {})
    running = await _active_run_stages(requirement_id)
    for sid in stage_ids:
        recs = grouped.get(sid) or []
        if sid in running:
            out[sid] = "running"
            continue
        if any(r.get("stale") for r in recs):
            out[sid] = "stale"
        elif any(r.get("draft_content") for r in recs
                 if r.get("status") != "confirmed"):
            out[sid] = "draft"
        elif any(r.get("status") == "confirmed" and r.get("confirmed_content")
                 for r in recs):
            out[sid] = "confirmed"
        else:
            out[sid] = "pending"
    return out


async def _pipeline_view(requirement_id: str) -> Dict[str, Any]:
    eff = await orchestrator.effective_pipeline(requirement_id)
    stages = eff["stages"]
    # 阶段整体进度：给流程图节点上色（已完成绿 / 运行中蓝 / 草稿黄 / 待办灰 / 需重跑红）
    run_status = await _stage_run_status(
        requirement_id, list(eff["order"]) + sorted(eff["disabled"]))
    rows = []
    for sid in eff["order"]:
        d = stages[sid]
        ov = eff["overrides"].get(sid) or {}
        rows.append({
            "id": sid,
            "order": ov.get("order", d.get("order")),
            "name": d.get("name"),
            "label": d.get("label") or d.get("name"),
            "kind": d.get("kind"),
            "provider": d.get("provider"),
            "model": d.get("model"),
            "execution_mode": d.get("execution_mode"),
            "prompt": d.get("prompt", ""),
            "acceptance": d.get("acceptance", []),
            "input_doc_types": d.get("input_doc_types", []),
            # 显式上游声明（DAG）：None = 未声明（按顺序推导），[] = 无上游
            "needs": list(ov["needs"]) if isinstance(ov.get("needs"), list) else None,
            "needs_declared": isinstance(ov.get("needs"), list),
            "layer": int(d.get("layer", 0) or 0),
            "parallel": bool(d.get("parallel", False)),
            "parallel_group": d.get("parallel_group") or "",
            "required_sections": d.get("required_sections", []),
            "accept_role": d.get("accept_role"),
            "persona_override": d.get("persona_override"),
            "reflection_policy": d.get("reflection_policy"),
            "require_ledger_confirmed": d.get("require_ledger_confirmed"),
            # 契约台账参与模式：effective_pipeline 已解析成生效值（覆盖 > 定义 > 全局），
            # 前端据此渲染「强制对齐 / 只读对齐 / 不涉及」三个可选项。
            "ledger_mode": d.get("ledger_mode"),
            "ledger_mode_declared": bool(ov.get("ledger_mode")),
            # 代码事实清单参与模式：同样由 effective_pipeline 解析成生效值
            # （需求级覆盖 > 阶段定义 > 全局默认），面板据此渲染「不注入 / 只注入 / 注入并核验」。
            # 少了这份回显，需求级 facts_mode 覆盖就成了「写得进、读不出」的死配置。
            "facts_mode": d.get("facts_mode"),
            "facts_mode_declared": bool(ov.get("facts_mode")),
            "phases": d.get("phases") or [],
            "is_custom": sid in eff["custom"],
            "enabled": sid not in eff["disabled"],
            # 阶段整体进度（跨系统聚合）：给编排面板的流程图节点上色
            "status": run_status.get(sid, "pending"),
            **(_sharing_meta(d, requirement_id) if sid in eff["custom"] else {}),
        })
    # 被停用的阶段也要返回（enabled=false 排在末尾），否则面板无法把它们重新启用。
    custom_defs = {}
    try:
        for d in await db.list_custom_stages(requirement_id):
            custom_defs[d.get("id")] = d
    except Exception as e:
        logger.warning("读取自定义阶段定义失败（停用项可能不展示）: %s", e)
    for sid in eff["disabled"]:
        d = orchestrator.stages.get(sid) or custom_defs.get(sid) or {}
        # 并行声明存在覆盖记录里，停用期间也要如实回显（重新启用后立刻生效），
        # 不能因为阶段不在有效管道就显示成串行。
        ov = eff["overrides"].get(sid) or {}
        rows.append({
            "id": sid,
            "order": d.get("order"),
            "name": d.get("name") or sid,
            "label": d.get("label") or d.get("name") or sid,
            "kind": d.get("kind"),
            "provider": d.get("provider"),
            "model": d.get("model"),
            "execution_mode": d.get("execution_mode"),
            "prompt": d.get("prompt", ""),
            "acceptance": d.get("acceptance", []),
            # 停用阶段不参与依赖链，展示空依赖；重新启用后由有效管道重新推导
            "input_doc_types": [],
            "needs": list(ov["needs"]) if isinstance(ov.get("needs"), list) else None,
            "needs_declared": isinstance(ov.get("needs"), list),
            "layer": 0,
            # 停用阶段不参与依赖图，同层标记无意义
            "parallel": False,
            "parallel_group": "",
            "required_sections": d.get("required_sections", []),
            "accept_role": d.get("accept_role"),
            "persona_override": d.get("persona_override"),
            "reflection_policy": d.get("reflection_policy"),
            "require_ledger_confirmed": d.get("require_ledger_confirmed"),
            # 停用阶段不在 effective_pipeline 里，这里按「覆盖 > 定义 > 全局」现算一次，
            # 重新启用后立刻按同一口径生效（不回显成默认值）。
            "ledger_mode": orchestrator.ledger_mode(sid, {**d, **({
                "ledger_mode": ov["ledger_mode"]} if ov.get("ledger_mode") else {})}),
            "ledger_mode_declared": bool(ov.get("ledger_mode")),
            # 停用阶段同样现算清单模式：重新启用后按同一口径立刻生效（与 ledger 同律）
            "facts_mode": orchestrator.facts_mode(sid, {**d, **({
                "facts_mode": ov["facts_mode"]} if ov.get("facts_mode") else {})}),
            "facts_mode_declared": bool(ov.get("facts_mode")),
            "phases": d.get("phases") or [],
            "is_custom": sid in eff["custom"],
            "enabled": False,
            # 停用阶段同样回显历史进度：重新启用后一眼能看出它跑到哪了
            "status": run_status.get(sid, "pending"),
            **(_sharing_meta(d, requirement_id) if sid in eff["custom"] else {}),
        })
    return {
        "stages": rows,
        "disabled": eff["disabled"],
        "custom": eff["custom"],
        # 台账全局口径：面板据此在顶部说明「是否启用 / 谁是来源阶段」，
        # 并在全局关闭时把阶段级开关显示为只读（此时配任何模式都不会生效）。
        "ledger": {
            "enabled": orchestrator.ledger_enabled(),
            "gate": orchestrator.ledger_gate_enabled(),
            "source_stage": orchestrator.ledger_source_stage(),
            "modes": list(LEDGER_MODES),
            "labels": dict(LEDGER_MODE_LABELS),
        },
        # 代码事实清单全局口径：与 ledger 同律——全局关掉时阶段级模式一律不生效，
        # 面板要据此把阶段开关显示成只读，而不是让人白配一轮。
        "facts": {
            "enabled": orchestrator.facts_enabled(),
            "gate": orchestrator.facts_gate_enabled(),
            "modes": list(FACTS_MODES),
            "labels": dict(FACTS_MODE_LABELS),
        },
        "catalog": [
            {"id": s["id"], "order": s.get("order"), "name": s.get("name"),
             "label": s.get("label") or s.get("name")}
            for s in orchestrator.stage_order
        ],
    }


async def _validate_after_change(requirement_id: str,
                                 before: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
    """结构变更后复算有效管道、做 DAG 无环校验，并重算受影响的 stale。

    依赖不落库：effective_pipeline 每次按有效顺序推导，天然无环、也不会指向
    已停用阶段，因此无需把推导结果写回自定义阶段定义（写回反而会固定住依赖）。

    `before` 为变更前的有效阶段定义；传入时会把「上游集合发生变化」的已产出
    阶段标脏，覆盖停用期间残留 / 重新启用后该补的脏 / 插入阶段后下游重审。
    """
    eff = await orchestrator.effective_pipeline(requirement_id)
    ok, err = orchestrator.validate_dependency_graph(eff["stages"])
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    if before is not None:
        await orchestrator.reconcile_pipeline_stale(requirement_id, before)


# ---------------------------------------------------------------------------
# 读：流程全貌
# ---------------------------------------------------------------------------
@router.get("/api/requirements/{requirement_id}/pipeline")
async def get_pipeline(requirement_id: str, request: Request):
    await _require_requirement_access(request, requirement_id)
    return await _pipeline_view(requirement_id)


@router.get("/api/requirements/{requirement_id}/pipeline/shared")
async def list_shared_stages(requirement_id: str, request: Request):
    """共享阶段库（只读）：按「共享范围」返回当前登录者可复制选用的自定义阶段定义。

    三态可见性（2026-11-14）：
      - `public`：所有人可见；
      - `private`：仅创建人自己可见（跨自己的所有需求复用，别人看不到）；
      - `requirement`：只在源需求的流程里，不进共享库。
    旧数据只有 `shared` bool，由 `_scope_of` 归一化为 public / requirement。

    「共享」只控制**是否可被复制选用**：选中后生成一份独立定义（默认仅当前需求可用），
    与原定义互不影响，因此编辑或删除原定义不会波及已选用的需求。
    """
    await _require_requirement_access(request, requirement_id)
    actor = _actor(request)
    try:
        all_defs = await db.list_all_custom_stages()
    except Exception as e:
        logger.warning("读取共享阶段库失败（按空库处理）: %s", e)
        all_defs = []
    fields = (
        "id", "name", "label", "order", "kind", "execution_mode", "shell_cli",
        "provider", "model", "prompt", "acceptance", "acceptance_llm",
        "phases", "required_sections",
        "confirm_without_run", "accept_role", "persona_override", "reflection_policy",
        "require_ledger_confirmed",
    )
    names: Dict[str, str] = {}
    out = []
    for d in all_defs or []:
        scope = _scope_of(d)
        if scope == "public":
            pass
        elif scope == "private" and actor and str(d.get("created_by") or "") == actor:
            pass
        else:
            continue
        rid = str(d.get("requirement_id") or "")
        if rid not in names:
            try:
                rec = await db.get_requirement(rid)
                names[rid] = str((rec or {}).get("name") or rid)
            except Exception:
                names[rid] = rid
        row = {k: d.get(k) for k in fields}
        # doc_type 由新 id 派生：共享库里存的是源阶段 id，复制选用会换新 id，
        # 原样带过去会让「定义」与真实产出键脱钩。
        row["doc_type"] = row["id"]
        # 依赖不随定义共享：由选用方自己的编排顺序即时推导，这里保留空字段兼容旧客户端
        row["input_doc_types"] = []
        row.update(_sharing_meta(d, rid))
        row["source_requirement_name"] = names[rid]
        out.append(row)
    out.sort(key=lambda x: (str(x.get("name") or ""), str(x.get("id") or "")))
    return {"stages": out}


@router.get("/api/admin/custom-stages")
async def list_all_custom_stage_defs(request: Request):
    """管理员视角：列出全部自定义阶段定义（跨需求），供「阶段定义」治理台使用。

    「关联即拷贝」：自定义阶段定义按需求分桶存储（requirement_custom_stages），
    每个需求持有一份独立副本；本接口把所有需求的副本一并列出，便于集中查看 / 治理。
    编辑 / 删除仍走各需求的写接口（/api/requirements/{rid}/pipeline/stages/{sid}，
    仅创建人可操作），这里只做只读列举。
    """
    _require_admin(request)
    try:
        all_defs = await db.list_all_custom_stages() or []
    except Exception as e:
        logger.warning("读取自定义阶段定义失败（按空处理）: %s", e)
        all_defs = []
    names: Dict[str, str] = {}
    out = []
    for d in all_defs:
        rid = str(d.get("requirement_id") or "")
        if rid and rid not in names:
            try:
                rec = await db.get_requirement(rid)
                names[rid] = str((rec or {}).get("name") or rid)
            except Exception:
                names[rid] = rid
        # 完整定义（供治理台 prefill 编辑）：含提示词 / 验收 / 技能 / 执行器等，
        # 编辑时按源 requirement_id 走各需求写接口，改写的是该需求的副本。
        definition = {
            k: d.get(k)
            for k in (
                "name", "label", "order", "kind", "execution_mode", "shell_cli",
                "provider", "model", "prompt", "acceptance", "acceptance_llm",
                "phases", "required_sections", "accept_role", "reflection_policy",
                "require_ledger_confirmed", "confirm_without_run", "skills",
                "shared", "shared_scope", "roles", "persona_override", "doc_type",
            )
        }
        scope = _scope_of(d)
        definition["shared_scope"] = scope
        definition["shared"] = scope == "public"
        out.append({
            "requirement_id": rid,
            "source_requirement_name": names.get(rid, rid),
            "id": d.get("id"),
            "name": d.get("name") or d.get("label") or d.get("id"),
            "label": d.get("label"),
            "kind": d.get("kind", "doc"),
            "shared_scope": scope,
            "shared": scope == "public",
            "created_by": d.get("created_by") or "",
            "provider": d.get("provider"),
            "model": d.get("model"),
            "definition": definition,
        })
    out.sort(key=lambda x: (str(x.get("name") or ""), str(x.get("id") or "")))
    return {"stages": out}


# ---------------------------------------------------------------------------
# 写：顺序（G1）
# ---------------------------------------------------------------------------
@router.put("/api/requirements/{requirement_id}/pipeline/order")
async def set_pipeline_order(requirement_id: str, body: PipelineOrderReq,
                             request: Request):
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    before = eff["stages"]          # 结构变更前快照，供 stale 重算比对上游集合
    allowed = set(orchestrator.stages) | set(eff["custom"])
    unknown = [sid for sid in body.orders if sid not in allowed]
    if unknown:
        raise HTTPException(status_code=400, detail=f"未知阶段: {', '.join(unknown)}")
    for sid, val in body.orders.items():
        if sid in eff["custom"]:
            # 取原始定义而非有效定义：后者带按编排顺序推导出的 input_doc_types /
            # pipeline_derived，写回落库会把「临时推导」误固化成阶段定义。
            d = dict(await db.get_custom_stage(requirement_id, sid) or {})
            d.pop("pipeline_derived", None)
            d["input_doc_types"] = []
            if val is None:
                d.pop("order", None)
            else:
                d["order"] = float(val)
            await db.save_custom_stage(requirement_id, d)
            orchestrator.register_custom_stage(d)
        else:
            await db.save_stage_override(requirement_id, sid,
                                         {"order": None if val is None else float(val)})
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 写：启停（G2）
# ---------------------------------------------------------------------------
@router.put("/api/requirements/{requirement_id}/pipeline/enabled")
async def set_stage_enabled(requirement_id: str, body: PipelineEnabledReq,
                            request: Request):
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    before = eff["stages"]
    sid = body.stage_id
    if sid not in orchestrator.stages and sid not in eff["custom"]:
        raise HTTPException(status_code=400, detail=f"未知阶段: {sid}")
    # 内置 / 自定义阶段统一用覆盖记录表达启停（自定义定义保留，便于随时恢复）
    await db.save_stage_override(
        requirement_id, sid, {"enabled": None if body.enabled else False})
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 写：依赖声明（DAG 的边）
# ---------------------------------------------------------------------------
@router.put("/api/requirements/{requirement_id}/pipeline/needs")
async def set_stage_needs(requirement_id: str, body: PipelineNeedsReq,
                          request: Request):
    """声明阶段的上游（DAG 的边），是编排面板里「依赖」编辑的直接落点。

    - `needs=[]` / `needs=null`：无上游（默认口径，阶段是独立节点）；
    - 上游必须**存在于当前有效流程**且**排在本阶段之前**：顺序即拓扑序，
      DAG 由构造保证无环，用户不需要理解「环」这种错误。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    before = eff["stages"]
    sid = body.stage_id
    if sid not in orchestrator.stages and sid not in eff["custom"]:
        raise HTTPException(status_code=400, detail=f"未知阶段: {sid}")
    if sid not in eff["order"]:
        raise HTTPException(
            status_code=400, detail=f"阶段「{sid}」当前已停用，启用后才能编排依赖")

    order = eff["order"]
    pos = {x: i for i, x in enumerate(order)}
    if body.needs is None:
        patch: Dict[str, Any] = {"needs": None}
    else:
        raw = [str(x).strip() for x in body.needs if str(x).strip()]
        raw = list(dict.fromkeys(raw))
        if sid in raw:
            raise HTTPException(status_code=400, detail="阶段不能依赖自己")
        unknown = [u for u in raw if u not in pos]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail="以下上游不在当前有效流程中（已停用 / 已删除 / 不存在）："
                       + "、".join(unknown))
        late = [u for u in raw if pos[u] > pos[sid]]
        if late:
            raise HTTPException(
                status_code=400,
                detail="上游必须排在当前阶段之前（流程顺序即拓扑序），请先调整顺序："
                       + "、".join(late))
        patch = {"needs": raw}
    await db.save_stage_override(requirement_id, sid, patch)
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 写：契约台账参与模式（流程编排里的阶段级开关）
# ---------------------------------------------------------------------------
@router.put("/api/requirements/{requirement_id}/pipeline/ledger-mode")
async def set_stage_ledger_mode(requirement_id: str, body: PipelineLedgerModeReq,
                                request: Request):
    """配置某阶段参与跨系统契约台账的模式（off / consume / require）。

    不是所有阶段都需要背契约：`build / review / test` 往往是「按已有契约执行 / 复核」，
    对它们用 require 只会把确认动作反复卡在台账面板上；反过来全部 off 又会让模型
    在改码时看不到已冻结的跨系统契约。因此参与程度做成了阶段级配置，落在覆盖记录里
    （改的是「本需求这个阶段」，不动阶段定义本身，共享模板不受影响）。

    `mode` 为空 = 清除覆盖，回到「阶段定义 ledger_mode > 旧字段 require_ledger_confirmed
    > 全局 consumers 白名单 > 默认 consume」的解析链（见 StageConfigMixin.ledger_mode）。
    """
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    sid = body.stage_id
    if sid not in orchestrator.stages and sid not in eff["custom"]:
        raise HTTPException(status_code=400, detail=f"未知阶段: {sid}")
    mode = str(body.mode or "").strip().lower()
    if mode and mode not in LEDGER_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"mode 只能是 {' / '.join(LEDGER_MODES)}（留空 = 恢复默认）")
    await db.save_stage_override(
        requirement_id, sid, {"ledger_mode": mode or None})
    # 只改契约参与度，不动流程结构：无需 DAG 复算 / stale 重算
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 写：代码事实清单参与模式（流程编排里的阶段级开关）
# ---------------------------------------------------------------------------
@router.put("/api/requirements/{requirement_id}/pipeline/facts-mode")
async def set_stage_facts_mode(requirement_id: str, body: PipelineFactsModeReq,
                               request: Request):
    """配置某阶段参与代码事实清单的模式（off / consume / strict）。

    `strict` 才会在确认门里校「正文引用的路径 / 行号是否真存在」；`consume` 只注入清单，
    `off` 连注入都没有。默认 consume：臆造引用在哪个阶段都可能出现，但把每个阶段都设成
    strict 会让「规划里写一个准备新建的类」反复被打回，收益远小于噪声。

    `mode` 为空 = 清除覆盖，回到「阶段定义 facts_mode > 全局默认」的解析链
    （见 StageConfigMixin.facts_mode / ConfigService.facts_mode）。
    """
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    sid = body.stage_id
    if sid not in orchestrator.stages and sid not in eff["custom"]:
        raise HTTPException(status_code=400, detail=f"未知阶段: {sid}")
    mode = str(body.mode or "").strip().lower()
    if mode and mode not in FACTS_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"mode 只能是 {' / '.join(FACTS_MODES)}（留空 = 恢复默认）")
    await db.save_stage_override(
        requirement_id, sid, {"facts_mode": mode or None})
    # 只改清单参与度，不动流程结构：无需 DAG 复算 / stale 重算
    return await _pipeline_view(requirement_id)


@router.post("/api/requirements/{requirement_id}/pipeline/needs/bulk")
async def bulk_set_needs(requirement_id: str, body: PipelineNeedsBulkReq,
                         request: Request):
    """批量重排依赖。

    - `mode="chain"`：按当前顺序串成线性链（每个阶段依赖前一个）；
    - `mode="clear"`：全部断开，所有阶段回到独立节点（默认口径）。

    默认不做任何连接，所以「想要顺序执行」需要一次显式动作——这个端点就是那个
    一键入口，避免逐个阶段连 5 条线。只写真正发生变化的阶段，不污染覆盖记录。
    """
    await _require_requirement_access(request, requirement_id)
    mode = (body.mode or "").strip().lower()
    if mode not in ("chain", "clear"):
        raise HTTPException(
            status_code=400, detail="mode 须为 chain（串成线性链）或 clear（全部断开）")
    eff = await orchestrator.effective_pipeline(requirement_id)
    before = eff["stages"]
    order = eff["order"]
    for i, sid in enumerate(order):
        needs = [order[i - 1]] if (mode == "chain" and i > 0) else []
        if list(before[sid].get("input_doc_types") or []) == needs:
            continue                       # 已是目标形态：不写覆盖记录
        # 无上游统一写成 None（清掉声明），别在记录里留一堆空数组
        await db.save_stage_override(
            requirement_id, sid, {"needs": needs or None, "parallel": None})
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


@router.put("/api/requirements/{requirement_id}/pipeline/parallel")
async def set_stage_parallel(requirement_id: str, body: PipelineParallelReq,
                             request: Request):
    """并行快捷开关：`parallel=true` 等价于「上游取上一阶段的上游」（同层并行）。

    只是 `needs` 的语法糖；真正的编排自由用 `/needs`。注意默认口径下阶段本就
    没有上游，所以这个开关主要给「已经串成链」的流程做局部拆分。
    """
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    before = eff["stages"]
    sid = body.stage_id
    if sid not in orchestrator.stages and sid not in eff["custom"]:
        raise HTTPException(status_code=400, detail=f"未知阶段: {sid}")
    if body.parallel:
        if sid not in eff["order"]:
            raise HTTPException(
                status_code=400,
                detail=f"阶段「{sid}」当前已停用，启用后才能声明并行")
        order = eff["order"]
        idx = order.index(sid)
        if idx == 0:
            raise HTTPException(
                status_code=400,
                detail="首个生效阶段没有可并行的同伴，不能声明并行")
        prev = eff["stages"][order[idx - 1]]
        # 顺手清掉旧版 `parallel` 键：DAG 口径只认 needs，留着会让「升级后行为变了」
        # 这种历史包袱一直挂在记录里。
        patch: Dict[str, Any] = {
            "needs": list(prev.get("input_doc_types") or []), "parallel": None}
    else:
        # 取消并行 = 清除显式上游声明（默认口径 = 无上游 / 独立节点）
        patch: Dict[str, Any] = {"needs": None, "parallel": None}
    await db.save_stage_override(requirement_id, sid, patch)
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 写：自定义阶段 CRUD（G3）
# ---------------------------------------------------------------------------
@router.post("/api/requirements/{requirement_id}/pipeline/stages")
async def create_custom_stage(requirement_id: str, body: CustomStageReq,
                              request: Request):
    await _require_requirement_access(request, requirement_id)
    before = (await orchestrator.effective_pipeline(requirement_id))["stages"]
    existing = await db.list_custom_stages(requirement_id)
    if any(s.get("id") == body.id for s in existing):
        raise HTTPException(status_code=400,
                            detail=f"阶段 id '{body.id}' 已存在，请改用编辑接口")
    all_custom = await db.list_all_custom_stages()
    ok, err, defn = orchestrator.validate_custom_stage(
        body.model_dump(exclude_none=True), requirement_id,
        all_custom=all_custom, provider_names=_provider_names())
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    defn["requirement_id"] = requirement_id
    defn["created_by"] = _actor(request)   # 归属只认登录态，忽略请求体伪造
    await db.save_custom_stage(requirement_id, defn)
    orchestrator.register_custom_stage(defn)
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


@router.put("/api/requirements/{requirement_id}/pipeline/stages/{stage_id}")
async def update_custom_stage(requirement_id: str, stage_id: str, body: CustomStageReq,
                              request: Request):
    await _require_requirement_access(request, requirement_id)
    before = (await orchestrator.effective_pipeline(requirement_id))["stages"]
    if stage_id in orchestrator.stages:
        raise HTTPException(status_code=400, detail="内置阶段请走阶段覆盖接口")
    current = await db.get_custom_stage(requirement_id, stage_id)
    if not current:
        raise HTTPException(status_code=404, detail=f"自定义阶段不存在: {stage_id}")
    # 权限：仅创建人可修改自定义阶段（严格归属，管理员也不放行）
    owner = current.get("created_by") or ""
    if owner and owner != _actor(request):
        raise HTTPException(status_code=403, detail="仅创建人可修改自定义阶段")
    payload = body.model_dump(exclude_none=True)
    # 旧客户端只传 shared(bool) 时同步推导 scope：否则 current 里的新 shared_scope
    # 会反向覆盖旧客户端的取消共享意图（validate 以 scope 优先）。
    if "shared" in payload and "shared_scope" not in payload:
        payload["shared_scope"] = "public" if payload["shared"] else "requirement"
    payload["id"] = stage_id
    merged = {**current, **payload}
    # 编辑不改写归属：沿用创建者，旧记录缺失时用当前登录用户补齐
    merged["created_by"] = current.get("created_by") or _actor(request)
    # 排除自身：存储层落库的 requirement_id 已 norm_mid（requirements:<id> 全称），
    # 必须同口径比较，否则编辑保存会误报「id 已被其它需求使用」。
    all_custom = [d for d in await db.list_all_custom_stages()
                  if not (d.get("id") == stage_id
                          and norm_mid(d.get("requirement_id") or requirement_id) == norm_mid(requirement_id))]
    ok, err, defn = orchestrator.validate_custom_stage(
        merged, requirement_id, all_custom=all_custom,
        provider_names=_provider_names())
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    defn["requirement_id"] = requirement_id
    await db.save_custom_stage(requirement_id, defn)
    orchestrator.register_custom_stage(defn)
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


@router.delete("/api/requirements/{requirement_id}/pipeline/stages/{stage_id}")
async def delete_custom_stage(requirement_id: str, stage_id: str, request: Request):
    """删除自定义阶段定义 / 覆盖记录，并级联清理该阶段遗留产出。

    停用只是隐藏阶段、保留产出；删除定义则不同——stage_states 再也挂不回任何
    生效阶段，留着只会成为永久孤儿（悬空清理仅按「需求已删除」判定，需求仍
    存活时永不回收），还会被进度统计 / 全量 stale 扫描误算。
    """
    await _require_requirement_access(request, requirement_id)
    before = (await orchestrator.effective_pipeline(requirement_id))["stages"]
    current = await db.get_custom_stage(requirement_id, stage_id)
    if not current:
        raise HTTPException(status_code=404, detail=f"自定义阶段不存在: {stage_id}")
    # 权限：仅创建人可删除自定义阶段（严格归属，管理员也不放行）
    owner = current.get("created_by") or ""
    if owner and owner != _actor(request):
        raise HTTPException(status_code=403, detail="仅创建人可删除自定义阶段")
    await db.delete_custom_stage(requirement_id, stage_id)
    await db.delete_stage_override(requirement_id, stage_id)
    orchestrator.unregister_custom_stage(stage_id)
    try:
        await orchestrator.state.delete_stage_state_for_stage(requirement_id, stage_id)
    except AttributeError:
        logger.warning("存储层不支持按阶段清理产出（跳过）：%s", stage_id)
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 写：恢复默认（清空该需求全部结构定制）
# ---------------------------------------------------------------------------
@router.post("/api/requirements/{requirement_id}/pipeline/reset")
async def reset_pipeline(requirement_id: str, request: Request):
    """清空该需求的顺序 / 启停覆盖与自定义阶段定义（内容覆盖不动）。

    自定义阶段定义被清掉时同步清理其产出，避免留下一批再也挂不回管道的孤儿。
    """
    await _require_requirement_access(request, requirement_id)
    before = (await orchestrator.effective_pipeline(requirement_id))["stages"]
    overrides = await db.list_stage_overrides(requirement_id)
    for sid, ov in overrides.items():
        if ("order" in ov or ov.get("enabled") is False
                or ov.get("parallel") is not None or ov.get("needs") is not None
                or ov.get("ledger_mode")):
            await db.save_stage_override(
                requirement_id, sid,
                {"order": None, "enabled": None, "parallel": None, "needs": None,
                 "ledger_mode": None})
    for d in await db.list_custom_stages(requirement_id):
        sid = d.get("id")
        await db.delete_custom_stage(requirement_id, sid)
        await db.delete_stage_override(requirement_id, sid)
        orchestrator.unregister_custom_stage(sid)
        try:
            await orchestrator.state.delete_stage_state_for_stage(requirement_id, sid)
        except AttributeError:
            pass
    await _validate_after_change(requirement_id, before)
    return await _pipeline_view(requirement_id)


# ---------------------------------------------------------------------------
# 重跑影响预览（只读）
# ---------------------------------------------------------------------------
@router.get("/api/requirements/{requirement_id}/stages/{stage_id}/rerun-impact")
async def stage_rerun_impact(stage_id: str, requirement_id: str,
                             codebase_id: Optional[str] = Query(None),
                             request: Request = None):
    """重跑某阶段前，先告诉他「会作废哪些下游」。

    为什么需要（而不是让用户自己看流程图推）
    ----------------------------------------
    stale 传导是自动的、静默的：点完重跑，下游几条已确认的产出就被标脏了，界面上
    只多一个徽章。用户往往在「下游怎么又变黄了」的时候才回头找原因，而此时已经跑完一轮。
    这类「后果不可见」在 forge 的判据体系里算缺陷——可见性必须与门禁同源（同一张依赖图、
    同一个 `downstream_ids`、同一条 `has output` 判据），不能前端按 order 索引自己切。

    **纯只读**：不写 stale、不动状态、不触发任何门禁。真正的标脏仍只由
    `gate_service.mark_downstream_stale` 在重跑/编辑发生时执行（唯一写入口）。
    """
    await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    stages, order = eff["stages"], eff["order"]
    if stage_id not in stages:
        raise HTTPException(status_code=404,
                            detail=f"阶段不存在或已停用：{stage_id}")
    down_ids = orchestrator.downstream_ids(stages, order, stage_id)

    # 与列表页同一口径取状态：本系统有独立产出取本系统，否则回落共享记录。
    states = (await state.list_states_for_system(requirement_id, codebase_id)
              if hasattr(state, "list_states_for_system") else {})
    items: List[Dict[str, Any]] = []
    for sid in down_ids:
        rec = states.get(sid) or {}
        has_output = bool(rec.get("draft_content") or rec.get("confirmed_content"))
        items.append({
            "stage": sid,
            "name": (stages.get(sid) or {}).get("name") or sid,
            "order": (stages.get(sid) or {}).get("order"),
            "status": rec.get("status") or "pending",
            "has_output": has_output,
            "already_stale": bool(rec.get("stale")),
            "stale_from": rec.get("stale_from"),
            # 判据与 `mark_downstream_stale` 逐字对齐：只有「已有产出且当前没被标脏」的
            # 下游会在重跑后新增一条 stale。已 stale 的不重复计数（重复点重跑不该让
            # 影响数变大，否则用户会以为越跑越糟）。
            "will_mark_stale": has_output and not rec.get("stale"),
        })
    newly = [i for i in items if i["will_mark_stale"]]
    return {
        "stage": stage_id,
        "stage_name": (stages.get(stage_id) or {}).get("name") or stage_id,
        "codebase_id": codebase_id,
        "downstream": items,
        "will_mark_stale": [i["stage"] for i in newly],
        "impact_count": len(newly),
        "confirmed_count": len([i for i in newly if i["status"] == "confirmed"]),
        "note": ("重跑本阶段会把上述已产出下游标记为「需重跑+重确认」（不改状态、不删产出）；"
                 "当前未被标脏的下游才会新增标记。"),
    }
