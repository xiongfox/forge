"""阶段间并行（跨系统扇出）与并发安全。

覆盖两条最容易出错的线：

1. **扇出接口**：门禁按系统逐个预检（A 系统上游没确认不能拦住 B 系统）、已在运行
   的系统不重复启动、无绑定时回退单系统口径、聚合状态要列出「从未运行」的系统。
2. **并发安全**：同一阶段在多个系统上并发运行时，各自的反思结论必须落在自己的记录上
   ——反思结论此前存在进程级单例的属性上，并发会互相覆盖（B 系统写成 A 系统的结论）。
"""

import asyncio
import re

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from conftest import BINDINGS, CB_ORDER, CB_PAY, REQ, make_orchestrator

import forge.api.deps as deps
import forge.api.stage_run as sr


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


class FakeTaskStore:
    """Agent 任务表替身：状态聚合 / 取消只读这一张表（旧本地会话已下线）。"""

    def __init__(self):
        self.rows = []

    def add(self, stage: str, codebase_id: str, status: str, **extra):
        self.rows.append({
            "requirement_id": REQ, "type": "stage_run",
            "stage": stage, "codebase_id": codebase_id, "status": status, **extra,
        })

    async def list_agent_tasks(self, requirement_id=None, **_kw):
        return [dict(r) for r in self.rows
                if requirement_id is None or r["requirement_id"] == requirement_id]

    async def update_agent_task(self, task_id, patch):
        for r in self.rows:
            if str(r.get("task_id") or "") == str(task_id):
                r.update(patch)

    async def release_requirement_lock(self, *_a, **_k):
        return True


class FakeTaskLauncher:
    """替身：`sr.api_create_task`（建任务的唯一实现）。

    扇出现在**只登记 Agent 任务**（控制面不执行，执行节点认领后跑），所以这里断言
    「每个系统有没有各建一条任务」，而不是本机 run_manager 有没有起会话。
    """

    def __init__(self):
        self.started = []      # [(stage, codebase_id)]
        self.lock_scopes = []
        self.running = {}      # (stage, cb) → task_id

    async def __call__(self, request, body):
        stage = body.get("stage") or ""
        cb = body.get("codebase_id") or ""
        self.lock_scopes.append(body.get("lock_scope") or "")
        if (stage, cb) in self.running:
            return {"task_id": self.running[(stage, cb)], "deduplicated": True}
        self.started.append((stage, cb))
        self.running[(stage, cb)] = f"t-{stage}-{cb}"
        return {"task_id": f"t-{stage}-{cb}", "deduplicated": False}


@pytest.fixture
def wired(monkeypatch):
    orch = make_orchestrator()
    # 依赖没有默认值：本文件的用例都在验「plan 等 research 确认」后的扇出行为，
    # 所以显式声明这条边（真实需求里由用户在编排面板连线产生）。
    orch.forge_db.overrides[(REQ, "plan")] = {
        "requirement_id": REQ, "stage_id": "plan", "needs": ["research"]}
    tasks = FakeTaskStore()
    launcher = FakeTaskLauncher()
    monkeypatch.setattr(sr, "orchestrator", orch)
    monkeypatch.setattr(sr, "db", orch.forge_db)
    monkeypatch.setattr(sr, "state", orch.state)
    # 状态聚合 / 取消一律读 Agent 任务表：把表方法挂到内存 DB 替身上
    monkeypatch.setattr(orch.forge_db, "list_agent_tasks",
                        tasks.list_agent_tasks, raising=False)
    monkeypatch.setattr(orch.forge_db, "update_agent_task",
                        tasks.update_agent_task, raising=False)
    monkeypatch.setattr(orch.forge_db, "release_requirement_lock",
                        tasks.release_requirement_lock, raising=False)
    monkeypatch.setattr(sr, "api_create_task", launcher)
    monkeypatch.setattr(deps, "db", orch.forge_db)   # _require_requirement_access 用模块级 db
    return orch, tasks, launcher


async def _fanout(stage: str, **kw):
    params = dict(provider=None, model=None, mode=None, shell_cli=None,
                  fix_mode=None, codebase_ids=None, request=admin_request())
    params.update(kw)
    return await sr.api_stage_run_fanout(stage, requirement_id=REQ, **params)


