"""forge · Agent 通道 API（控制面 ↔ 执行节点）

两条路径前缀刻意分开，避免「同一个 URL 用两种身份」的歧义：

- `/api/agent/node/*`  —— **只有节点令牌能进**（拉任务 / 取快照 / 上报事件 / 提交结果 / 心跳）；
- `/api/agent/*`       —— 浏览器用户（管理员登记节点、用户发起任务、查看任务与门禁结论）。

节点令牌的权限是**闭集**：读快照、认领任务、写事件、提交结果、心跳。
它**不能**改需求 / 模板 / 角色 / 用户，也读不到别的节点的任务——这些不是靠文档约定，
而是这个文件里根本没有对应端点。

令牌明文只在登记时返回一次，库里存的是 sha256 哈希：库被读走也拿不到可用凭据。
"""

import asyncio
import hashlib
import logging
import secrets
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response

from .deps import _require_admin, _require_requirement_access
from fastapi.responses import PlainTextResponse
from .state import db, orchestrator, state
from ..agent_result import ResultConflict, ResultScopeError, apply_result
from ..agent_snapshot import build_snapshot, compute_config_version, execution_id_for
from ..doc_meta import doc_meta_from_revision, render_export
from ..stage_run_manager import lock_message
from ..store.common import norm_mid
from ..store.db_agent import TASK_TYPES
from ..store.runs_store import new_attempt_no

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agent"])

# 租约时长：要给「一次长阶段运行」留够余量。取 30 分钟——阶段运行常见十几分钟，
# 心跳会持续续租（见 heartbeat），所以这个值实际是「多久没心跳就判定节点失联」。
LEASE_SECONDS = 1800
# 租约扫描节流：认领循环每 1.5s 一轮，若每轮都全表扫 agent_tasks 会白烧 CPU
_SWEEP_INTERVAL = 15.0
_last_sweep = 0.0

# 需求锁 TTL：与任务租约同一个值。两个独立定时器必然漂移，
# 表现出来就是「任务还在跑，锁先过期被别人抢走」。
LOCK_SECONDS = LEASE_SECONDS

# 仍在执行中的任务状态（用于「同需求同阶段去重」：重复点击不该起两条）
_ACTIVE_TASK_STATUS = ("pending", "claimed", "running")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _require_node(request: Request) -> dict:
    """节点身份校验（节点令牌 → 节点记录）。

    与用户会话**完全分离**：节点令牌不是 session，不进 `_session_cache`，
    也不会被当成用户（`request.state.user` 保持未设置）。
    """
    token = request.headers.get("x-forge-node-token") or ""
    if not token:
        raise HTTPException(status_code=401, detail="缺少节点令牌（X-Forge-Node-Token）")
    node = await db.get_agent_node_by_token_hash(_hash_token(token))
    if node is None:
        raise HTTPException(status_code=401, detail="节点令牌无效或已被吊销")
    request.state.node = node
    return node


def _node_id(node: dict) -> str:
    return str(node.get("node_id") or node.get("id") or "").split(":", 1)[-1]


def _split_task_id(task_id: str) -> str:
    return str(task_id or "").split(":", 1)[-1]


async def _load_owned_task(task_id: str, node_id: str) -> dict:
    """取任务并校验租约归属：节点只能读写自己持有的任务。"""
    task = await db.get_agent_task(_split_task_id(task_id))
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    owner = str(task.get("lease_owner") or "")
    if owner and owner != node_id:
        raise HTTPException(status_code=403, detail="该任务由其它节点持有")
    if not owner:
        raise HTTPException(status_code=409, detail="任务尚未被认领，请先通过拉取接口认领")
    return task


