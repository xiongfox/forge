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
from ..stage_config import (
    LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID, REFLECTION_GATE_KEY,
    RESEARCH_SECTIONS_KEY, ITERATION_KEY, REFLECTION_HISTORY_KEY, REFLECTION_STALE_KEY,
    REFLECTION_STALLED_KEY, FIX_MODE_KEY, CONFIRM_EXEMPTIONS_KEY, SECTION_FILL_KEY,
)
from ..code_review import REVIEW_STAGE_ID
from ..stage_ledger import ledger_auto_ingest_allowed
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

    session, existing = await run_manager.start(
        requirement_id, stage, provider=provider, model=model,
        mode=mode, shell_cli=shell_cli, codebase_id=codebase_id,
        fix_mode=fix_mode if fix_mode in ("reflection_fix", "section_fill") else None,
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"阶段「{stage}」正在运行中（同一需求同一阶段同一系统不可并发执行），请等待当前运行完成，或刷新后以「订阅」方式续看。")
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
    from ..stage_runners import request_executor_cancel
    cancelled = request_executor_cancel(requirement_id, stage, codebase_id)
    return {"cancelled": cancelled}


# ============ LLM 供应商查询 ============
