"""结果提交的应用器（控制面侧）。

Agent 把一次运行的**全部写操作**打包成一个结果请求送上来，这里负责落地。
四条不可让步的规则：

1. **只落本任务的写**。每条写都要校验「属于本任务的需求」——否则一个配置错误的
   节点就能把 A 需求的产出写进 B 需求（静默串数据，事后极难发现）。
2. **幂等**。同一 `execution_id` 重传（断网重试 / outbox 补发）不重复落库、不报错；
   不同 `execution_id` 想覆盖已终态的任务则直接拒绝（那说明有两个执行体在写同一任务）。
3. **晚到不丢**。租约超时被判 `interrupted` 的任务，若真实结果随后到达，按
   `late_upload=true` 接受并收敛——因为中断是「我们以为它没了」，不是「它失败了」。
4. **不静默覆盖别人的产出**。正文进不可变版本链；若服务端当前版本比本次执行所基于的
   版本更新（别人后来跑过），新正文标 `conflict` 留在链上、**不移动指针**，等人在界面上
   决定采用哪一版。这里返回 `conflicts` 而不是整体 409——因为整体拒绝会连本次的
   `runs` / 门禁结论一起丢掉，「产出冲突」不该让「执行记录」也消失。
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .remote_db import WRITE_SECTIONS
from .store.common import (
    norm_mid,
    review_findings_rid,
    review_scope_rid,
    safe_rid,
)
from .store.runs_store import StageRunStore

logger = logging.getLogger(__name__)

# 结果结论闭集（与任务 status 不是一回事：status 描述任务生命周期，
# outcome 描述这一次执行的结果）
RESULT_OUTCOMES = frozenset({"success", "failed", "blocked", "cancelled"})

# outcome → 任务终态
_OUTCOME_STATUS = {
    "success": "done",
    "failed": "failed",
    "blocked": "blocked",
    "cancelled": "cancelled",
}

# 已有终态的任务：不再接受「另一次执行」的结果（避免两次运行互相覆盖产出）
_TERMINAL_TASK_STATUS = frozenset({"done", "failed", "blocked", "cancelled"})


class ResultScopeError(ValueError):
    """写操作越界（不属于本任务的需求）。"""


class ResultConflict(ValueError):
    """任务已有终态，且本次提交来自另一次执行。"""


# 门禁阻塞项的展示上限（与 LoopForge gatemcp 的 findings `maxItems: 50` 对齐）。
# 执行面自由拼装 blockers，不设限的话一次跑飞能把上千条写进库、再灌满前端列表。
MAX_GATE_BLOCKERS = 50


def cap_blockers(blockers: Any) -> List[Any]:
    """把阻塞项裁到上限内，**超限必须显式说出来**。

    为什么不用「静默截断」：界面会显示「共 50 个问题」，而实际 300 个——这是编数，
    比不展示更糟（用户会以为改完 50 个就干净了）。所以超限时保留前 N 条，再追加一条
    说明项，让「还有没列出来的」这件事本身可见。

    非 dict 元素原样保留（历史数据里存在纯字符串 blocker，改类型会让老记录渲染崩）。
    """
    rows = list(blockers or [])
    if len(rows) <= MAX_GATE_BLOCKERS:
        return rows
    kept = rows[:MAX_GATE_BLOCKERS]
    kept.append({
        "text": (f"另有 {len(rows) - MAX_GATE_BLOCKERS} 条阻塞项未列出"
                 f"（单阶段上限 {MAX_GATE_BLOCKERS} 条），完整内容见执行日志。"),
        "truncated": True,
    })
    logger.warning("门禁阻塞项超过上限：%d 条，已截断到 %d 条",
                   len(rows), MAX_GATE_BLOCKERS)
    return kept


def _check_requirement(record: Dict[str, Any], expected: str, what: str) -> None:
    actual = norm_mid((record or {}).get("requirement_id") or "")
    if actual != expected:
        raise ResultScopeError(
            f"{what} 的 requirement_id 为 {actual or '(空)'}，与任务需求 {expected} 不一致——"
            f"拒绝落库（一次运行只允许写自己那份需求的数据）")


def _base_of(base_revisions: Dict[str, Any], stage_id: str, codebase_id: str) -> Optional[int]:
    if not isinstance(base_revisions, dict):
        return None
    raw = base_revisions.get(f"{stage_id}|{codebase_id or ''}")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_conflict(current: Optional[dict], base: Optional[int], execution_id: str,
                 task: dict) -> bool:
    """本次执行的基准版本是否已被别人推进。

    判定顺序：
    1. 同一 `execution_id` 写的（重传 / 补发）永远不算冲突；
    2. 有 `base_revision`（正常路径）→ 当前版本号是否大于它；
    3. 旧节点不带基准（升级前已发出的任务）→ 用「当前版本产生于本任务创建之后」
       兜底判断。两条都失效时宁可放过（不拦），因为误判冲突会让用户看不到自己的产出。
    """
    if current is None:
        return False
    if str(current.get("execution_id") or "") == execution_id:
        return False
    if base is not None:
        try:
            return int(current.get("revision_no") or 0) > base
        except (TypeError, ValueError):
            return False
    started = str(task.get("created_at") or "")
    return bool(started) and str(current.get("created_at") or "") > started


async def _node_identity(db, task: dict) -> Dict[str, Any]:
    """执行人身份：**取自节点登记时绑定的归属人**，不信节点自报。"""
    node_id = str(task.get("lease_owner") or "")
    info = {"node_id": node_id, "label": node_id, "owner": None, "owner_label": None}
    if not node_id:
        return info
    try:
        node = await db.get_agent_node(node_id)
    except Exception as e:  # 节点信息读失败不该让结果落不了库
        logger.warning("读取节点信息失败（node=%s）：%s", node_id, e)
        node = None
    if not node:
        return info
    info["label"] = node.get("label") or node_id
    info["owner"] = node.get("owner_user") or None
    if info["owner"]:
        try:
            user = await db.get_user(info["owner"])
        except Exception:
            user = None
        if user:
            info["owner_label"] = user.get("display_name") or user.get("username")
    return info


def _source_of(run_ctx: Dict[str, Any]) -> str:
    fix_mode = str((run_ctx or {}).get("fix_mode") or "")
    if fix_mode == "reflection_fix":
        return "fix"
    if fix_mode == "section_fill":
        return "repair"
    return "agent"


async def _attach_revision(db, task: dict, rec: Dict[str, Any], requirement_id: str,
                           execution_id: str, base_revisions: Dict[str, Any],
                           run_ctx: Dict[str, Any], node: Dict[str, Any]
                           ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """为一条 stage_states 写追加版本；返回 (可落库的记录, 冲突信息)。

    冲突时返回 `(None, {...})`：整条都不落库（它带着本次执行的整份状态快照，
    只挑字段落会让「草稿是旧的、反思是新的」这种拼接态出现）。
    """
    stage_id = str(rec.get("stage_id") or "")
    codebase_id = str(rec.get("codebase_id") or "")
    content = rec.get("draft_content")
    if not stage_id or content is None:
        return rec, None

    current = await db.get_current_revision(requirement_id, stage_id, codebase_id)
    base = _base_of(base_revisions, stage_id, codebase_id)
    actor_user = node.get("owner")
    actor_label = node.get("owner_label") or node.get("label")

    if _is_conflict(current, base, execution_id, task):
        rev = await db.append_stage_revision(
            requirement_id, stage_id, codebase_id, content,
            source=_source_of(run_ctx),
            actor_user=actor_user, actor_label=actor_label,
            actor_node=node.get("node_id"), node_label=node.get("label"),
            execution_id=execution_id,
            provider=run_ctx.get("provider"), model=run_ctx.get("model"),
            config_version=run_ctx.get("config_version") or task.get("config_version"),
            base_revision=base, status="conflict",
            note=f"与 r{current.get('revision_no')} 并发冲突，未移动指针")
        logger.warning("产出并发冲突：%s/%s 本次为 r%s，当前 r%s（execution=%s）",
                       requirement_id, stage_id, rev.get("revision_no"),
                       current.get("revision_no"), execution_id)
        return None, {
            "stage_id": stage_id,
            "codebase_id": codebase_id,
            "revision_no": rev.get("revision_no"),
            "current_revision_no": current.get("revision_no"),
            "current_actor": current.get("actor_label") or current.get("actor_node"),
            "current_at": current.get("created_at"),
            "current_execution_id": current.get("execution_id"),
            "execution_id": execution_id,
        }

    rev = await db.append_stage_revision(
        requirement_id, stage_id, codebase_id, content,
        source=_source_of(run_ctx),
        actor_user=actor_user, actor_label=actor_label,
        actor_node=node.get("node_id"), node_label=node.get("label"),
        execution_id=execution_id,
        provider=run_ctx.get("provider"), model=run_ctx.get("model"),
        config_version=run_ctx.get("config_version") or task.get("config_version"),
        base_revision=base, status="current")

    # 署名落到 stage_states 上：界面不用为每个阶段再查一次版本链就能显示
    # 「谁在哪个节点、用哪个模型、什么时候产出的这一版」
    rec = dict(rec)
    rec.update({
        "last_revision_no": rev.get("revision_no"),
        "last_doc_hash": rev.get("content_hash"),
        "last_actor": actor_user or node.get("label"),
        "last_actor_label": actor_label,
        "last_node": node.get("node_id"),
        "last_node_label": node.get("label"),
        "last_model": run_ctx.get("model"),
        "last_run_id": execution_id,
        "last_revision_at": rev.get("created_at"),
        "requested_by": task.get("created_by"),
    })
    if not actor_user:
        # 节点没绑归属人：如实标注「不知道是谁」，不用发起人冒充执行人
        rec["last_actor_note"] = "节点未绑定执行人（仅知机器）"
    return rec, None


async def apply_result(db, task: dict, payload: dict) -> Dict[str, Any]:
    """把一次执行的结果写回控制面。

    返回 `{ok, applied, late_upload, duplicate, conflicts}`。
    """
    task_id = str(task.get("task_id") or task.get("id") or "").split(":", 1)[-1]
    requirement_id = norm_mid(task.get("requirement_id") or "")
    expected_exec = str(task.get("attempt_no") or task_id)

    execution_id = str(payload.get("execution_id") or "")
    if not execution_id:
        raise ValueError("结果缺少 execution_id（幂等键，必须与快照一致）")
    if execution_id != expected_exec:
        raise ResultConflict(
            f"execution_id 不匹配：任务期望 {expected_exec}，提交 {execution_id}——"
            f"这份结果属于另一次执行，不能落到本任务")

    outcome = str(payload.get("outcome") or "")
    if outcome not in RESULT_OUTCOMES:
        raise ValueError(
            f"outcome 必须是 {sorted(RESULT_OUTCOMES)} 之一，收到 {outcome!r}")

    status = str(task.get("status") or "")
    late_upload = False

    if status in _TERMINAL_TASK_STATUS:
        if str(task.get("execution_id") or "") == execution_id:
            # 同一执行重传：直接返回成功，不重复写（outbox 补发走这条）
            logger.info("结果重复提交（幂等接受）：task=%s execution=%s", task_id, execution_id)
            return {"ok": True, "applied": {}, "duplicate": True,
                    "late_upload": False, "conflicts": []}
        raise ResultConflict(
            f"任务 {task_id} 已是终态 {status}（execution={task.get('execution_id')}），"
            f"拒绝用另一次执行 {execution_id} 的结果覆盖")
    if status == "interrupted":
        # 租约超时是「我们以为节点没了」，真实结果回来就说明跑完了：接受并收敛
        late_upload = True
        logger.info("接受迟到的执行结果：task=%s execution=%s", task_id, execution_id)

    writes = payload.get("writes") or {}
    unknown = [k for k in writes if k not in WRITE_SECTIONS]
    if unknown:
        # 闭集拒绝而非静默忽略：多出来的一类写说明两端版本不一致，
        # 静默丢弃会表现为「这段产出没了」，比报错难查得多
        raise ValueError(f"未知的写分区：{unknown}（允许：{list(WRITE_SECTIONS)}）")

    applied: Dict[str, int] = {}
    conflicts: List[dict] = []
    base_revisions = payload.get("base_revisions") or {}
    run_ctx = dict(payload.get("run_context") or {})
    run_ctx.setdefault("config_version", task.get("config_version"))
    node = await _node_identity(db, task)

    # ---- ① 阶段状态（草稿进版本链 + 台账 / 待确认 / 反思都在里面）----
    states = writes.get("stage_states") or {}
    written = 0
    for rid, rec in states.items():
        safe_rid(rid, expect="stage_states")
        _check_requirement(rec, requirement_id, f"阶段状态 {rid}")
        prepared, conflict = await _attach_revision(
            db, task, dict(rec), requirement_id, execution_id,
            base_revisions, run_ctx, node)
        if conflict:
            conflicts.append(conflict)
            continue
        await db.upsert_stage_state(rid, prepared)
        written += 1
    applied["stage_states"] = written
    applied["revisions"] = written
    if conflicts:
        applied["conflicts"] = len(conflicts)

    # ---- ② 运行埋点 ----
    runs: List[dict] = writes.get("runs") or []
    run_store = StageRunStore(forge_db=db)
    for rec in runs:
        _check_requirement(rec, requirement_id, "运行记录")
        await run_store.upsert_run(dict(rec))
    applied["runs"] = len(runs)
    # 冲突是**服务端**判出来的（执行面不知道别人已经跑过），回填到本次运行记录上，
    # 让「跑了但产出没进正文」这件事在运行维度可见（前端读 last_run.result_conflicts）。
    # 执行面没上报运行记录时不 patch：不为补一个计数虚构一条只有 attempt_no 的残缺记录。
    if conflicts:
        await run_store.patch_run(
            str(task.get("attempt_no") or ""), {"result_conflicts": len(conflicts)})

    # ---- ③ 评审发现 ----
    findings_map = writes.get("review_findings") or {}
    for rid, doc in findings_map.items():
        want = review_findings_rid(requirement_id)
        if rid != want:
            raise ResultScopeError(f"评审发现 rid={rid} 不属于本需求（应为 {want}）")
        await db.save_review_findings(
            requirement_id,
            (doc or {}).get("content_hash") or "",
            (doc or {}).get("findings") or [])
    applied["review_findings"] = len(findings_map)

    # ---- ④ 评审范围确认 ----
    scope_rows = writes.get("review_scope") or []
    for row in scope_rows:
        cb = (row or {}).get("codebase_id") or ""
        want = review_scope_rid(requirement_id, cb or None)
        data = (row or {}).get("data")
        if data is None:
            await db.delete_review_scope_state(requirement_id, cb or None)
        else:
            await db.save_review_scope_state(requirement_id, dict(data), cb or None)
        logger.debug("评审范围写回：%s", want)
    applied["review_scope"] = len(scope_rows)

    # ---- ⑤ 门禁结论（只存结论，服务端不再算）----
    gate = payload.get("gate")
    if isinstance(gate, dict):
        saved = await db.save_gate_result(
            requirement_id,
            str(task.get("stage") or ""),
            str(task.get("codebase_id") or ""),
            bool(gate.get("passed")),
            cap_blockers(gate.get("blockers")),
            str(gate.get("evaluated_at") or datetime.now().isoformat()),
            str(gate.get("node_id") or task.get("lease_owner") or ""),
            gate.get("config_version"),
            gate.get("code_version"),
            input_fingerprint=gate.get("input_fingerprint"),
            scope=gate.get("scope"),
            execution_id=execution_id,
        )
        # 迟到的旧结论被丢弃：本次上报不算数，但**不报错**——执行体本身没错，
        # 只是它算的那份输入已经不是最新的了。库里留的是新结论。
        if saved.get("discarded"):
            applied["gate"] = 0
            applied["gate_discarded"] = 1
        else:
            applied["gate"] = 1

    # ---- ⑤b 本地操作返回值（review_collect / ledger_recheck / reference_refresh）----
    # 这三类不改写产出正文，结果挂在执行任务上供调用方读取（GET /api/agent/tasks/{id}）。
    # 引用快照是例外：它必须落回 requirements.references[].snapshot，否则界面上的
    # 「已抓取 / 快照日期」永远停在旧值——结果留在任务里等于没生效。
    task_results = writes.get("task_results") or {}
    for key, value in task_results.items():
        if str(key).startswith("reference_snapshot:"):
            ref_id = str(key).split(":", 1)[1]
            if not ref_id:
                raise ValueError("reference_snapshot 结果缺少 ref_id")
            await db.update_reference_snapshot(requirement_id, ref_id, dict(value or {}))
    applied["task_results"] = len(task_results)

    # ---- ⑥ 任务收敛 ----
    patch = {
        "status": _OUTCOME_STATUS[outcome],
        "outcome": outcome,
        "failure_reason": payload.get("failure_reason"),
        "reason_detail": payload.get("reason_detail"),
        "finished_at": datetime.now().isoformat(),
        "elapsed_ms": payload.get("elapsed_ms"),
        "execution_id": execution_id,
        "late_upload": late_upload,
        "result_conflicts": len(conflicts),
        # 无结果时写 null：避免重跑失败后界面仍读到上一次的 task_results。
        "result_payload": dict(task_results) if task_results else None,
    }
    await db.update_agent_task(task_id, patch)

    # ---- ⑦ 释放需求锁（无论成败都要放：失败不释放会让需求永久锁死）----
    try:
        await db.release_requirement_lock(
            requirement_id, task_id=task.get("requirement_lock_task") or task_id,
            reason=f"任务结束（{outcome}）",
            scope_key=task.get("lock_scope_key"))
    except Exception as e:  # 释放失败不能影响结果落库的返回值
        logger.warning("释放需求锁失败（task=%s）：%s", task_id, e)

    return {"ok": True, "applied": applied, "duplicate": False,
            "late_upload": late_upload, "conflicts": conflicts}