# ===========================================================================
# 管理员：节点登记 / 查看 / 吊销
# ===========================================================================
@router.post("/api/agent/nodes")
async def api_register_node(request: Request, body: Dict[str, Any] = Body(...)):
    """登记一个执行节点。返回的 `node_token` **只显示一次**，请立即写入节点本地配置。"""
    user = _require_admin(request)
    label = str(body.get("label") or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="需要 label（用于在界面上区分机器）")
    node_id = body.get("node_id") or f"node_{secrets.token_hex(6)}"
    if await db.get_agent_node(node_id) is not None:
        raise HTTPException(status_code=409, detail=f"节点 id 已存在：{node_id}")
    token = f"fna_{secrets.token_urlsafe(24)}"
    # 归属人决定产出署名里的「执行人」。默认登记人自己；管理员可代他人登记
    # （比如给同事的机器开节点），此处只接受已存在的用户名。
    owner_user = body.get("owner_user") or (user or {}).get("id")
    rec = await db.create_agent_node(
        node_id, label, _hash_token(token), created_by=(user or {}).get("id"),
        owner_user=owner_user)
    return {**rec, "node_token": token,
            "note": "令牌仅本次返回，请立即保存到节点本地（~/.forge/node.yaml）"}


@router.get("/api/agent/nodes")
async def api_list_nodes(request: Request):
    """节点清单（不含令牌哈希）：用于界面提示「哪台机器能跑」。"""
    _require_admin(request)
    rows = await db.list_agent_nodes()
    for r in rows:
        r.pop("token_hash", None)
    return {"nodes": rows}


@router.delete("/api/agent/nodes/{node_id}")
async def api_revoke_node(node_id: str, request: Request):
    """吊销节点：置 revoked，令牌立即失效（无缓存窗口）。"""
    _require_admin(request)
    ok = await db.revoke_agent_node(_split_task_id(node_id))
    if not ok:
        raise HTTPException(status_code=404, detail=f"节点不存在：{node_id}")
    return {"ok": True, "node_id": node_id, "status": "revoked"}


# ===========================================================================
# 节点通道
# ===========================================================================
@router.post("/api/agent/node/heartbeat")
async def api_node_heartbeat(request: Request, body: Dict[str, Any] = Body(default=None)):
    """心跳 + 能力上报。

    能力（可用 CLI / 已映射的代码库）**只用于界面提示**，不参与任何门禁判定：
    「这台机器能不能跑」由节点自己在执行前判断，控制面只展示事实（B1/B2）。
    """
    node = await _require_node(request)
    node_id = _node_id(node)
    body = body or {}
    await db.touch_agent_node(node_id, body.get("capabilities"))
    # 心跳顺带续租：长阶段运行期间节点一直有心跳，不该被判失联
    await db.renew_agent_lease(node_id, LEASE_SECONDS)
    # 需求锁与任务租约同一份心跳、同一个 TTL：分两个定时器必然漂移，
    # 结果是「任务还在跑，锁先过期被别人抢走」
    await db.renew_requirement_locks_for_node(node_id, LOCK_SECONDS)
    return {"ok": True, "node_id": node_id,
            "server_time": datetime.now().isoformat(), "lease_seconds": LEASE_SECONDS}


@router.get("/api/agent/node/tasks")
async def api_node_claim(request: Request, wait: int = Query(0, ge=0, le=25)):
    """认领一条待执行任务（**拉取即认领**，服务端当场写租约）。

    `wait>0` 时做长轮询：最多等这么多秒，期间每 1.5s 试一次，没有就返回 204。
    为什么不做 WebSocket 推送：节点是纯 CLI 进程，保持长连接会引入重连与心跳风暴；
    单向下行的增量语义用「长轮询 + 租约」足够，且断线只是一个 204。
    """
    node = await _require_node(request)
    node_id = _node_id(node)

    global _last_sweep
    deadline = time.monotonic() + max(0, int(wait))
    while True:
        if time.monotonic() - _last_sweep >= _SWEEP_INTERVAL:
            _last_sweep = time.monotonic()
            try:
                await db.expire_agent_tasks()
                await db.expire_requirement_locks()
            except Exception as e:  # 扫描失败不能挡住正常认领
                logger.warning("租约扫描失败（继续认领）: %s", e)
        task = await db.claim_next_agent_task(node_id, LEASE_SECONDS)
        if task is not None:
            return {
                "task_id": _split_task_id(task.get("id") or task.get("task_id")),
                "type": task.get("type"),
                "requirement_id": task.get("requirement_id"),
                "stage": task.get("stage"),
                "codebase_id": task.get("codebase_id"),
                "attempt_no": task.get("attempt_no"),
                "config_version": task.get("config_version"),
                "lease_owner": task.get("lease_owner"),
                "lease_expires_at": task.get("lease_expires_at"),
                "params": task.get("params") or {},
            }
        if time.monotonic() >= deadline:
            return Response(status_code=204)
        await asyncio.sleep(1.5)