# ---------------------------------------------------------------------------
# 扇出：门禁按系统预检
# ---------------------------------------------------------------------------
async def test_fanout_blocks_only_systems_with_unconfirmed_upstream(wired):
    """research 只在订单系统确认 → plan 扇出：订单启动、支付被拦并说明缺什么。"""
    orch, _, launcher = wired
    orch.state.put("research", CB_ORDER, "# 调研（订单）", status="confirmed")
    res = await _fanout("plan")

    assert [s["codebase_id"] for s in res["started"]] == [CB_ORDER]
    assert [b["codebase_id"] for b in res["blocked"]] == [CB_PAY]
    assert res["blocked"][0]["missing"] == ["research"]
    # 展示名来自有效管道定义，前端据此给出「需先确认 X」的提示
    eff = await orch.effective_pipeline(REQ)
    assert res["blocked"][0]["missing_names"] == [eff["stages"]["research"]["label"]]
    assert launcher.started == [("plan", CB_ORDER)]


async def test_fanout_starts_all_when_every_system_ready(wired):
    orch, _, launcher = wired
    orch.state.put("research", CB_ORDER, "# 调研（订单）", status="confirmed")
    orch.state.put("research", CB_PAY, "# 调研（支付）", status="confirmed")
    res = await _fanout("plan")
    assert sorted(s["codebase_id"] for s in res["started"]) == sorted([CB_ORDER, CB_PAY])
    assert res["blocked"] == [] and res["total"] == 2
    # 每个系统各一条任务，锁按「阶段」粒度（同需求不同系统因此可并行）
    assert sorted(launcher.started) == sorted([("plan", CB_ORDER), ("plan", CB_PAY)])
    assert set(launcher.lock_scopes) == {"stage"}


async def test_fanout_does_not_restart_running_system(wired):
    """已在运行的系统不重复启动（否则与单系统接口一样会造成双跑）。"""
    orch, _, launcher = wired
    orch.state.put("research", CB_ORDER, "x", status="confirmed")
    orch.state.put("research", CB_PAY, "x", status="confirmed")
    launcher.running[("plan", CB_ORDER)] = "t-plan-order"   # 该系统的任务已在跑

    res = await _fanout("plan")
    assert [x["codebase_id"] for x in res["already_running"]] == [CB_ORDER]
    assert [s["codebase_id"] for s in res["started"]] == [CB_PAY]
    assert launcher.started == [("plan", CB_PAY)]


async def test_fanout_falls_back_to_single_system_without_bindings(wired):
    """需求未绑定代码库 → 回退「无系统」单跑，与改造前口径一致。"""
    orch, _, _ = wired
    orch.forge_db.bindings = []
    res = await _fanout("research")
    assert [(s["codebase_id"], s["name"]) for s in res["started"]] == [
        (None, "默认（未分系统）")]
    assert res["started"][0].get("task_id")


async def test_fanout_rejects_unknown_codebase(wired):
    """显式指定未绑定的系统 → 400，避免在不存在 / 已解绑的系统上起空跑。"""
    with pytest.raises(HTTPException) as e:
        await _fanout("plan", codebase_ids="requirement_codebases:zz")
    assert e.value.status_code == 400


async def test_fanout_rejects_stage_not_in_pipeline(wired):
    with pytest.raises(HTTPException) as e:
        await _fanout("no_such_stage")
    assert e.value.status_code == 400


# ---------------------------------------------------------------------------
# 聚合状态
# ---------------------------------------------------------------------------
async def test_status_all_lists_bound_systems_including_idle(wired):
    """已绑定但从未运行的系统也要列出（status=idle），否则前端拿不到完整系统清单。"""
    orch, tasks, _ = wired
    tasks.add("plan", CB_ORDER, "done")
    res = await sr.api_stage_run_status_all("plan", requirement_id=REQ,
                                            request=admin_request())
    assert [(s["codebase_id"], s["status"]) for s in res["systems"]] == [
        (CB_ORDER, "done"), (CB_PAY, "idle"),
    ]
    assert res["running"] is False


async def test_status_all_reports_running_and_names(wired):
    orch, tasks, _ = wired
    tasks.add("plan", CB_PAY, "running")
    res = await sr.api_stage_run_status_all("plan", requirement_id=REQ,
                                            request=admin_request())
    assert res["running"] is True
    pay = [s for s in res["systems"] if s["codebase_id"] == CB_PAY][0]
    assert pay["name"] == BINDINGS[1]["name"] and pay["running"] is True


# ---------------------------------------------------------------------------
# 并发安全：反思结论不串系统
# ---------------------------------------------------------------------------
async def _drain(agen):
    out = []
    async for ev in agen:
        out.append(ev)
    return out


