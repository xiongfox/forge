"""任务执行器：在本地把一次任务真正跑起来，并把结果交回去。

关键约束（与方案 B1–B5 一一对应）：

- **判据在这里算**。门禁、分支可信、章节契约、台账闭环全部由本地编排器判定，
  服务端只收结论（`gate`）。所以「能不能确认」在界面上永远是「某节点在某时刻的结论」，
  而不是服务端现算的一个乐观值。
- **读快照、写缓冲**。执行期不访问服务端（除非上报事件），断网也能跑完。
- **结果先落盘再上传**。`outbox` 先写文件再发请求：进程被杀 / 断网都不会丢结果；
  上传失败保持 `result_pending_upload` 语义，绝不把它当成执行失败。
"""

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from forge.remote_db import RemoteForgeDB
from forge.stage_orchestrator import StageOrchestrator
from forge.store.runs_store import PENDING_FIELDS

from .client import AgentClient
from .config import NodeConfig

logger = logging.getLogger(__name__)

# 门禁拦截类事件（与 stage_run_manager 同集合）：收到即「未真正执行」，
# 不能当失败处理，否则被拦下的运行会进失败率分母，指标立刻失真。
BLOCK_EVENT_TYPES = frozenset({
    "blocked_pending", "interaction_ledger_blocked", "own_pending_blocked",
    "review_config_required", "review_collect_failed", "review_scope_unconfirmed",
    "binding_untrusted",
})

# 门禁 pending 里除 items/entries 之外、服务端还原时要用的字段。上行时必须原样带上，
# 否则「节点算出的完整结论」到服务端就残缺了：`issues`（research 交互格式的逐条意见）、
# `sections`（章节契约结构化条目）、结论值门的 codes/conclusion/pass_rate 都属于这一类。
# 判据只有一处（pending 的键），这里只做字段透传，不新增语义。
_GATE_BLOCKER_PASSTHROUGH = (
    "issues", "sections", "codes", "conclusion", "pass_rate", "min_pass_rate",
    "systems", "cleared",
    # 引用完整性门禁明细（与 api/confirm._GATE_PENDING_PASSTHROUGH 同集合，有测试断言）
    "refs", "counts", "coverage", "truncated",
)

# 门禁拦截时给服务端的事件类型（前端据此区分「跑失败」与「被拦下」）
_FLUSH_MAX_EVENTS = 50
_FLUSH_INTERVAL = 0.3  # 秒


class EventBatcher:
    """事件节流器：**成批出网**，终态强发。

    为什么必须节流：推理模型的 thought + content 双流 70 秒能产生 5000+ 条事件。
    逐条 POST 会让一次运行产生数千次请求，控制面的写放大直接压垮自己。
    """

    def __init__(self, client: AgentClient, task_id: str, execution_id: str,
                 max_events: int = _FLUSH_MAX_EVENTS, interval: float = _FLUSH_INTERVAL):
        self._client = client
        self._task_id = task_id
        self._execution_id = execution_id
        self._max = max_events
        self._interval = interval
        self._buf: list = []
        self._seq = 0
        self._batch_no = 1
        self._last_flush = time.monotonic()
        self.lost = 0

    def _next(self, etype: str, text: str = "", data: Dict[str, Any] = None) -> dict:
        self._seq += 1
        return {"seq": self._seq, "type": etype, "text": text, "data": data or {}}

    async def emit(self, etype: str, text: str = "", data: Dict[str, Any] = None,
                   terminal: bool = False) -> None:
        self._buf.append(self._next(etype, text, data))
        if terminal:
            await self.flush(terminal=True)
        elif (len(self._buf) >= self._max
              or (time.monotonic() - self._last_flush) >= self._interval):
            await self.flush()

    async def flush(self, terminal: bool = False) -> None:
        if not self._buf:
            if terminal:
                await self._send([], terminal=True)
            return
        batch, self._buf = self._buf, []
        await self._send(batch, terminal=terminal)

    async def _send(self, batch: list, terminal: bool) -> None:
        payload = {
            "execution_id": self._execution_id,
            "batch_no": self._batch_no,
            "events": batch,
            "terminal": bool(terminal),
        }
        try:
            await self._client.events(self._task_id, payload)
            self._batch_no += 1
            self._last_flush = time.monotonic()
        except Exception as e:
            # 过程展示可以丢，结果不能丢：丢弃本批 + 记数，继续跑
            self.lost += len(batch)
            self._last_flush = time.monotonic()
            logger.warning("事件上报失败（丢弃本批 %d 条，不影响执行）: %s", len(batch), e)