@router.get("/api/agent/node/tasks/{task_id}/snapshot")
async def api_task_snapshot(task_id: str, request: Request):
    """取本次执行的全部输入（一次拿全，之后执行期不再读服务端）。"""
    node = await _require_node(request)
    task = await _load_owned_task(task_id, _node_id(node))
    try:
        snapshot = await build_snapshot(db, task)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    # 配置版本在快照上冻结一次：重取快照（断线重试）必须拿到同一版本，
    # 否则一次运行可能用两版配置
    version = task.get("config_version") or snapshot.get("config_version")
    if version and task.get("config_version") != version:
        await db.update_agent_task(_split_task_id(task_id), {"config_version": version})
    snapshot["config_version"] = version
    if str(task.get("status") or "") in ("claimed",):
        await db.update_agent_task(_split_task_id(task_id),
                                   {"status": "running", "started_at": datetime.now().isoformat()})
    return snapshot


@router.post("/api/agent/node/tasks/{task_id}/events")
async def api_task_events(task_id: str, request: Request, body: Dict[str, Any] = Body(...)):
    """上报一批运行事件（**一批一行**，不是一条一行）。

    为什么必须成批：推理模型的 thought + content 双流 70 秒就能产生 5000+ 条事件
    （`stage_run_manager` 的 5000 条上限就是为那次事故设的）。逐条出网会让
    一次运行产生数千次 HTTP + 数千行写库，写放大直接压垮控制面。
    """
    node = await _require_node(request)
    task = await _load_owned_task(task_id, _node_id(node))
    execution_id = str(body.get("execution_id") or execution_id_for(task))
    events: List[dict] = body.get("events") or []
    if not events:
        return {"accepted_seq": 0, "accepted": 0}
    batch_no = body.get("batch_no")
    if batch_no is None:
        raise HTTPException(status_code=400, detail="需要 batch_no（批次序号，从 1 递增）")
    seqs = [int(e.get("seq") or 0) for e in events]
    await db.append_run_events(
        execution_id, int(batch_no), min(seqs), max(seqs), events,
        bool(body.get("terminal")))
    return {"accepted_seq": max(seqs), "accepted": len(events)}


@router.post("/api/agent/node/tasks/{task_id}/result")
async def api_task_result(task_id: str, request: Request, body: Dict[str, Any] = Body(...)):
    """提交执行结果（原子写回 + 幂等）。

    - 同一 `execution_id` 重传 → 幂等接受，不重复落库；
    - 任务已终态且来自另一次执行 → 409（说明有两个执行体在写同一任务）；
    - 租约超时被判 `interrupted` 后结果才到 → `late_upload=true` 接受并收敛。
    """
    node = await _require_node(request)
    task = await _load_owned_task(task_id, _node_id(node))
    try:
        return await apply_result(db, task, body)
    except ResultScopeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ResultConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ===========================================================================
