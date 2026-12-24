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
from fastapi.responses import PlainTextResponse, StreamingResponse
from .state import db, orchestrator, state
from ..agent_event_view import to_browser_event
from ..gate_events import GATE_BLOCK_EVENT_TYPES
from ..agent_result import (_TERMINAL_TASK_STATUS, ResultConflict, ResultScopeError,
                            apply_result)
from ..agent_snapshot import (build_snapshot, config_snapshot_record,
                             execution_id_for)
from ..doc_meta import doc_meta_from_revision, render_export
from ..gate_service import gate_result_fresh
from ..media_service import harvest_assets_for_stage
from ..requirement_lock import lock_message
from ..sse import PING_FRAME, frame, should_ping, sse_headers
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
# 服务端自主租约扫描周期。租约扫描此前寄生在「节点认领循环」（api_node_claim 的
# 15s 节流）：所有节点同时失联时没人认领，expire_agent_tasks / expire_requirement_locks
# 无人触发——锁与任务全部冻结到管理员强释。这条后台循环保证扫描与服务是否有人
# 在用无关（也顺带跑指针对账，见 db_revisions.reconcile_pointer_lag）。
_SERVER_SWEEP_INTERVAL = 60.0


async def _lease_sweep_loop():
    """服务端自主租约扫描（lifespan 启动，随进程退出取消）。"""
    while True:
        await asyncio.sleep(_SERVER_SWEEP_INTERVAL)
        try:
            await db.expire_agent_tasks()
            await db.expire_requirement_locks()
        except Exception as e:  # noqa: BLE001 - 扫描失败下轮重试
            logger.warning("服务端租约扫描失败（下轮重试）: %s", e)
        try:
            from ..store.db_revisions import reconcile_pointer_lag
            fixed = await reconcile_pointer_lag(db)
            if fixed:
                logger.warning("指针对账：补齐 %d 条「有版本、没状态」的阶段指针", fixed)
        except Exception as e:  # noqa: BLE001 - 对账失败不影响租约扫描
            logger.warning("阶段指针对账失败（下轮重试）: %s", e)


def start_lease_sweeper() -> "asyncio.Task":
    """供 server lifespan 启动服务端租约扫描（返回任务句柄，关闭时取消）。"""
    return asyncio.ensure_future(_lease_sweep_loop())

# 需求锁 TTL：与任务租约同一个值。两个独立定时器必然漂移，
# 表现出来就是「任务还在跑，锁先过期被别人抢走」。
LOCK_SECONDS = LEASE_SECONDS

# 需求锁的粒度（`POST /api/agent/tasks` 的 `lock_scope`）。三档各自对应一种
# 「互斥到什么程度才够」：
# - `requirement`：整需求串行。改共享产物的任务（评审范围 / 台账重判 / 沙箱）用它。
# - `stage`：按「阶段 + 系统」互斥。阶段运行用它——两个**不同**阶段写的是各自的
#   stage_states 与文档版本链，互不覆盖；同一个阶段仍被 `_find_active_task` 去重
#   与同 scope 的锁双重挡住。
# - `codebase`：按系统互斥（历史口径，保留给显式声明方）。
LOCK_SCOPES = ("requirement", "stage", "codebase")


def _default_lock_scope(task_type: str) -> str:
    """未显式声明时的锁粒度。

    stage_run 默认 `stage` 而不是整需求，是「阶段级并行」的前提：早先默认整需求，
    同需求的第二个阶段在**建任务**这一步就被 409 挡掉，而前端把这类 409 当成
    「已在跑，去订阅」→ 探测本阶段没有任务 → 静默返回。表现是「点了运行什么也没发生，
    也不报错」。不同阶段互不覆盖这一点由写回侧保证（版本链 + 冲突上报，见 agent_result）。
    """
    return "stage" if task_type == "stage_run" else "requirement"


