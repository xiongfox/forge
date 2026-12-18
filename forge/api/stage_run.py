"""forge · stage_run API 路由（从 server.py 拆分，端点契约不变）

2026-12-16：旧的本地执行通道（`run_manager` + 单阶段 SSE 运行）已下线，
阶段运行统一走 Agent 任务通道：`POST /api/agent/tasks`（type=stage_run）建任务，
执行节点认领后跑，浏览器订阅 `/api/agent/tasks/{id}/stream`。
下列端点保留路由但标记废弃并返回 410，避免外部调用方拿到无头 404：
  POST /api/stage/run/{stage}         （原：启动本机运行，SSE）
  GET  /api/stage/run/{stage}/stream  （原：订阅本机会话事件）
  POST /api/stage/run/{stage}/cancel  （原：取消本机执行器子进程）
`GET /api/stage/run/{stage}/status` 与 `/status/all` 继续保留，但数据源已改为
**只读 Agent 任务表**（与前端订阅同一事实源）。
"""
import logging
from typing import Optional, List, Dict, Any

from fastapi import (
    APIRouter, HTTPException, Query, Request,
)

from .state import orchestrator, state, db
# 建任务 / 去重 / 抢锁 / 任务态的唯一实现都在 agent 模块：并行组与扇出**委托**它，
# 不在这里另写一套「怎么算在跑」——两套判据必然漂移（历史事故：建任务说重复、
# 订阅却找不到任务）。
from .agent import (_ACTIVE_TASK_STATUS, api_create_task, cancel_task_record)
from .deps import (
    _require_requirement_access,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["stage_run"])


def _legacy_gone() -> HTTPException:
    """旧的本地执行通道下线后的统一响应（410 Gone，带迁移指引）。"""
    return HTTPException(status_code=410, detail={
        "code": "legacy_channel_removed",
        "message": ("旧的本地执行通道已下线：请在 Agent 任务通道建任务 "
                    "POST /api/agent/tasks（type=stage_run、requirement_id、stage、"
                    "codebase_id、params），再订阅 GET /api/agent/tasks/{task_id}/stream；"
                    "阶段状态查询仍可用 GET /api/stage/run/{stage}/status。"),
    })


@router.post("/api/stage/run/{stage}", deprecated=True)
async def api_stage_run(stage: str, requirement_id: str = Query(...),
                        provider: Optional[str] = Query(None),
                        model: Optional[str] = Query(None),
                        mode: Optional[str] = Query(None),
                        shell_cli: Optional[str] = Query(None),
                        codebase_id: Optional[str] = Query(None),
                        fix_mode: Optional[str] = Query(None),
                        client_id: Optional[str] = Query(None),
                        request: Request = None):
    """[已废弃] 旧的本地执行通道启动入口 → 410。请改走 Agent 任务通道。"""
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    # 保留访问校验：未授权调用方不应从旧路由拿到任何迁移信息（写端点守卫要求）
    await _require_requirement_access(request, requirement_id)
    raise _legacy_gone()


@router.get("/api/stage/run/{stage}/stream", deprecated=True)
async def api_stage_run_stream(stage: str, requirement_id: str = Query(...),
                               cursor: int = Query(0),
                               codebase_id: Optional[str] = Query(None),
                               client_id: Optional[str] = Query(None),
                               request: Request = None):
    """[已废弃] 旧的本地会话事件流 → 410。请订阅 Agent 任务事件流。"""
    await _require_requirement_access(request, requirement_id)
    raise _legacy_gone()