async def test_concurrent_runs_keep_reflection_isolated(wired):
    """同一阶段在两个系统并发运行时，各自反思结论必须落在自己的记录上。

    这是并发改造的回归守卫：反思结论曾存在编排器（进程级单例）的属性上，
    两轮并发会互相覆盖——晚结束的系统会把早结束系统的结论写成自己的。
    """
    orch, _, _ = wired

    async def fake_run_doc(stage, requirement_id, provider, model,
                           code_changes="", codebase_id=None, fix_feedback=""):
        # 让订单系统先产出、支付系统后产出，制造真实交错
        await asyncio.sleep(0.02 if codebase_id == CB_ORDER else 0)
        yield {"type": "content", "text": f"# 产出\n\nCB={codebase_id}\n\n结论：可实现。\n"}

    async def fake_reflect(stage, requirement_id, full, acceptance, provider, model,
                           verifications=None):
        cb = re.search(r"CB=(\S+)", full).group(1)
        # 时序刻意构造成「旧实现必踩」：
        #   支付系统较晚才算出结论、拿到结论后立刻结束（读取紧随写入）；
        #   订单系统更早算出结论、但要在流里停留一会儿才结束。
        # 于是订单系统结束时的「读取」落在支付系统「写入」之后——若结论存在进程级
        # 单例属性上，订单系统会读到支付系统的结论（本用例 assert 即为该串扰的守卫）。
        await asyncio.sleep(0.10 if cb == CB_PAY else 0)
        yield {"type": "reflection_result",
               "data": {"items": [{"criterion": f"独自-{cb}", "met": True}]}}
        await asyncio.sleep(0.20 if cb == CB_ORDER else 0)
        yield {"type": "content", "text": "反思正文"}

    orch._run_doc = fake_run_doc
    orch._reflect_on_acceptance = fake_reflect
    orch._probe_proxy = lambda: True
    orch.default_provider = "ollama"
    orch.llm = type("L", (), {"default_provider": "ollama"})()

    await asyncio.gather(
        _drain(orch.run_stage("research", REQ, codebase_id=CB_ORDER)),
        _drain(orch.run_stage("research", REQ, codebase_id=CB_PAY)),
    )

    rec_order = orch.state.records[("research", CB_ORDER)]
    rec_pay = orch.state.records[("research", CB_PAY)]
    assert rec_order["reflection"]["items"][0]["criterion"] == f"独自-{CB_ORDER}"
    assert rec_pay["reflection"]["items"][0]["criterion"] == f"独自-{CB_PAY}"