# 用户侧：发起任务 / 查看任务 / 门禁结论
# ===========================================================================
@router.post("/api/agent/tasks")
async def api_create_task(request: Request, body: Dict[str, Any] = Body(...)):
    """为一个本地操作建任务（不执行）。阶段运行以外的 5 类操作也走这里。

    服务端**不判断能不能跑**：绑定路径是否有效、分支是否对、CLI 是否就绪，
    只有执行节点知道。这里只校验「请求本身合法」（类型 / 需求 / 权限）。

    但它必须管两件**跨节点**的事，否则并发一定出事：

    1. **同需求同阶段去重**——重复点击 / 两个标签页都点运行，不该起两条任务；
    2. **需求级互斥锁**——两个人各点一次运行，会生成两个不同 task_id 被两台机器领走，
       产出互相覆盖。锁在这里抢（不是认领时），因为「谁先点了运行」才是意图顺序。
    """
    task_type = str(body.get("type") or "")
    if task_type not in TASK_TYPES:
        raise HTTPException(status_code=400,
                            detail=f"type 必须是 {sorted(TASK_TYPES)} 之一")
    requirement_id = str(body.get("requirement_id") or "")
    if not requirement_id:
        raise HTTPException(status_code=400, detail="需要 requirement_id")
    await _require_requirement_access(request, requirement_id)

    stage = str(body.get("stage") or "")
    codebase_id = str(body.get("codebase_id") or "")
    if task_type == "stage_run" and not stage:
        raise HTTPException(status_code=400, detail="stage_run 需要 stage")

    # ① 去重：已有同 (类型, 阶段, 系统) 的在跑任务就返回它，不新建
    dup = await _find_active_task(requirement_id, task_type, stage, codebase_id)
    if dup is not None:
        logger.info("任务去重：%s/%s/%s 已在进行中（%s）",
                    requirement_id, stage, codebase_id, dup.get("task_id"))
        return {**dup, "deduplicated": True}

    overrides = await db.list_stage_overrides(requirement_id) or {}
    custom = await db.list_custom_stages(requirement_id) or []
    templates_raw = await db.list_stage_templates() or []
    templates = {str(t.get("stage_id") or t.get("id") or ""): t for t in templates_raw}

    # ② 抢需求锁。默认整需求串行；多系统确需并行时由调用方显式声明 lock_scope=codebase
    # （不让 UI 猜——猜错的代价是一次静默覆盖）。
    lock_scope = str(body.get("lock_scope") or "requirement")
    scope_key = codebase_id if lock_scope == "codebase" else ""
    user = getattr(request.state, "user", None) or {}
    task_id = new_attempt_no()
    lock = await db.acquire_requirement_lock(
        requirement_id, task_id, user=user.get("id"), stage=stage,
        ttl_seconds=LOCK_SECONDS, scope_key=scope_key)
    if not lock.get("acquired"):
        holder = lock.get("holder") or {}
        raise HTTPException(status_code=409, detail={
            "code": "requirement_locked",
            "message": _lock_message(holder),
            "holder": holder,
        })

    try:
        rec = await db.create_agent_task(task_id, {
            "type": task_type,
            "requirement_id": requirement_id,
            "stage": stage,
            "codebase_id": codebase_id,
            "attempt_no": task_id,
            "params": body.get("params") or {},
            "config_version": compute_config_version(
                None, overrides, custom, templates),
            "created_by": user.get("id"),
            "lock_scope_key": scope_key,
        })
    except Exception:
        # 建任务失败必须把锁放掉，否则需求会被一条不存在的任务锁住 30 分钟
        await db.release_requirement_lock(requirement_id, task_id=task_id,
                                          scope_key=scope_key, reason="建任务失败")
        raise
    return rec


def _lock_message(holder: Dict[str, Any]) -> str:
    """锁占用文案：**委托** `stage_run_manager.lock_message`，不在此另写一份。

    同一条事实（谁在何时何机占着需求）有 4 处出口，各写一份文案必然漂移：
    历史上单机通道说「当前在 本机」、Agent 通道说「尚未被节点认领」，同锁不同话。
    这里保留函数名只是为了让既有调用点与测试不用改。
    """
    return lock_message(holder)


async def _find_active_task(requirement_id: str, task_type: str, stage: str,
                            codebase_id: str) -> Optional[dict]:
    """同一 (需求, 类型, 阶段, 系统) 是否已有进行中的任务。"""
    try:
        rows = await db.list_agent_tasks(requirement_id=requirement_id)
    except Exception as e:
        logger.warning("去重查询失败（继续新建）：%s", e)
        return None
    for r in rows:
        if str(r.get("status") or "") not in _ACTIVE_TASK_STATUS:
            continue
        if str(r.get("type") or "") != task_type:
            continue
        if str(r.get("stage") or "") != stage:
            continue
        if str(r.get("codebase_id") or "") != codebase_id:
            continue
        return r
    return None


