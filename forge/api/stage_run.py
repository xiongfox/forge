"""forge · stage_run API 路由（从 server.py 拆分，端点契约不变）"""
import os
import json
import re
import yaml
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
from ..runners import request_executor_cancel
from ..stage_run_manager import RequirementLocked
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

router = APIRouter(tags=["stage_run"])

async def _sse_follow(session, cursor: int = 0, client_id: Optional[str] = None):
    """把后台运行会话的事件流（补发 + 实时）包成 SSE。

    客户端断开只关闭本生成器；后台任务不受影响（在 run_manager 内独立运行）。

    A6：``client_id`` 非空时按客户端去重——同一 id 的新订阅会取消旧订阅（断线重连时
    旧连接常尚未被服务端感知），保证一个前端最多挂一条流，避免正文重复 append 翻倍；
    不同标签页 client_id 不同，仍可各自续看。不传则保持原「多订阅者各自独立」行为。
    """
    # 订阅生命周期（去重 / 取消 / 注销）在 run_manager 层，API 层只做序列化
    async for ev in run_manager.follow_subscription(session, cursor, client_id):
        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"




@router.post("/api/stage/run/{stage}")
async def api_stage_run(stage: str, requirement_id: str = Query(...),
                        provider: Optional[str] = Query(None),
                        model: Optional[str] = Query(None),
                        mode: Optional[str] = Query(None),
                        shell_cli: Optional[str] = Query(None),
                        codebase_id: Optional[str] = Query(None),
                        fix_mode: Optional[str] = Query(None),
                        client_id: Optional[str] = Query(None),
                        request: Request = None):
    """启动某阶段运行（SSE 流式）。

    - 若该 (需求, 阶段, 系统) 已在后台运行中 → 409（前端应改走订阅接口续看，避免双跑）；
      不同系统（codebase_id）可各自并行运行同一阶段，互不挤占；
    - 否则启动独立后台任务（与连接解耦：页面切换 / 刷新 / 关闭都不影响执行与落库），
      本响应仅订阅并转发该任务的事件流。

    mode / shell_cli：指定执行模式（self 自研 / shell 执行器）与执行器 CLI（claude）；
    缺省按 需求覆盖 > 阶段配置 > 默认 解析（见 StageOrchestrator._effective_mode）。
    fix_mode="reflection_fix"：修复性重跑，注入上一轮反思未达标项 + 上一轮产出（反思闭环 F1）。
    client_id：可选的前端标签页标识，同一 id 的重复订阅会替换旧流（A6 去重）。
    访问权：admin 或该需求的协作人。
    """
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)

    try:
        session, existing = await run_manager.start(
            requirement_id, stage, provider=provider, model=model,
            mode=mode, shell_cli=shell_cli, codebase_id=codebase_id,
            fix_mode=fix_mode if fix_mode in ("reflection_fix", "section_fill") else None,
            _user=(getattr(request.state, "user", None) or {}).get("id"),
        )
    except RequirementLocked as e:
        # 需求被别人占着：本机没有可订阅的会话，只能等或由管理员释放。
        # detail 用**结构体**（而不是纯字符串）：前端必须区分两类 409——
        #   requirement_locked → 停手并显示占用条（本机无从订阅，切订阅只会 404 静默）；
        #   stage_running      → 改走 GET /stream 续看本机那次运行。
        # 旧实现把两者都编码成 409，前端只能「一律当已在跑」去订阅，撞上跨节点占用时
        # 表现为「点了运行什么也没发生」。
        raise HTTPException(status_code=409, detail={
            "code": "requirement_locked",
            "message": e.message(),
            "holder": e.holder,
            "requirement_id": requirement_id,
        })
    if existing:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "stage_running",
                "message": f"阶段「{stage}」正在运行中（同一需求同一阶段同一系统不可并发执行），"
                           f"请等待当前运行完成，或刷新后以「订阅」方式续看。",
            })
    return StreamingResponse(_sse_follow(session, 0, client_id), media_type="text/event-stream")




@router.get("/api/stage/run/{stage}/stream")
async def api_stage_run_stream(stage: str, requirement_id: str = Query(...),
                               cursor: int = Query(0),
                               codebase_id: Optional[str] = Query(None),
                               client_id: Optional[str] = Query(None),
                               request: Request = None):
    """订阅（重连）某阶段的后台运行事件流：从 cursor 补发缓冲事件并实时续看。

    用于页面刷新 / 关闭后重新打开、或断线重连；若该 (需求, 阶段, 系统) 无会话
    （从未运行 / 已清理）返回 404。client_id 与启动接口一致，用于替换同一客户端的
    残留订阅，避免双流并存。访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    session = run_manager.get_session(requirement_id, stage, codebase_id)
    if not session:
        raise HTTPException(status_code=404, detail="该阶段当前没有进行中的运行会话")
    return StreamingResponse(_sse_follow(session, cursor, client_id), media_type="text/event-stream")




@router.get("/api/stage/run/{stage}/status")
async def api_stage_run_status(stage: str, requirement_id: str = Query(...),
                               codebase_id: Optional[str] = Query(None),
                               request: Request = None):
    """查询某阶段后台运行状态：供前端决定是否「启动」还是「订阅续看」。

    多代码库下会话按 (需求, 阶段, 系统) 区分，须带 codebase_id 才能命中对应系统
    的运行会话。访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    session = run_manager.get_session(requirement_id, stage, codebase_id)
    if not session:
        return {"running": False, "status": None, "started_at": None,
                "event_count": 0, "error": None}
    return {
        "running": session.status == "running",
        "status": session.status,
        "started_at": session.started_at,
        "event_count": len(session.events),
        "error": session.error,
    }