def _now() -> str:
    return datetime.now().isoformat()


def _run_record(task: dict, status: str, outcome: Optional[str], **fields) -> Dict[str, Any]:
    """stage_runs 记录（与 `StageRunManager._record_run` 同结构）。"""
    rec = {
        "attempt_no": task.get("attempt_no") or task.get("task_id"),
        "requirement_id": task.get("requirement_id"),
        "stage_id": task.get("stage"),
        "codebase_id": task.get("codebase_id") or "",
        "started_at": fields.pop("started_at", None) or _now(),
        # 预算字段无数据源时显式标注未采集，绝不填 0（0 会被当成实测值）
        "pending_fields": list(PENDING_FIELDS),
    }
    rec.update(fields)
    if outcome is not None:
        rec["outcome"] = outcome
    return rec


def _planned(task: dict) -> Dict[str, Any]:
    params = task.get("params") or {}
    return {
        "planned_provider": params.get("provider"),
        "planned_model": params.get("model"),
        "planned_mode": params.get("mode"),
        "planned_fix_mode": params.get("fix_mode"),
    }


async def run_stage_task(cfg: NodeConfig, client: AgentClient, task: dict,
                         snapshot: dict) -> Dict[str, Any]:
    """执行一次 `stage_run`，返回结果提交的 payload（不负责上传）。"""
    task_id = str(task.get("task_id") or "").split(":", 1)[-1]
    execution_id = str(snapshot.get("execution_id") or task.get("attempt_no"))
    remote = RemoteForgeDB(snapshot, local_paths=cfg.repos)

    requirement_id = str(snapshot.get("requirement_id") or task.get("requirement_id"))
    stage = str(task.get("stage") or "")
    codebase_id = str(task.get("codebase_id") or "") or None
    params = task.get("params") or {}

    batcher = EventBatcher(client, task_id, execution_id)
    started_at = _now()
    t0 = time.monotonic()

    # 角色注册表随快照下发（M4）：节点侧因此不再读 agents.yaml，也就没有
    # 「服务端改了人格、节点照旧」这条静默分叉。空字典按「未下发」处理——
    # 冻结到空注册表会让所有角色变成空人格裸跑，比回落本地种子更糟。
    roles = snapshot.get("roles") or None
    if roles is None:
        logger.warning("执行快照未携带角色注册表，回落到节点本地 agents.yaml：%s",
                       cfg.agents_config or "(默认路径)")

    # 供应商元数据同理（§5.3 起步策略：只下发元数据）：别名映射 / 模型清单 / 真实后端
    # 地址以服务端为准，密钥与本机网关地址仍用本节点自己的。未下发时回落本地
    # providers.yaml 并告警——「服务端改了模型清单、节点还按旧清单发请求」是不报错的。
    providers = snapshot.get("providers") or None
    if providers is None:
        logger.warning("执行快照未携带供应商元数据，回落到节点本地 providers.yaml：%s",
                       "(默认路径)")

    # 编排器注入远端适配器：执行链（runners / build_sandbox / ledger / repo_state）零改动
    orch = StageOrchestrator(
        agents_config=cfg.agents_config,
        sdlc_config=cfg.sdlc_config,
        forge_db=remote,
        provider=params.get("provider"),
        roles=roles,
        providers=providers,
    )

    def _result(outcome: str, *, failure_reason=None, reason_detail=None,
                gate: dict = None) -> Dict[str, Any]:
        return {
            "execution_id": execution_id,
            "attempt_no": task.get("attempt_no"),
            "outcome": outcome,
            "failure_reason": failure_reason,
            "reason_detail": (reason_detail or "")[:300] or None,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "writes": remote.collect(),
            # 版本基准原样回传：控制面据此判断「本机开始跑之后，别人有没有先交了新版」
            "base_revisions": snapshot.get("base_revisions") or {},
            # 署名用的执行上下文（谁传的由控制面按节点归属人判定，这里只给事实）
            "run_context": {
                "provider": params.get("provider"),
                "model": params.get("model"),
                "fix_mode": params.get("fix_mode"),
                "config_version": snapshot.get("config_version"),
            },
            "gate": gate,
            "events_lost": batcher.lost,
        }

    # ---- ① 门禁：本地判定，结论上行 ----
    eff = await orch.effective_pipeline(requirement_id)
    if stage not in eff["stages"]:
        await batcher.emit("blocked", f"阶段 {stage} 不在当前需求的有效管道中（已停用或不存在）",
                           {"reason": "not_in_pipeline"}, terminal=True)
        return _result("blocked", reason_detail="阶段不在有效管道中",
                       gate={"passed": False, "evaluated_at": _now(), "node_id": cfg.node_id,
                             "config_version": snapshot.get("config_version"),
                             "blockers": [{"code": "not_in_pipeline",
                                           "detail": f"阶段 {stage} 未启用"}]})

    untrusted = await orch._untrusted_bindings(requirement_id, codebase_id)
    if untrusted:
        detail = "、".join(
            f"{u.get('name') or u.get('id')}（检出 {u.get('local_branch') or '游离 HEAD'} "
            f"≠ 绑定 {u.get('bound_branch') or '未指定'}）" for u in untrusted)
        await batcher.emit("binding_untrusted", f"⛔ 代码可信门禁：{detail}",
                           {"bindings": untrusted}, terminal=True)
        return _result("blocked", reason_detail=f"代码可信门禁：{detail}",
                       gate={"passed": False, "evaluated_at": _now(), "node_id": cfg.node_id,
                             "config_version": snapshot.get("config_version"),
                             "blockers": [{"code": "binding_untrusted", "detail": detail}]})

    gate = await orch.check_gate(requirement_id, stage, codebase_id=codebase_id, pipeline=eff)
    gate_payload = {
        "passed": bool(gate.get("ok")),
        "evaluated_at": _now(),
        "node_id": cfg.node_id,
        "config_version": snapshot.get("config_version"),
        "blockers": [{"code": "upstream_unconfirmed", "detail": str(m)}
                     for m in (gate.get("missing") or [])],
    }
    if not gate.get("ok"):
        missing = "、".join(str(m) for m in (gate.get("missing") or []))
        await batcher.emit("blocked", f"⛔ 确认门拦截：上游未确认 {missing}",
                           {"missing": gate.get("missing") or []}, terminal=True)
        return _result("blocked", reason_detail=f"上游未确认：{missing}", gate=gate_payload)

    # ---- ② 运行 ----
    remote.record_run(_run_record(task, "running", None, started_at=started_at,
                                  **_planned(task)))
    failure_reason = None
    failure_detail = None
    outcome = "success"
    try:
        async for chunk in orch.run_stage(
            stage, requirement_id,
            provider=params.get("provider"), model=params.get("model"),
            mode=params.get("mode"), shell_cli=params.get("shell_cli"),
            codebase_id=codebase_id, fix_mode=params.get("fix_mode"),
        ):
            if isinstance(chunk, str):
                await batcher.emit("content", chunk)
                continue
            ev = dict(chunk or {})
            etype = ev.get("type") or "event"
            if etype == "run_failed":
                # 不转发正文（失败文案已由正文流给出），只留结构化原因
                failure_reason = ev.get("failure_reason") or None
                failure_detail = ev.get("reason_detail") or ev.get("reason")
                continue
            if etype in BLOCK_EVENT_TYPES:
                await batcher.emit(etype, str(ev.get("message") or ev.get("text") or ""), ev,
                                   terminal=True)
                remote.record_run(_run_record(
                    task, "blocked", "blocked", finished_at=_now(), blocked_type=etype,
                    started_at=started_at, **_planned(task)))
                return _result("blocked", reason_detail=str(ev.get("message") or "")[:300],
                               gate=gate_payload)
            await batcher.emit(etype, str(ev.get("text") or ev.get("content") or ""), ev)
    except asyncio.CancelledError:
        remote.record_run(_run_record(
            task, "cancelled", "cancelled", failure_reason="cancelled",
            finished_at=_now(), started_at=started_at, **_planned(task)))
        await batcher.emit("cancelled", "运行被取消", terminal=True)
        raise
    except Exception as e:
        logger.error("阶段 %s 执行失败: %s", stage, e, exc_info=True)
        remote.record_run(_run_record(
            task, "error", "failed", failure_reason="upstream_error",
            reason_detail=str(e)[:300], finished_at=_now(), started_at=started_at,
            **_planned(task)))
        await batcher.emit("error", f"执行异常：{e}", terminal=True)
        return _result("failed", failure_reason="upstream_error",
                       reason_detail=str(e), gate=gate_payload)

    if failure_reason:
        outcome = "failed"

    # ---- ②b 运行后完整确认门禁（B1 判据搬家 P1/P2）----
    # 运行前 gate_payload 只覆盖「上游是否 confirmed」（决定能不能跑）。
    # 这里在产出落缓冲后调用 confirm 门判据内核，算出「跑完后能否确认」的完整结论
    # （上游 pending / 台账 / 契约回归 / 章节 / 反思 / 格式 / 自身 pending），
    # 覆盖 gate 字段——服务端 save_gate_result 存的正是这条结论，confirm 据此放行。
    # 失败/被拦的产出不算门禁结论（没有可确认的产出），保留运行前结论即可。
    if outcome == "success":
        confirm_gate = await _build_confirm_gate(orch, requirement_id, stage, codebase_id,
                                                  cfg, snapshot)
        if confirm_gate is not None:
            gate_payload = confirm_gate

    remote.record_run(_run_record(
        task, "done" if outcome == "success" else "error", outcome,
        failure_reason=failure_reason,
        reason_detail=(failure_detail or "")[:300] or None,
        finished_at=_now(), started_at=started_at, **_planned(task)))
    await batcher.emit("done", "", terminal=True)
    return _result(outcome, failure_reason=failure_reason,
                   reason_detail=str(failure_detail or ""), gate=gate_payload)