@router.get("/api/agent/tasks")
async def api_list_tasks(request: Request, requirement_id: Optional[str] = Query(None),
                         status: Optional[str] = Query(None),
                         limit: int = Query(50, ge=1, le=500)):
    """任务清单（用户视角）。requirement_id 给定时校验协作权限。"""
    if requirement_id:
        await _require_requirement_access(request, requirement_id)
    elif not getattr(request.state, "user", None):
        raise HTTPException(status_code=401, detail="未登录")
    rows = await db.list_agent_tasks(status=status, requirement_id=requirement_id, limit=limit)
    return {"tasks": rows}


@router.get("/api/agent/tasks/{task_id}")
async def api_get_task(task_id: str, request: Request):
    task = await db.get_agent_task(_split_task_id(task_id))
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    await _require_requirement_access(request, task.get("requirement_id"))
    return task


@router.get("/api/agent/tasks/{task_id}/events")
async def api_task_events_read(task_id: str, request: Request,
                               after_seq: int = Query(0, ge=0)):
    """按 seq 增量读事件（浏览器断线重连按 cursor 补发就是走这条）。"""
    task = await db.get_agent_task(_split_task_id(task_id))
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    await _require_requirement_access(request, task.get("requirement_id"))
    execution_id = task.get("execution_id") or execution_id_for(task)
    events = await db.list_run_events(execution_id, after_seq)
    return {"execution_id": execution_id, "events": events,
            "status": task.get("status"), "outcome": task.get("outcome")}


@router.get("/api/agent/gate-results")
async def api_gate_results(request: Request, requirement_id: str = Query(...)):
    """门禁结论（**只读结论，不做再计算**）。

    三态由前端按「有无记录 / passed」区分：
    - 有记录且 passed → 可确认；
    - 有记录但未通过 → 有阻塞（展示 blockers 原文）；
    - 无记录 → **环境未验证**（不能渲染成绿色，也不能说「通过」）。
    """
    await _require_requirement_access(request, requirement_id)
    rows = await db.list_gate_results(requirement_id)
    return {"requirement_id": norm_mid(requirement_id), "results": rows}


# ===========================================================================
# 取消 / 需求锁
# ===========================================================================
@router.post("/api/agent/tasks/{task_id}/cancel")
async def api_cancel_task(task_id: str, request: Request):
    """取消一个尚未结束的任务，并释放它持有的需求锁。

    边界要说清：**控制面无法杀掉节点上的进程**（没有反向控制通道）。这里做的是
    「宣布这次执行作废 + 放开锁」，节点随后交上来的结果会因 execution_id 已被占位
    走幂等分支（不落产出）。想让节点真的停下来，得在节点侧杀进程——UI 文案不要
    承诺「已停止」。
    """
    tid = _split_task_id(task_id)
    task = await db.get_agent_task(tid)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    await _require_requirement_access(request, task.get("requirement_id"))
    user = getattr(request.state, "user", None) or {}

    status = str(task.get("status") or "")
    if status in ("done", "failed", "blocked", "cancelled", "interrupted"):
        return {"ok": True, "status": status, "already_terminal": True}

    now = datetime.now().isoformat()
    # 占位 execution_id：迟到结果因此走「同一执行重传 → 幂等接受、不落库」，
    # 节点不会陷入无限重传，产出也不会在取消后偷偷写进来
    await db.update_agent_task(tid, {
        "status": "cancelled",
        "outcome": "cancelled",
        "execution_id": str(task.get("attempt_no") or tid),
        "finished_at": now,
        "reason_detail": f"{user.get('username') or '用户'} 于 {now[:19].replace('T', ' ')} 取消；"
                         f"节点上的进程可能仍在运行，其结果不会被写入",
        "cancelled_by": user.get("id"),
    })
    await db.release_requirement_lock(
        task.get("requirement_id"), task_id=tid,
        scope_key=task.get("lock_scope_key"), reason="用户取消")
    return {"ok": True, "status": "cancelled"}