@router.post("/api/stage/run/{stage}/cancel")
async def api_stage_run_cancel(stage: str, requirement_id: str = Query(...),
                               codebase_id: Optional[str] = Query(None),
                               request: Request = None):
    """显式取消某阶段正在运行的执行器子进程（F7 取消钩子）。

    与连接解耦：页面切换 / 刷新 / 关闭**不会**自动杀进程（后台运行照常完成落库）；
    只有用户主动点「停止」才终止执行器子进程。当前仅对执行器(shell)路径有效
    （自研 self 路径是单条 HTTP 流式请求，无长驻子进程，取消意义有限）。
    返回 ``cancelled``：True 表示确有运行中的执行器并已发终止信号；False 表示该阶段
    当前没有可取消的执行器（可能已结束 / 走自研路径 / 本就不在运行）。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    cancelled = request_executor_cancel(requirement_id, stage, codebase_id)
    return {"cancelled": cancelled}


# ============ 阶段间并行：跨系统扇出 ============

def _system_label(codebase_id: str, name_by: Dict[str, str]) -> str:
    """系统展示名：已绑定取绑定名；无系统（''）沿用「默认」表述。"""
    return name_by.get(codebase_id) or ("默认（未分系统）" if not codebase_id else codebase_id)


def _session_brief(codebase_id: str, name_by: Dict[str, str], session) -> Dict[str, Any]:
    """把运行会话压成聚合状态条目；无会话（从未运行 / 已清理）以 idle 呈现。"""
    if session is None:
        return {
            "codebase_id": codebase_id or None,
            "name": _system_label(codebase_id, name_by),
            "status": "idle", "running": False, "error": None,
            "started_at": None, "finished_at": None, "event_count": 0,
        }
    return {
        "codebase_id": codebase_id or None,
        "name": _system_label(codebase_id, name_by),
        "status": session.status, "running": session.status == "running",
        "error": session.error,
        "started_at": session.started_at, "finished_at": session.finished_at,
        "event_count": len(session.events),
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
        try:
            _session, existing = await run_manager.start(
                requirement_id, stage, provider=provider, model=model,
                mode=mode, shell_cli=shell_cli, codebase_id=cb_arg,
                fix_mode=fix_mode if fix_mode in ("reflection_fix", "section_fill") else None,
                _user=(getattr(request.state, "user", None) or {}).get("id"),
            )
        except RequirementLocked as e:
            # 该系统的锁被别人占着：不启动，并把「谁在跑」如实带回。
            # message 由后端给出（lock_message 唯一实现），前端只显示不拼装。
            locked.append({"codebase_id": cb_arg,
                           "name": _system_label(cb, name_by),
                           "message": e.message(),
                           "holder": e.holder})
            continue
        entry = {"codebase_id": cb_arg, "name": _system_label(cb, name_by)}
        (already if existing else started).append(entry)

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
    sessions = run_manager.stage_sessions(requirement_id, stage)

    systems: List[Dict[str, Any]] = []
    for cb in bound_ids:
        systems.append(_session_brief(cb, name_by, sessions.get(cb)))
    # 未绑定的历史会话（如解绑后残留 / 无系统共享记录）也要露出，避免状态凭空消失
    for cb, session in sessions.items():
        if cb not in bound_ids:
            systems.append(_session_brief(cb, name_by, session))
    return {
        "stage": stage,
        "running": any(x["running"] for x in systems),
        "systems": systems,
    }


@router.post("/api/stage/run/{stage}/cancel/all")
async def api_stage_run_cancel_all(stage: str, requirement_id: str = Query(...),
                                   request: Request = None):
    """取消该阶段**所有系统**正在运行的执行器子进程，返回实际被取消的系统列表。

    与单系统取消同口径：只对执行器（shell）路径的长驻子进程发 SIGTERM；自研（self）
    路径是单条 HTTP 流式请求，没有可独立终止的子进程，故不会出现在返回列表里。
    访问权：admin 或该需求的协作人。
    """
    await _require_requirement_access(request, requirement_id)
    cancelled: List[Optional[str]] = []
    for cb in run_manager.stage_sessions(requirement_id, stage):
        if request_executor_cancel(requirement_id, stage, cb or None):
            cancelled.append(cb or None)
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
            _session, existing = await run_manager.start(
                requirement_id, sid, codebase_id=cb_arg, _skip_lock=True)
        except RequirementLocked as e:  # 防御：_skip_lock 分支本不该抛
            row["status"] = "locked"
            row["locked_by"] = e.holder
            row["message"] = e.message()
            locked += 1
            rows.append(row)
            continue
        if existing:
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