# ---------------------------------------------------------------------------
# 会话终态：没产出的一轮不能显示成「完成」
# ---------------------------------------------------------------------------
async def _wait_terminal(session, timeout: float = 3.0) -> str:
    """等会话进入终态（_mark 通过 ensure_future 异步落状态，需让出事件循环）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if session.status in ("done", "error", "blocked"):
            return session.status
        await asyncio.sleep(0.01)
    raise AssertionError(f"会话未进入终态（当前 {session.status}）")


async def test_session_marked_error_when_run_produced_nothing():
    """run_stage 上报 run_failed（如体量预检拦截）时，会话必须标 error。

    否则并行视图会把「什么都没产出」的系统显示成「完成」——用户会以为它跑成功了。
    """
    from forge.stage_run_manager import StageRunManager

    class NothingOrch:
        async def run_stage(self, stage, requirement_id, **kw):
            yield {"type": "run_failed", "reason": "提示词体量超限，已阻止运行", "stage": stage}

    mgr = StageRunManager()
    mgr.orchestrator = NothingOrch()
    session, existing = await mgr.start(REQ, "research")
    assert existing is None
    assert await _wait_terminal(session) == "error"
    assert "体量超限" in (session.error or "")
    # run_failed 不推给前端：带 error 键的会被前端当终止信号，吞掉后续 done
    assert all(e.get("type") != "run_failed" for e in session.events)


async def test_session_keeps_structured_failure_reason():
    """P0-1 / M1-1：run_failed 带结构化 failure_reason 时须保留在会话上。

    M1-2 的 stage_runs 埋点与「按 reason 分流统计」（拦截率≠失败率）依赖这个字段。
    """
    from forge.stage_run_manager import StageRunManager

    class FatalOrch:
        async def run_stage(self, stage, requirement_id, **kw):
            yield {"type": "run_failed", "reason": "上游模型服务不可达（text）",
                   "failure_reason": "upstream_error", "stage": stage}

    mgr = StageRunManager()
    mgr.orchestrator = FatalOrch()
    session, existing = await mgr.start(REQ, "research")
    assert existing is None
    assert await _wait_terminal(session) == "error"
    assert session.failure_reason == "upstream_error"
    # 展示文案仍进 error（用户可见）
    assert "不可达" in (session.error or "")


async def test_session_stays_done_when_run_produced_output():
    from forge.stage_run_manager import StageRunManager

    class OkOrch:
        async def run_stage(self, stage, requirement_id, **kw):
            yield "正文"

    mgr = StageRunManager()
    mgr.orchestrator = OkOrch()
    session, _ = await mgr.start(REQ, "research")
    assert await _wait_terminal(session) == "done"
    assert session.error is None


async def test_run_manager_writes_stage_run_on_success(tmp_path):
    """P0-4 / M1-2：_run 成功后必须落 stage_runs 终态记录（接线回归）。

    单测 StageRunStore 与 compute_run_stats 不能证明 _run 真的调用了埋点——
    这里注入真实文件 store，验证接线、attempt_no 覆盖写、终态字段齐全。
    """
    import asyncio
    from forge.stage_run_manager import StageRunManager
    from forge.store.runs_store import StageRunStore

    class OkOrch:
        async def run_stage(self, stage, requirement_id, **kw):
            yield "正文"

    store = StageRunStore(state_dir=str(tmp_path))
    mgr = StageRunManager()
    mgr.orchestrator = OkOrch()
    mgr.run_store = store
    session, _ = await mgr.start(REQ, "research", provider="vllm", model="chat-nothink")
    assert await _wait_terminal(session) == "done"
    # 等埋点协程落盘（_record_run 是 await 的，但 _mark 的 finished_at 用 ensure_future）
    await asyncio.sleep(0.05)

    rec = await store.get_run(session.attempt_no)
    assert rec is not None, "成功后未落 stage_runs 记录"
    assert rec["status"] == "done"
    assert rec["outcome"] == "success"
    assert rec["planned_provider"] == "vllm"
    assert rec["planned_model"] == "chat-nothink"
    assert "served_by.actual" in rec["pending_fields"]  # 未采集字段显式标注
    # 三次覆盖写只留一行
    assert len(list(tmp_path.glob("*.json"))) == 1


async def test_run_manager_writes_failed_with_reason(tmp_path):
    """P0-4 / M1-2：run_failed → stage_runs failed + 结构化 reason。"""
    import asyncio
    from forge.stage_run_manager import StageRunManager
    from forge.store.runs_store import StageRunStore

    class FatalOrch:
        async def run_stage(self, stage, requirement_id, **kw):
            yield {"type": "run_failed", "reason": "超时",
                   "failure_reason": "timeout", "stage": stage}

    store = StageRunStore(state_dir=str(tmp_path))
    mgr = StageRunManager()
    mgr.orchestrator = FatalOrch()
    mgr.run_store = store
    session, _ = await mgr.start(REQ, "research")
    assert await _wait_terminal(session) == "error"
    await asyncio.sleep(0.05)

    rec = await store.get_run(session.attempt_no)
    assert rec["outcome"] == "failed"
    assert rec["failure_reason"] == "timeout"

    stats = await store.stats(REQ)
    assert stats["failed"] == 1
    assert stats["failure_rate"] == 1.0  # 唯一终态是 failed，分母=1


async def test_catch_all_exception_marks_session_error_and_run_failed(tmp_path):
    """兜底异常闭环：真实编排器运行器中途抛异常 → 会话 error、stage_runs failed。

    此前 run_stage 的兜底 except 只播 banner、不发 run_failed，run_manager 的
    failure 恒为 None → 会话标 done、stage_runs 记 outcome=success（假成功，
    还进成功率分子）。这里用真实编排器 + 真实文件 run_store 钉住整条接线。
    """
    from forge.stage_run_manager import StageRunManager
    from forge.store.runs_store import StageRunStore

    orch = make_orchestrator()
    orch._probe_proxy = lambda: True

    async def _boom(*a, **k):
        yield {"type": "content", "text": "半截正文"}
        raise RuntimeError("connection reset by peer")

    orch._run_doc = _boom
    store = StageRunStore(state_dir=str(tmp_path))
    mgr = StageRunManager()
    mgr.orchestrator = orch
    mgr.run_store = store
    session, _ = await mgr.start(REQ, "research", codebase_id="")
    assert await _wait_terminal(session) == "error"
    assert session.failure_reason == "upstream_error"
    await asyncio.sleep(0.05)

    rec = await store.get_run(session.attempt_no)
    assert rec is not None
    assert rec["status"] == "error"
    assert rec["outcome"] == "failed"
    assert rec["failure_reason"] == "upstream_error"
    assert "connection reset by peer" in (rec.get("reason_detail") or "")
    stats = await store.stats(REQ)
    assert stats["failed"] == 1 and stats["succeeded"] == 0
    assert stats["failure_reason_breakdown"] == {"upstream_error": 1}
    # 半截产出不落草稿
    assert ("research", "") not in orch.state.records