@router.get("/api/agent/locks")
async def api_list_locks(request: Request, requirement_id: Optional[str] = Query(None)):
    """当前占用情况（谁在跑哪个需求 / 阶段 / 机器，什么时候开始，何时过期）。"""
    if requirement_id:
        await _require_requirement_access(request, requirement_id)
    elif not getattr(request.state, "user", None):
        raise HTTPException(status_code=401, detail="未登录")
    rows = await db.list_requirement_locks(requirement_id)
    active = [r for r in rows if str(r.get("status") or "") == "active"]
    # 占用说明由后端生成（`lock_message` 是这句话的唯一实现）：
    # 让前端「只显示、不拼装」，否则同一条事实在 UI / 409 / 扇出明细里会有三种措辞。
    for r in active:
        r["message"] = lock_message(r)
    return {"locks": active, "all": rows}


@router.delete("/api/agent/locks/{requirement_id}")
async def api_force_release_lock(requirement_id: str, request: Request,
                                 scope_key: str = Query(""),
                                 reason: str = Query(None)):
    """管理员强制释放需求锁（节点失联、用户误操作时唯一的出路）。

    这是唯一会「解开别人正在跑的任务」的操作，因此只给 admin，并写审计字段
    （谁放的、为什么）。普通释放走结果提交 / 取消，不需要这个端点。
    """
    user = _require_admin(request)
    ok = await db.force_release_requirement_lock(
        requirement_id, by_user=(user or {}).get("username") or (user or {}).get("id"),
        reason=reason, scope_key=scope_key or None)
    if not ok:
        raise HTTPException(status_code=409, detail="没有可释放的锁（可能已过期或已释放）")
    return {"ok": True, "requirement_id": norm_mid(requirement_id)}


# ===========================================================================
# 产出历史（不可变版本链）：列表 / 详情 / 采用 / 导出
# ===========================================================================
@router.get("/api/agent/revisions")
async def api_list_revisions(request: Request, requirement_id: str = Query(...),
                             stage: str = Query(...),
                             codebase_id: Optional[str] = Query(None),
                             with_content: bool = Query(False)):
    """某 (需求, 阶段, 系统) 的版本列表。

    默认**不返回正文**：一版几十 KB、一个阶段几十版，列表接口带上全文会让
    「打开阶段卡片」变成一次 MB 级传输。要正文走 `/{revision_no}` 或 `with_content=true`。
    """
    await _require_requirement_access(request, requirement_id)
    rows = await db.list_stage_revisions(requirement_id, stage, codebase_id or "")
    current = next((r for r in reversed(rows) if str(r.get("status") or "") == "current"), None)
    if not with_content:
        for r in rows:
            r.pop("content", None)
    return {
        "requirement_id": norm_mid(requirement_id),
        "stage": stage,
        "codebase_id": codebase_id or "",
        "revisions": rows,
        "count": len(rows),
        "current_revision_no": (current or {}).get("revision_no"),
    }