def _lock_scope_key(scope: str, stage: str, codebase_id: str) -> str:
    """scope → 锁键。键里出现的维度必须与 `LOCK_SCOPES` 的语义严格一致：
    少一个维度就把不相干的两件事强行串起来，多一个维度则等于没锁。"""
    if scope == "requirement":
        return ""
    if scope == "codebase":
        return codebase_id
    return f"{stage}|{codebase_id}" if stage else codebase_id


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
    # 心跳顺带续租：节点上报当前实际在跑的任务清单，只给活任务续租；
    # 未上报的旧节点保持全量续租（向后兼容）。节点重启后清单为空 → 遗留任务
    # 自动收敛为 interrupted 并放锁，不再出现「后台一直卡在运行中」。
    raw_active = body.get("active_task_ids")
    active_ids = ([str(x) for x in raw_active if isinstance(x, str)]
                  if isinstance(raw_active, list) else None)
    await db.renew_agent_lease(node_id, LEASE_SECONDS, active_task_ids=active_ids)
    # 需求锁与任务租约同一份心跳、同一个 TTL：分两个定时器必然漂移，
    # 结果是「任务还在跑，锁先过期被别人抢走」
    await db.renew_requirement_locks_for_node(node_id, LOCK_SECONDS,
                                               active_task_ids=active_ids)
    # 反向取消下行：本节点被取消且未回执的任务随心跳带下去，节点终止本地进程后
    # 经 /cancel-ack 回执。没有这条通道，控制面「取消」只是宣布作废，节点上的
    # LLM 进程会继续烧完整个阶段。
    try:
        unacked = await db.list_unacked_cancelled_tasks(node_id)
    except Exception as e:  # noqa: BLE001 - 取消清单失败不影响心跳主责
        logger.warning("读取待回执取消清单失败（本次心跳不带）: %s", e)
        unacked = []
    return {"ok": True, "node_id": node_id,
            "server_time": datetime.now().isoformat(), "lease_seconds": LEASE_SECONDS,
            "cancelled_tasks": [{
                "task_id": _split_task_id(t.get("id") or t.get("task_id") or ""),
                "stage": t.get("stage"),
                "requirement_id": t.get("requirement_id"),
                "attempt_no": t.get("attempt_no"),
            } for t in unacked if (t.get("id") or t.get("task_id"))]}