async def _build_confirm_gate(orch, requirement_id: str, stage: str, codebase_id: str,
                              cfg: NodeConfig, snapshot: dict) -> Optional[Dict[str, Any]]:
    """调用确认门判据内核，把 pending 转成结构化门禁结论（只存结论不存判据）。

    节点不传豁免参数 → 拿到原始完整门禁；豁免留服务端 confirm 时按用户理由处理。
    任何异常（快照缺字段 / 本机 git 不可读）都 fail-safe：返回 None 保留运行前结论，
    绝不让「门禁计算失败」把一次成功运行误标成失败（B5：上报失败≠执行失败的同款纪律）。
    """
    try:
        from forge.gate_service import SELF_GATE_KEYS, UpstreamPendingError

        try:
            result = await orch.evaluate_confirm_gate(requirement_id, stage,
                                                      codebase_id=codebase_id)
            pending = result.get("pending") or {}
        except UpstreamPendingError as e:
            pending = e.pending or {}

        blockers = []
        for key, info in pending.items():
            info = info or {}
            blocker = {
                "code": key if key in SELF_GATE_KEYS else "upstream_pending",
                "detail": (info.get("reason") or info.get("name") or key),
                "blocked_by": info.get("blocked_by"),
                "items": info.get("items") or [],
                "entries": info.get("entries") or [],
                "upstream_stage": None if key in SELF_GATE_KEYS else key,
            }
            # 逐条意见必须原样上行：确认门被拦时服务端要从这里还原 pending 生成「带反馈
            # 重跑」的注入内容（`api/confirm.py:_self_gate_feedback`）。此前只带
            # items/entries，`research_interaction_format` 的 `issues` 在节点→服务端
            # 这一跳被丢弃——重跑时整类意见凭空消失，用户看到的是「反馈只剩一条」。
            # 这里按白名单原样透传（不改字段名，服务端按同一套键还原）。
            for extra in _GATE_BLOCKER_PASSTHROUGH:
                if info.get(extra) is not None:
                    blocker[extra] = info[extra]
            blockers.append(blocker)
        # 输入指纹：覆盖门禁依赖的产出/reflection/台账状态，供服务端 confirm 判断
        # 结论是否过期（产出在节点跑完后又被编辑 → 指纹失配 → 回落服务端现算）。
        fingerprint = None
        try:
            from forge.gate_service import gate_input_fingerprint
            states = await orch.state.list_states(requirement_id)
            fingerprint = gate_input_fingerprint(states, snapshot.get("config_version"))
        except Exception as e:
            logger.warning("门禁输入指纹计算失败（结论将不携带指纹）：%s", e)

        return {
            "passed": not bool(pending),
            "evaluated_at": _now(),
            "node_id": cfg.node_id,
            "config_version": snapshot.get("config_version"),
            "input_fingerprint": fingerprint,
            "blockers": blockers,
            "scope": "confirm",  # 与运行前门禁区分：这条结论回答「能否确认」
        }
    except Exception as e:  # fail-safe：门禁计算失败不误伤执行结果
        logger.warning("确认门判据计算失败（保留运行前门禁结论）：%s", e)
        return None