@router.get("/api/agent/revisions/export", response_class=PlainTextResponse)
async def api_export_revision(request: Request, requirement_id: str = Query(...),
                              stage: str = Query(...),
                              codebase_id: Optional[str] = Query(None),
                              revision_no: Optional[int] = Query(None)):
    """导出为带署名与变更记录的 Markdown（front-matter + 末尾变更表）。

    正文一个字不改，元信息全在头部与表格里——既能直接交付，也能被脚本按
    front-matter 解析出「谁在哪个节点、用哪个模型跑的」。
    """
    await _require_requirement_access(request, requirement_id)
    cb = codebase_id or ""
    rows = await db.list_stage_revisions(requirement_id, stage, cb)
    if not rows:
        raise HTTPException(status_code=404, detail="该阶段还没有任何版本")
    if revision_no is None:
        target = next((r for r in reversed(rows) if str(r.get("status") or "") == "current"), rows[-1])
    else:
        target = next((r for r in rows if int(r.get("revision_no") or 0) == int(revision_no)), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"版本 r{revision_no} 不存在")

    req = await db.get_requirement(requirement_id) or {}
    meta = doc_meta_from_revision(
        target, requirement_id=norm_mid(requirement_id),
        requirement_name=req.get("name"), stage_id=stage, codebase_id=cb)
    text = render_export(target.get("content") or "", rows, meta)

    from urllib.parse import quote
    name = f"{req.get('name') or norm_mid(requirement_id)}-{stage}-r{target.get('revision_no')}.md"
    return PlainTextResponse(
        text, media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@router.get("/api/agent/revisions/{revision_no}")
async def api_get_revision(revision_no: int, request: Request,
                           requirement_id: str = Query(...),
                           stage: str = Query(...),
                           codebase_id: Optional[str] = Query(None)):
    """单版详情（含正文）：用于版本对比与「看看上一版写了什么」。"""
    await _require_requirement_access(request, requirement_id)
    rev = await db.get_stage_revision(requirement_id, stage, codebase_id or "", revision_no)
    if rev is None:
        raise HTTPException(status_code=404, detail=f"版本 r{revision_no} 不存在")
    return rev


@router.post("/api/agent/revisions/{revision_no}/adopt")
async def api_adopt_revision(revision_no: int, request: Request,
                             requirement_id: str = Query(...),
                             stage: str = Query(...),
                             codebase_id: Optional[str] = Query(None)):
    """采用某一历史版本：把它设为 current，并让 `draft_content` 跟随。

    为什么采用后状态回到 `draft` 而不是保持 `confirmed`：产出的正文变了，
    之前的确认是对旧正文的确认。保持 confirmed 等于「确认了一份没人看过的文档」。
    下游 stale 传导与人工编辑同口径（都由 `mark_downstream_stale` 负责）。
    """
    await _require_requirement_access(request, requirement_id)
    cb = codebase_id or ""
    rows = await db.list_stage_revisions(requirement_id, stage, cb)
    target = next((r for r in rows if int(r.get("revision_no") or 0) == int(revision_no)), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"版本 r{revision_no} 不存在")
    user = getattr(request.state, "user", None) or {}

    for r in rows:
        if r["id"] == target["id"]:
            if str(r.get("status") or "") != "current":
                await db.set_revision_status(r["id"], "current",
                                             note=f"由 {user.get('username') or ''} 采用")
        elif str(r.get("status") or "") == "current":
            await db.set_revision_status(r["id"], "superseded",
                                         note=f"被 r{revision_no} 取代")

    now = datetime.now().isoformat()
    st = await state.get_state(requirement_id, stage, cb) or {}
    st.update({
        "requirement_id": norm_mid(requirement_id),
        "stage_id": stage,
        "codebase_id": cb,
        "status": "draft",
        "draft_content": target.get("content") or "",
        "confirmed_content": None,
        # 正文变了 → 旧反思不再代表当前产出，确认门会要求先重新反思（与人工编辑同口径）
        "reflection_stale": True,
        "last_revision_no": revision_no,
        "last_doc_hash": target.get("content_hash"),
        "last_actor": target.get("actor_user"),
        "last_actor_label": target.get("actor_label"),
        "last_node": target.get("actor_node"),
        "last_node_label": target.get("node_label"),
        "last_model": target.get("model"),
        "last_run_id": target.get("execution_id"),
        "last_revision_at": target.get("created_at"),
        "adopted_by": user.get("id"),
        "adopted_at": now,
        "updated_at": now,
    })
    for k in ("stale", "stale_from", "stale_at", "last_actor_note"):
        st.pop(k, None)
    await state._persist(requirement_id, stage, st, codebase_id=cb or None)
    await orchestrator.mark_downstream_stale(requirement_id, stage, cb or None)
    return {"ok": True, "revision_no": revision_no, "status": "draft",
            "adopted_by": user.get("username") or user.get("id")}