@router.post("/api/agent/node/tasks/{task_id}/cancel-ack")
async def api_cancel_task_ack(task_id: str, request: Request):
    """节点回执「本地执行已终止」：回执后心跳不再下发该任务的取消信号。

    挂在 /api/agent/node/* 命名空间下：这是**节点接口**（节点令牌鉴权 + 归属校验），
    与「执行面客户端只访问 node 接口」的架构红线一致（test_execution_plane_no_db）。
    归属校验与快照同款：只允许任务租约节点本人回执，防止别的节点替它「已停止」。
    """
    node = await _require_node(request)
    task = await db.get_agent_task(_split_task_id(task_id))
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    if str(task.get("lease_owner") or "") != _node_id(node):
        raise HTTPException(status_code=409, detail="任务不归本节点持有，不能回执取消")
    await db.ack_task_cancel(_split_task_id(task_id))
    return {"ok": True, "task_id": _split_task_id(task_id)}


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
    # 供应商元数据取「当前生效的那一份」（管理页保存后 `update_provider` 已热重载内存）。
    # 取不到不阻断：快照不带元数据时节点回落本地 providers.yaml 并告警，
    # 总比「读一次内存属性失败就让整次运行起不来」合理。
    providers_meta = None
    try:
        providers_meta = orchestrator.llm.provider_metadata()
    except Exception as e:  # noqa: BLE001
        logger.warning("读取供应商元数据失败（快照不携带模型清单，节点用本地那份）: %s", e)
    try:
        snapshot = await build_snapshot(db, task, providers=providers_meta)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    # 公域素材：抓取必须在控制面完成——`GET /api/media/<id>` 先查 `media_assets`
    # 再读文件，节点自己抓的图既没有入库记录、前端也读不到。这里抓完就落库，
    # 清单随快照下发；节点侧 `RemoteForgeDB.list_media` 只读这份。
    try:
        stage_id = str(task.get("stage") or "").split("|", 1)[0]
        stage_def = (getattr(orchestrator, "stages", None) or {}).get(stage_id) or {}
        if not stage_def:
            # 自定义阶段不在内置 stage_catalog 里：从快照的 custom_stages 找同 id 定义。
            # 必须按 `stage_id` 比——记录主键 `id` 是 `requirement_custom_stages:xxx`，
            # 拿它跟阶段名比永远不等（此前正是这里静默落空，导致素材清单从不下发）。
            for cs in snapshot.get("custom_stages") or []:
                if str(cs.get("stage_id") or "") == stage_id:
                    stage_def = cs
                    break
        if not stage_def:
            logger.info("阶段 %s 无定义（跳过快照素材准备）", stage_id)
        media = await harvest_assets_for_stage(
            db, getattr(orchestrator, "_effective_skills", None),
            stage_def, snapshot.get("requirement_id") or "")
        if media:
            snapshot["media"] = media
            logger.info("快照携带素材 %d 条（阶段 %s）", len(media), stage_id)
    except Exception as e:  # noqa: BLE001 —— 抓图是增强项，不阻断开跑
        logger.warning("快照素材准备失败（不影响本次执行）: %s", e)
    # 配置版本在快照上冻结一次：重取快照（断线重试）必须拿到同一版本，
    # 否则一次运行可能用两版配置
    version = task.get("config_version") or snapshot.get("config_version")
    if version and task.get("config_version") != version:
        await db.update_agent_task(_split_task_id(task_id), {"config_version": version})
    snapshot["config_version"] = version
    # 配置快照留档（按 version 去重，首次写入即固定）：`config_version` 只回答
    # 「是不是同一版」，回答不了「那一版长什么样」。要能重放某次产出，就必须留下
    # 当时的角色人格与模板正文。失败不阻断——留档只影响事后审计，不该让开跑卡住。
    if version:
        try:
            await db.save_config_snapshot(
                version, config_snapshot_record(snapshot, orchestrator.stages, version))
        except Exception as e:
            logger.warning("配置快照留档失败（不影响本次执行）: %s", e)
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
    2. **互斥锁**——两个人各点一次运行，会生成两个不同 task_id 被两台机器领走，
       产出互相覆盖。锁在这里抢（不是认领时），因为「谁先点了运行」才是意图顺序。
       粒度按 `lock_scope` 分档（见 `LOCK_SCOPES`）：阶段运行按阶段互斥，因此
       **同一需求的不同阶段可以同时跑**（阶段级并行的前提），同一阶段仍不可并发。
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
    if task_type == "reference_refresh":
        rp = body.get("params") or {}
        if not rp.get("ref_id") or not rp.get("url"):
            raise HTTPException(status_code=400,
                                detail="reference_refresh 需要 params.ref_id 与 params.url")
        # 不在这里判 URL 是否可抓取：SSRF 白名单的唯一实现在 url_snapshot.is_fetchable_url，
        # 服务端再写一套会随规则漂移（节点侧 fetch_snapshot 已按同一实现拦截）。

    # ① 去重：已有同 (类型, 阶段, 系统) 的在跑任务就返回它，不新建
    dup = await _find_active_task(requirement_id, task_type, stage, codebase_id)
    if dup is not None:
        logger.info("任务去重：%s/%s/%s 已在进行中（%s）",
                    requirement_id, stage, codebase_id, dup.get("task_id"))
        return {**dup, "deduplicated": True}

    # ② 抢锁。锁粒度由调用方声明（`lock_scope`），默认值见 `_default_lock_scope`：
    #    阶段运行按「阶段」互斥（不同阶段写各自的 stage_states / 版本链，互不覆盖），
    #    其余任务类型仍按「整需求」串行（它们改的是共享产物）。
    lock_scope = str(body.get("lock_scope") or _default_lock_scope(task_type))
    if lock_scope not in LOCK_SCOPES:
        raise HTTPException(status_code=400,
                            detail=f"lock_scope 必须是 {list(LOCK_SCOPES)} 之一")
    scope_key = _lock_scope_key(lock_scope, stage, codebase_id)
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
            # config_version 在**取快照时**才算并回写到任务上（见 api_task_snapshot）：
            # 它要把角色注册表算进去，而任务创建时角色可能正被改；且同一件事只该有
            # 一处计算。此处留空 = 「还没有快照，所以还谈不上版本」，不作假值。
            "config_version": None,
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
    """锁占用文案：**委托** `requirement_lock.lock_message`，不在此另写一份。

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


@router.get("/api/agent/tasks/active")
async def api_active_task(request: Request, requirement_id: str = Query(...),
                          stage: str = Query(...),
                          codebase_id: Optional[str] = Query(None)):
    """查 (需求, 阶段, 系统) 当前进行中的任务——浏览器刷新后续看用。

    与建任务的去重判据同源（`_find_active_task`）：若在别处另写一套「怎么算在跑」，
    会出现「建任务说重复、订阅却找不到」的死结。路由必须注册在 `/tasks/{id}` 之前。
    """
    await _require_requirement_access(request, requirement_id)
    task = await _find_active_task(requirement_id, "stage_run", stage, codebase_id or "")
    if task is None:
        raise HTTPException(status_code=404, detail="当前没有进行中的阶段运行任务")
    return task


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


@router.get("/api/agent/tasks/{task_id}/stream")
async def api_task_stream(task_id: str, request: Request,
                          after_seq: int = Query(0, ge=0),
                          client_id: Optional[str] = Query(None)):
    """用户侧订阅某任务的执行事件流（SSE，断线续看）。

    与 `/api/stage/run/*/stream` 的差别只在**事件从哪来**：这里读节点上报并落库的
    `run_events`，不改任何写路径。任务终态时补一条合成 `done`，防止终态事件因为
    事件缓冲截断而永远不到达、前端收不了尾（同 A6 的既有纪律）。

    `client_id` 预留给同类去重：当前单任务只支持一条订阅视图，重复订阅由前端的
    AbortController 负责替换；留参是为了与既有 stream 端点契约一致。
    """
    tid = _split_task_id(task_id)
    task = await db.get_agent_task(tid)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    await _require_requirement_access(request, task.get("requirement_id"))
    # execution_id 在进入时定死：任务提交后 body 会写回 execution_id，
    # 若轮询中跟着变，就会突然读不到先前那批事件（表现为流到一半内容全空）。
    execution_id = task.get("execution_id") or execution_id_for(task)

    async def gen():
        cursor = int(after_seq)
        idle = 0
        terminal_payload_sent = False
        # 心跳基准：本端点靠轮询读库，事件稀疏时循环只会 sleep、不写字节，
        # 空闲超过代理 read timeout 就会被掐断（执行节点可能几分钟才上报一批事件）。
        last_write = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            cur = await db.get_agent_task(tid) or task
            events = await db.list_run_events(execution_id, cursor)
            for ev in events:
                try:
                    seq = int(ev.get("seq") or 0)
                except (TypeError, ValueError):
                    continue
                if seq <= cursor:
                    continue
                cursor = seq
                payload = to_browser_event(ev)
                if payload.get("done") or payload.get("error") or str(
                        payload.get("type") or "") in GATE_BLOCK_EVENT_TYPES:
                    terminal_payload_sent = True
                yield frame(payload)
                last_write = time.monotonic()
                idle = 0
            status = str(cur.get("status") or "")
            if status in _TERMINAL_TASK_STATUS:
                # 正常结束 / 门禁拦截 / 失败都要让前端收尾刷新；缺终态事件时补一条
                if not terminal_payload_sent:
                    yield frame({"done": True})
                return
            idle += 1
            now = time.monotonic()
            if should_ping(last_write, now):
                yield PING_FRAME
                last_write = now
            # 事件密集时紧跟，空闲时退避到 1s，别把控制面轮成热点
            await asyncio.sleep(0.3 if idle < 8 else 1.0)

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers=sse_headers())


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
    # 三态的第三态需要「结论是否仍有效」：节点跑完后产出/台账可能已被改动，
    # 旧结论此时不能渲染成绿灯。用与 confirm 双轨消费完全同源的指纹判据算 fresh，
    # 前端只在 fresh && passed 时才显示「可确认」，避免「绿灯但点下去被 409 拦」。
    states = await state.list_states(requirement_id)
    for row in rows.values():
        row["fresh"] = gate_result_fresh(row, states)
    return {"requirement_id": norm_mid(requirement_id), "results": rows}


# ===========================================================================
# 取消 / 需求锁
# ===========================================================================
async def cancel_task_record(task: dict, user: dict) -> bool:
    """把一条未结束的任务置为 cancelled 并释放其需求锁；已是终态返回 False。

    边界：**控制面无法杀掉节点上的进程**（没有反向控制通道）。这里做的是
    「宣布这次执行作废 + 放开锁」，节点随后交上来的结果会因 execution_id 已被占位
    走幂等分支（不落产出）；节点在下一次心跳收到 cancelled_tasks 后自行取消本地执行。
    单条取消（`/api/agent/tasks/{task_id}/cancel`）与整阶段取消
    （`/api/stage/run/{stage}/cancel/all`）共用这一份实现。
    """
    status = str(task.get("status") or "")
    if status in ("done", "failed", "blocked", "cancelled", "interrupted"):
        return False
    tid = _split_task_id(str(task.get("task_id") or task.get("id") or ""))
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
    return True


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

    if not await cancel_task_record(task, user):
        return {"ok": True, "status": str(task.get("status") or ""), "already_terminal": True}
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
    # 正文变了 → 旧反思不再代表当前产出，确认门会要求先重新反思（与人工编辑同口径）。
    # 置标行为统一走 state_store 入口（顺带清停滞预警，与 mark_reflection_stale 同口径）。
    state.apply_reflection_stale(st)
    await state._persist(requirement_id, stage, st, codebase_id=cb or None)
    await orchestrator.mark_downstream_stale(requirement_id, stage, cb or None)
    return {"ok": True, "revision_no": revision_no, "status": "draft",
            "adopted_by": user.get("username") or user.get("id")}