async def run_task(cfg: NodeConfig, client: AgentClient, task: dict,
                   snapshot: Dict[str, Any] = None) -> Dict[str, Any]:
    """按任务类型分派。返回结果 payload。

    snapshot 可由调用方预先取好（`--task` 补跑已经取过一次），避免同一份快照拉两遍
    ——快照是 MB 级、且重复拉取没有意义。
    """
    task_type = str(task.get("type") or "")
    task_id = str(task.get("task_id") or "").split(":", 1)[-1]
    if snapshot is None:
        snapshot = await client.snapshot(task_id)

    if task_type == "stage_run":
        return await run_stage_task(cfg, client, task, snapshot)

    if task_type in ("sandbox_apply", "sandbox_discard"):
        return await _run_sandbox_task(cfg, task, snapshot, apply=(task_type == "sandbox_apply"))

    if task_type in ("review_collect", "ledger_recheck", "reference_refresh"):
        return await _run_local_task(cfg, client, task, snapshot)

    # TASK_TYPES 里没有的类型早就在建任务时被拒；走到这里说明两端版本不一致，
    # 明确报 failed 而不是静默当成成功。
    return {
        "execution_id": str(snapshot.get("execution_id") or task.get("attempt_no")),
        "outcome": "failed",
        "failure_reason": "upstream_error",
        "reason_detail": f"未知任务类型 {task_type}（节点与控制面版本可能不一致）",
        "writes": {},
        "gate": None,
    }