@router.get("/api/stage/run/{stage}/status")
async def api_stage_run_status(stage: str, requirement_id: str = Query(...),
                               codebase_id: Optional[str] = Query(None),
                               request: Request = None):
    """查询某阶段后台运行状态（只读 Agent 任务表）：供前端决定是否「运行」/「续看」。

    多代码库下按 (需求, 阶段, 系统) 区分，须带 codebase_id 才能命中对应系统。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    return await _stage_run_state(requirement_id, stage, codebase_id)


@router.post("/api/stage/run/{stage}/cancel", deprecated=True)
async def api_stage_run_cancel(stage: str, requirement_id: str = Query(...),
                               codebase_id: Optional[str] = Query(None),
                               request: Request = None):
    """[已废弃] 旧的本地执行器取消端点 → 410。请用 `/api/agent/tasks/{task_id}/cancel`。"""
    await _require_requirement_access(request, requirement_id)
    raise _legacy_gone()


# ============ 阶段间并行：统一走 Agent 任务通道 ============

async def _launch_stage_task(request: Request, requirement_id: str, stage: str,
                             codebase_id: Optional[str], params: Dict[str, Any],
                             *, lock_scope: str = "stage"):
    """把「跑这个阶段」登记成一条 Agent 任务，返回 `(status, extra)`。

    阶段运行（含单阶段运行、并行组、跨系统扇出）一律走这条通道：前端订阅的是
    Agent 任务通道（`GET /api/agent/tasks/{id}/stream`），它只能看见任务表里的东西。
    旧的本地执行通道已下线（三个旧端点返回 410），不要再回退到进程内运行。

    与建任务端点共用同一份实现（去重 / 抢锁 / 落库），只把 409 翻译成逐行状态：
    `locked`（被别人占着，带回文案与持有者）与 `already_running`（本阶段已在跑）。
    """
    try:
        rec = await api_create_task(request, {
            "type": "stage_run",
            "requirement_id": requirement_id,
            "stage": stage,
            "codebase_id": codebase_id or "",
            "params": params or {},
            "lock_scope": lock_scope,
        })
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {}
        if detail.get("code") == "requirement_locked":
            return "locked", {"message": detail.get("message"), "holder": detail.get("holder")}
        if e.status_code == 409:
            return "already_running", {}
        raise
    if rec.get("deduplicated"):
        return "already_running", {"task_id": rec.get("task_id")}
    return "started", {"task_id": rec.get("task_id")}


async def _stage_tasks(requirement_id: str, stage: str,
                       codebase_id: Optional[str]) -> tuple:
    """该 (需求, 阶段, 系统) 的任务：返回 `(进行中的, 最近一条)`。

    查询失败返回 `(None, None)`——状态查询是观测手段，不能因为一次库抖动就把
    「有没有在跑」答错（答错会让前端决定去订阅或不订阅，都是错的动作）。
    """
    try:
        rows = await db.list_agent_tasks(requirement_id=requirement_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("查询阶段任务失败（按无任务处理）: %s", e)
        return None, None
    cb = codebase_id or ""
    mine = [r for r in rows
            if str(r.get("type") or "") == "stage_run"
            and str(r.get("stage") or "") == stage
            and str(r.get("codebase_id") or "") == cb]
    active = next(
        (r for r in mine if str(r.get("status") or "") in _ACTIVE_TASK_STATUS), None)
    return active, (mine[-1] if mine else None)


async def _stage_run_state(requirement_id: str, stage: str,
                           codebase_id: Optional[str]) -> Dict[str, Any]:
    """阶段运行态的**唯一**回答：以 Agent 任务表为唯一数据源。

    与前端订阅同一事实源（`/api/agent/tasks/active`）：旧的本地执行通道会话已下线，
    不再兜底读取进程内 run_manager，避免「任务说 done、会话说 running」两个答案。
    """
    active, latest = await _stage_tasks(requirement_id, stage, codebase_id)
    if active or latest:
        t = active or latest
        return {
            "running": active is not None,
            "status": str(t.get("status") or "") or None,
            "started_at": t.get("claimed_at") or t.get("created_at"),
            "finished_at": t.get("finished_at"),
            "event_count": 0,
            "error": (str(t.get("reason_detail") or "") or None)
            if str(t.get("outcome") or "") in ("failed", "interrupted") else None,
        }
    return {"running": False, "status": None, "started_at": None,
            "finished_at": None, "event_count": 0, "error": None}


# ============ 阶段间并行：跨系统扇出 ============

def _system_label(codebase_id: str, name_by: Dict[str, str]) -> str:
    """系统展示名：已绑定取绑定名；无系统（''）沿用「默认」表述。"""
    return name_by.get(codebase_id) or ("默认（未分系统）" if not codebase_id else codebase_id)


def _task_brief(codebase_id: str, name_by: Dict[str, str], task: Optional[dict],
                active: bool) -> Dict[str, Any]:
    """把一条 Agent 任务压成聚合状态条目；无任务以 idle 呈现。

    前端只认这一份形状；数据源是**跨节点权威**的 Agent 任务表。
    """
    if task is None:
        return {
            "codebase_id": codebase_id or None,
            "name": _system_label(codebase_id, name_by),
            "status": "idle", "running": False, "error": None,
            "started_at": None, "finished_at": None, "event_count": 0,
        }
    outcome = str(task.get("outcome") or "")
    return {
        "codebase_id": codebase_id or None,
        "name": _system_label(codebase_id, name_by),
        "status": str(task.get("status") or "") or "idle",
        "running": bool(active),
        "error": (str(task.get("reason_detail") or "") or None)
        if outcome in ("failed", "interrupted") else None,
        "started_at": task.get("claimed_at") or task.get("created_at"),
        "finished_at": task.get("finished_at"),
        "event_count": 0,
    }


@router.post("/api/stage/run/{stage}/fanout")
async def api_stage_run_fanout(stage: str, requirement_id: str = Query(...),
                               provider: Optional[str] = Query(None),
                               model: Optional[str] = Query(None),
                               mode: Optional[str] = Query(None),
                               shell_cli: Optional[str] = Query(None),
                               fix_mode: Optional[str] = Query(None),
                               codebase_ids: Optional[str] = Query(None),
                               request: Request = None):
    """**并行**在多个绑定系统上启动同一阶段，返回启动明细（JSON，非 SSE）。

    为什么不是 SSE：多系统并行会产生 N 条事件流，若都推给同一个前端视图，正文会互相
    拼接成乱序碎片。正确的消费方式是——本接口只负责「并行把 N 个后台任务跑起来」
    （后台任务本就与连接解耦），前端随后只对**当前聚焦系统**订阅 SSE 看实时正文，
    其余系统的进度走 `/status/all` 聚合状态。

    - 门禁按系统逐个预检：上游未确认的系统**不启动**，在 `blocked` 里带上缺哪个上游
      （同一需求下各系统产出独立，不能因为 A 系统上游没确认就拦住 B 系统）；
    - 显式传 `codebase_ids`（逗号分隔）时只跑其中已绑定的系统；
    - 需求未绑定任何代码库时，回退为单个「无系统」运行（与改造前的单系统口径一致）；
    - 已在运行的 (阶段, 系统) 不重复启动，归入 `already_running`。
    访问权：admin 或该需求的协作人。
    """
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)

    # 有效管道是唯一权威口径：阶段已停用 / 不存在时直接拒绝，避免起一批必然失败的运行
    eff = await orchestrator.effective_pipeline(requirement_id)
    if stage not in eff["stages"]:
        raise HTTPException(
            status_code=400,
            detail=f"阶段「{stage}」不在当前需求的有效管道中（已停用或不存在），无法并行运行。")

    binds = await db.list_codebase_bindings(requirement_id)
    bound_ids = [(b.get("id") or "") for b in binds]
    name_by = {cb: (b.get("name") or cb) for cb, b in zip(bound_ids, binds)}

    wanted = [x.strip() for x in (codebase_ids or "").split(",") if x.strip()]
    if wanted:
        # 只允许已绑定的系统：否则会在不存在 / 已解绑的系统上起空跑
        targets = [x for x in wanted if x in bound_ids]
        if not targets:
            raise HTTPException(
                status_code=400,
                detail="指定的系统均未绑定到该需求：" + "、".join(wanted))
    else:
        # 无绑定 → 单个「无系统」运行；有绑定 → 全部绑定系统并行
        targets = bound_ids or [""]

    started: List[Dict[str, Any]] = []
    already: List[Dict[str, Any]] = []
    locked: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    for cb in targets:
        cb_arg = cb or None
        # 门禁按系统预检（各系统上游产出独立）：未就绪的系统不启动，如实回报缺什么
        states = await state.list_states_for_system(requirement_id, cb_arg)
        gate = await orchestrator.check_gate(
            requirement_id, stage, states, codebase_id=cb_arg, pipeline=eff)
        if not gate.get("ok"):
            missing = list(gate.get("missing") or [])
            blocked.append({
                "codebase_id": cb_arg,
                "name": _system_label(cb, name_by),
                "missing": missing,
                "missing_names": [
                    (eff["stages"].get(m) or {}).get("label")
                    or (eff["stages"].get(m) or {}).get("name", m)
                    for m in missing
                ],
            })
            continue
        # 逐系统登记一条 Agent 任务，由执行节点认领后跑（控制面不执行）。
        # 任务天然并行：互斥锁按「阶段|系统」分键，各系统各持一把。
        params: Dict[str, Any] = {}
        if provider:
            params["provider"] = provider
        if model:
            params["model"] = model
        if mode:
            params["mode"] = mode
        if mode == "shell" and shell_cli:
            params["shell_cli"] = shell_cli
        if fix_mode in ("reflection_fix", "section_fill", "gate_fix"):
            params["fix_mode"] = fix_mode
        status, extra = await _launch_stage_task(
            request, requirement_id, stage, cb_arg, params, lock_scope="stage")
        entry = {"codebase_id": cb_arg, "name": _system_label(cb, name_by)}
        if extra.get("task_id"):
            entry["task_id"] = extra["task_id"]
        if status == "locked":
            # 该系统的锁被别人占着：不启动，并把「谁在跑」如实带回。
            # message 由后端给出（lock_message 唯一实现），前端只显示不拼装。
            entry.update({"message": extra.get("message"), "holder": extra.get("holder")})
            locked.append(entry)
            continue
        (already if status == "already_running" else started).append(entry)

    return {
        "stage": stage,
        "started": started,
        "already_running": already,
        "locked": locked,
        "blocked": blocked,
        "total": len(targets),
    }


@router.get("/api/stage/run/{stage}/status/all")
async def api_stage_run_status_all(stage: str, requirement_id: str = Query(...),
                                   request: Request = None):
    """跨系统聚合运行状态：逐系统给出 running / done / error / blocked / idle。

    前端用它渲染「N 个系统并行跑同一阶段」的进度胶囊，并据此决定是否继续轮询
    （`running=false` 即可停）。已绑定但从未运行过的系统也列出（status=idle），
    保证前端拿到的是**完整**系统清单而不是「有会话的那几个」。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    binds = await db.list_codebase_bindings(requirement_id)
    bound_ids = [(b.get("id") or "") for b in binds]
    name_by = {cb: (b.get("name") or cb) for cb, b in zip(bound_ids, binds)}
    try:
        rows = await db.list_agent_tasks(requirement_id=requirement_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("查询阶段任务失败（按无任务处理）: %s", e)
        rows = []
    by_cb: Dict[str, List[dict]] = {}
    for r in rows:
        if str(r.get("type") or "") != "stage_run":
            continue
        if str(r.get("stage") or "") != stage:
            continue
        by_cb.setdefault(str(r.get("codebase_id") or ""), []).append(r)

    systems: List[Dict[str, Any]] = []
    for cb in bound_ids:
        items = by_cb.get(cb) or []
        active = next(
            (r for r in items if str(r.get("status") or "") in _ACTIVE_TASK_STATUS), None)
        task = active or (items[-1] if items else None)
        systems.append(_task_brief(cb, name_by, task, active is not None))
    # 未绑定的历史记录（解绑后残留 / 无系统共享）也要露出，避免状态凭空消失
    for cb, items in by_cb.items():
        if cb in bound_ids:
            continue
        active = next(
            (r for r in items if str(r.get("status") or "") in _ACTIVE_TASK_STATUS), None)
        systems.append(_task_brief(cb, name_by, active or items[-1], active is not None))
    return {
        "stage": stage,
        "running": any(x["running"] for x in systems),
        "systems": systems,
    }


@router.post("/api/stage/run/{stage}/cancel/all")
async def api_stage_run_cancel_all(stage: str, requirement_id: str = Query(...),
                                   request: Request = None):
    """取消该阶段**所有系统**未结束的运行任务，返回实际被取消的系统列表。

    走 Agent 任务通道：把任务表里的未结束记录置 `cancelled` 并释放需求锁；执行节点
    在下一次心跳收到 `cancelled_tasks` 后取消本地执行（控制面无法直接杀节点进程）。
    已是终态的任务不动。访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    try:
        rows = await db.list_agent_tasks(requirement_id=requirement_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("查询阶段任务失败（按无活动任务处理）: %s", e)
        rows = []
    user = getattr(request.state, "user", None) or {}
    cancelled: List[Optional[str]] = []
    for task in rows:
        if str(task.get("type") or "") != "stage_run":
            continue
        if str(task.get("stage") or "") != stage:
            continue
        if str(task.get("status") or "") not in _ACTIVE_TASK_STATUS:
            continue
        if await cancel_task_record(task, user):
            cancelled.append(task.get("codebase_id") or None)
    return {"cancelled": cancelled, "count": len(cancelled)}


# ============ 阶段间并行：同系统内并行组 ============

@router.post("/api/stage/group/run")
async def api_stage_group_run(requirement_id: str = Query(...),
                              stages: str = Query(...),
                              codebase_id: Optional[str] = Query(None),
                              request: Request = None):
    """在**同一个系统**内并行启动一组阶段（编排里声明为并行的兄弟阶段）。

    与 `/fanout`（同一阶段铺到多个系统）正好正交：这里是「一个系统，多个阶段」。
    会话键本就含 stage，因此同系统并行跑不同阶段天然互不挤占，无需新的调度机制。

    - 只接受**同一并行组**内的阶段：组内成员的上游基座相同、彼此不互为上游，同时启动
      不会出现「A 还没产出、B 却按旧产出往下跑」。跨组混跑会绕过依赖顺序，直接 400。
    - 门禁按阶段逐个预检（同一系统同一份上游），未就绪的如实回报缺哪个上游，不启动。
    - 不传 provider / model / mode：各阶段按「需求覆盖 > 阶段配置 > 全局默认」各自解析，
      组内阶段可以跑不同模型 / 不同执行器。
    - 返回 JSON（非 SSE）：N 条事件流无法同时喂给一个前端视图，正文实时输出请按阶段
      订阅；本接口只负责把任务并行跑起来（后台任务与连接解耦）。
    访问权：admin 或该需求的协作人。
    """
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)

    eff = await orchestrator.effective_pipeline(requirement_id)
    ids: List[str] = []
    for raw in (stages or "").split(","):
        sid = raw.strip()
        if sid and sid not in ids:
            ids.append(sid)
    if len(ids) < 2:
        raise HTTPException(status_code=400, detail="并行组至少需要两个阶段")
    unknown = [s for s in ids if s not in eff["stages"]]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail="以下阶段不在当前需求的有效管道中（已停用或不存在）：" + "、".join(unknown))

    heads = set()
    for sid in ids:
        d = eff["stages"][sid]
        group = d.get("parallel_group") or ""
        if not group:
            # 组首本身不标 parallel（它是被并入的那一方）：只要段内有成员指向它，
            # 它就是该组的 head，同样可以和组内兄弟一起起跑。
            if any((o.get("parallel_group") or "") == sid
                   for o in eff["stages"].values()):
                group = sid
        if not group:
            raise HTTPException(
                status_code=400,
                detail=f"阶段「{d.get('label') or d.get('name') or sid}」未加入任何并行段，"
                       f"不能与其它阶段同时启动")
        heads.add(group)
    if len(heads) != 1:
        raise HTTPException(status_code=400, detail="所选阶段不属于同一并行组")

    cb_arg = codebase_id or None
    states = await state.list_states_for_system(requirement_id, cb_arg)

    rows: List[Dict[str, Any]] = []
    started = blocked = already = locked = 0
    for sid in ids:
        d = eff["stages"][sid]
        gate = await orchestrator.check_gate(
            requirement_id, sid, states, codebase_id=cb_arg, pipeline=eff)
        row: Dict[str, Any] = {
            "stage": sid,
            "name": d.get("label") or d.get("name") or sid,
            "codebase_id": cb_arg,
            "status": "",
            "missing": [],
            "missing_names": [],
        }
        if not gate.get("ok"):
            missing = list(gate.get("missing") or [])
            row["status"] = "blocked"
            row["missing"] = missing
            row["missing_names"] = [
                (eff["stages"].get(m) or {}).get("label")
                or (eff["stages"].get(m) or {}).get("name", m)
                for m in missing
            ]
            blocked += 1
            rows.append(row)
            continue
        try:
            # 组内成员各登记一条 Agent 任务（不传 provider/model：各阶段按
            # 「需求覆盖 > 阶段配置 > 全局默认」各自解析，组内可跑不同模型 / 执行器）。
            # 锁粒度是「阶段|系统」——同层兄弟本来就互为上游的兄弟，各持一把即可并行；
            # 旧实现传 _skip_lock 绕开需求锁，现在不需要绕：锁压根不再按整需求分。
            status, extra = await _launch_stage_task(
                request, requirement_id, sid, cb_arg, {}, lock_scope="stage")
        except HTTPException:
            raise
        if extra.get("task_id"):
            row["task_id"] = extra["task_id"]
        if status == "locked":
            row["status"] = "locked"
            row["locked_by"] = extra.get("holder")
            row["message"] = extra.get("message")
            locked += 1
            rows.append(row)
            continue
        if status == "already_running":
            row["status"] = "already_running"
            already += 1
        else:
            row["status"] = "started"
            started += 1
        rows.append(row)

    return {
        "group": next(iter(heads)),
        "stages": rows,
        "started": started,
        "already_running": already,
        "locked": locked,
        "blocked": blocked,
        "total": len(ids),
    }


# ============ LLM 供应商查询 ============