async def _run_local_task(cfg: NodeConfig, client: AgentClient, task: dict,
                          snapshot: dict) -> Dict[str, Any]:
    """三类「必须在本机算」的辅助操作：评审采集 / 台账重判 / 引用快照刷新。

    与 `stage_run` 的关键差别：它们不改写产出正文，只把本机算出来的事实带回去。
    返回值走 `writes.task_results`（见 `RemoteForgeDB.save_task_result`），
    服务端应用器把它挂到任务上（`GET /api/agent/tasks/{id}` 的 `result_payload`）。
    台账重判会顺带把新的台账状态写进 `stage_states` 缓冲——那部分仍走原有版本链。
    """
    from forge.url_snapshot import fetch_snapshot

    task_type = str(task.get("type") or "")
    task_id = str(task.get("task_id") or "").split(":", 1)[-1]
    execution_id = str(snapshot.get("execution_id") or task.get("attempt_no") or "")
    requirement_id = str(snapshot.get("requirement_id") or task.get("requirement_id") or "")
    params = dict(task.get("params") or {})
    batcher = EventBatcher(client, task_id, execution_id)
    remote = RemoteForgeDB(snapshot, local_paths=cfg.repos)
    started = time.monotonic()

    async def finish(outcome: str, reason: str = "", failure: str = None) -> Dict[str, Any]:
        await batcher.emit("done" if outcome == "success" else "error", reason, terminal=True)
        return {
            "execution_id": execution_id,
            "attempt_no": task.get("attempt_no"),
            "outcome": outcome,
            "failure_reason": failure,
            "reason_detail": str(reason)[:300],
            "writes": remote.collect(),
            "gate": None,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    try:
        roles = snapshot.get("roles") or None
        providers = snapshot.get("providers") or None
        orch = StageOrchestrator(
            agents_config=cfg.agents_config,
            sdlc_config=cfg.sdlc_config,
            forge_db=remote,
            roles=roles,
            providers=providers,
        )

        if task_type == "review_collect":
            pairs = await orch.collect_review_scope(
                requirement_id,
                with_diff=bool(params.get("with_diff")),
                codebase_id=str(params.get("codebase_id") or "") or None,
            )
            if not pairs:
                raise ValueError("尚未绑定可用的代码库（需填写本地路径并指向 git 仓库）")
            collecteds = [c for _, c in pairs]
            failed = next((c for c in collecteds if not c.get("ok")), None)
            if failed:
                raise ValueError(str(failed.get("message") or "评审范围采集失败"))
            # 完整 diff 体积可达数 MB，不进结果：API 预览本来也只回报统计与文件清单。
            repos = [{
                "name": c.get("requirement_name"), "local_path": c.get("repo"),
                "branch": c.get("branch"), "mode": c.get("scope_mode"),
                "since": c.get("since"), "until": c.get("until"),
                "keywords": c.get("keywords"),
                "total_commits": c.get("total_commits"), "matched_commits": c.get("matched_commits"),
                "excluded_commits": c.get("excluded_commits"), "commit_count": c.get("commit_count"),
                "file_count": c.get("file_count"), "insertions": c.get("insertions"),
                "deletions": c.get("deletions"), "truncated": c.get("truncated"),
                "commits": c.get("commits"), "files": c.get("files"),
            } for c in collecteds]
            remote.save_task_result("review_collect", {
                "ok": True, "repos": repos,
                "total_commit_count": sum(c.get("commit_count", 0) for c in collecteds),
                "truncated": any(c.get("truncated") for c in collecteds),
            })

        elif task_type == "ledger_recheck":
            summary = await orch.rejudge_interaction_ledger(
                requirement_id,
                dry_run=bool(params.get("dry_run", False)),
                propagate=bool(params.get("propagate", True)),
            )
            remote.save_task_result("ledger_recheck", summary)

        elif task_type == "reference_refresh":
            ref_id = str(params.get("ref_id") or "")
            url = str(params.get("url") or "")
            if not ref_id or not url:
                raise ValueError("reference_refresh 需要 params.ref_id 与 params.url")
            snap = await fetch_snapshot(url)
            # 特殊 key：服务端应用器据此把快照落回 requirements.references[].snapshot。
            remote.save_task_result(f"reference_snapshot:{ref_id}", snap)
            remote.save_task_result("reference_refresh", {
                "ref_id": ref_id, "status": snap.get("status"),
                "error": snap.get("error") or "",
            })
        else:
            raise ValueError(f"未知的本机任务类型：{task_type}")

        return await finish("success", f"{task_type} 已在执行节点完成")

    except Exception as e:
        logger.error("本地任务执行失败（type=%s）：%s", task_type, e, exc_info=True)
        return await finish("failed", str(e), failure="upstream_error")


async def _run_sandbox_task(cfg: NodeConfig, task: dict, snapshot: dict,
                            apply: bool) -> Dict[str, Any]:
    """构建沙箱的应用 / 丢弃：纯本机 git 操作，服务端不参与。"""
    from forge import build_sandbox

    requirement_id = str(snapshot.get("requirement_id") or task.get("requirement_id"))
    codebase_id = str(task.get("codebase_id") or "") or None
    try:
        if apply:
            out = build_sandbox.apply(requirement_id, codebase_id)
        else:
            out = build_sandbox.discard_all(requirement_id, codebase_id)
    except Exception as e:
        logger.error("沙箱操作失败：%s", e, exc_info=True)
        return {
            "execution_id": str(snapshot.get("execution_id")),
            "outcome": "failed",
            "failure_reason": "upstream_error",
            "reason_detail": str(e)[:300],
            "writes": {},
            "gate": None,
        }
    return {
        "execution_id": str(snapshot.get("execution_id")),
        "outcome": "success",
        "reason_detail": json.dumps(out, ensure_ascii=False)[:300],
        "writes": {},
        "gate": None,
    }


# ---------------------------------------------------------------------------
# outbox：结果先落盘再上传
# ---------------------------------------------------------------------------
def outbox_dir() -> Path:
    d = Path.home() / ".forge" / "outbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_outbox(execution_id: str, task_id: str, payload: dict) -> Path:
    p = outbox_dir() / f"{execution_id}.json"
    p.write_text(json.dumps({"task_id": task_id, "payload": payload},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def clear_outbox(execution_id: str) -> None:
    p = outbox_dir() / f"{execution_id}.json"
    try:
        p.unlink()
    except FileNotFoundError:
        pass


async def submit_result(client: AgentClient, task_id: str, payload: dict) -> Dict[str, Any]:
    """提交结果：先落盘 → 上传 → 成功才清盘。

    上传失败时保留文件并抛出，由上层决定重试节奏；本地状态语义是
    `result_pending_upload`（**不是** failed）——「没送出去」和「跑失败」是两件事，
    混为一谈会让失败率虚高，也会让用户误以为产出没了。
    """
    execution_id = str(payload.get("execution_id") or "")
    path = save_outbox(execution_id, task_id, payload)
    out = await client.result(str(task_id).split(":", 1)[-1], payload)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    return out


def pending_outbox() -> list:
    return sorted(outbox_dir().glob("*.json"))
