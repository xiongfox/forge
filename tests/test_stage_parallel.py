"""同系统内的并行起跑（同层阶段一起跑）。

DAG 编排（上游怎么连）由 `tests/test_stage_dag.py` 覆盖；本文件只管**运行侧**：
同层的兄弟阶段互不为上游，因此可以在一个系统里同时起跑，且门禁预检要按阶段逐个
如实回报「缺哪个上游」。

「同层」由 layer 派生（依赖深度），parallel_group 是层内首个阶段——所以组内成员
的上游天然相同，不存在「A 还没产出、B 按旧产出往下跑」的错序。
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from conftest import REQ
from test_pipeline_customization import make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl
import forge.api.stage_run as sr


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


class FakeTaskLauncher:
    """替身：`sr.api_create_task`（建任务的唯一实现）。

    并行组 / 扇出现在**只登记 Agent 任务**（控制面不执行），因此这里断言的是
    「有没有按阶段各建一条任务、锁粒度对不对」，而不是本地 run_manager 有没有起会话。
    """

    def __init__(self):
        self.started = []          # [(stage, codebase_id)]
        self.lock_scopes = []      # 每次建任务声明的锁粒度
        self.running = {}          # (stage, cb) → task_id（模拟已在跑）
        self.locked = set()        # stage 名 → 模拟被别人占着

    async def __call__(self, request, body):
        from fastapi import HTTPException
        stage = body.get("stage") or ""
        cb = body.get("codebase_id") or ""
        self.lock_scopes.append(body.get("lock_scope") or "")
        if stage in self.locked:
            raise HTTPException(status_code=409, detail={
                "code": "requirement_locked", "message": "被别人占着", "holder": {"x": 1}})
        if (stage, cb) in self.running:
            return {"task_id": self.running[(stage, cb)], "deduplicated": True}
        self.started.append((stage, cb))
        self.running[(stage, cb)] = f"t-{stage}"
        return {"task_id": f"t-{stage}", "deduplicated": False}


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch()
    launcher = FakeTaskLauncher()
    monkeypatch.setattr(pl, "db", pdb)
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", pdb)
    monkeypatch.setattr(sr, "orchestrator", orch)
    monkeypatch.setattr(sr, "state", orch.state)
    monkeypatch.setattr(sr, "db", pdb)
    # 建任务/去重/抢锁的唯一实现被替身接管：本文件只验证「起跑编排」这一层
    monkeypatch.setattr(sr, "api_create_task", launcher)
    return orch, pdb, launcher


async def set_parallel(stage_id: str, parallel: bool = True):
    """走真实端点：并行快捷开关会把声明落成 needs（上游取上一阶段的上游）。"""
    return await pl.set_stage_parallel(
        REQ, pl.PipelineParallelReq(stage_id=stage_id, parallel=parallel),
        admin_request())


def _rows(view):
    return {s["id"]: s for s in view["stages"]}


# ---------------------------------------------------------------------------
# 快捷开关 = needs 的语法糖
# ---------------------------------------------------------------------------
async def test_parallel_shortcut_writes_needs_of_previous_stage(wired):
    """build 并行 → 上游取上一阶段(design)的上游，于是两者同层。"""
    orch, _, _ = wired
    view = await set_parallel("build")
    row = _rows(view)["build"]

    assert row["needs"] == ["research", "plan"]
    assert row["input_doc_types"] == ["research", "plan"]
    assert row["parallel"] is True and row["parallel_group"] == "design"


async def test_parallel_can_be_cancelled_back_to_default(wired):
    """取消并行 = 断开该阶段的上游（默认口径：独立节点，不回到任何隐含依赖）。"""
    orch, _, _ = wired
    await set_parallel("build")
    view = await set_parallel("build", False)
    row = _rows(view)["build"]

    assert row["needs"] is None and row["needs_declared"] is False
    assert row["input_doc_types"] == []
    assert row["parallel"] is False


async def test_parallel_rejected_on_first_stage(wired):
    _, _, _ = wired
    with pytest.raises(HTTPException) as e:
        await set_parallel("research")
    assert e.value.status_code == 400
    assert "首个" in e.value.detail


async def test_parallel_rejected_on_disabled_stage(wired):
    _, _, _ = wired
    await pl.set_stage_enabled(
        REQ, pl.PipelineEnabledReq(stage_id="build", enabled=False), admin_request())
    with pytest.raises(HTTPException) as e:
        await set_parallel("build")
    assert e.value.status_code == 400


async def test_reset_clears_parallel_sugar(wired):
    _, _, _ = wired
    await set_parallel("build")
    view = await pl.reset_pipeline(REQ, admin_request())
    row = _rows(view)["build"]
    assert row["needs"] is None
    # 恢复默认 = 清空全部依赖声明 → 独立节点
    assert row["input_doc_types"] == []


# ---------------------------------------------------------------------------
# 同层并行起跑
# ---------------------------------------------------------------------------
async def group_run(ids, **kw):
    params = dict(requirement_id=REQ, stages=",".join(ids),
                  codebase_id=None, request=admin_request())
    params.update(kw)
    return await sr.api_stage_group_run(**params)


async def _confirm(*stages):
    for sid in stages:
        orch = _orch_ref[0]
        orch.state.put(sid, None, f"# {sid}", status="confirmed")


# 简化：由 fixture 写入模块级引用，供 _confirm 取 orch
_orch_ref = [None]


@pytest.fixture(autouse=True)
def _remember_orch(wired):
    _orch_ref[0] = wired[0]
    yield


async def test_group_run_starts_all_members_of_one_layer(wired):
    orch, _, rm = wired
    await set_parallel("build")          # build 与 design 同层
    await _confirm("research", "plan")

    res = await group_run(["design", "build"])
    assert res["started"] == 2 and res["blocked"] == 0
    assert [s["stage"] for s in res["stages"] if s["status"] == "started"] == [
        "design", "build"]
    assert sorted(rm.started) == sorted([("design", ""), ("build", "")])
    # 组内成员各自一条任务，且都按「阶段」粒度取锁（= 同需求可并行）
    assert set(rm.lock_scopes) == {"stage"}
    assert all(s.get("task_id") for s in res["stages"])


async def test_group_run_rejects_stage_outside_any_layer(wired):
    orch, _, _ = wired
    with pytest.raises(HTTPException) as e:
        await group_run(["plan", "design"])
    assert e.value.status_code == 400
    assert "未加入任何并行段" in e.value.detail


async def test_group_run_rejects_mixed_layers(wired):
    """跨层混跑会绕过依赖顺序（test 本该等 review 产出），必须拒绝。"""
    orch, _, _ = wired
    # 第 2 层：plan / design（design 只依赖 research）；第 3 层：build / test
    await pl.set_stage_needs(
        REQ, pl.PipelineNeedsReq(stage_id="design", needs=["research"]), admin_request())
    await pl.set_stage_needs(
        REQ, pl.PipelineNeedsReq(stage_id="test", needs=["plan"]), admin_request())
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["design"]["parallel_group"] == "plan"
    assert eff["stages"]["test"]["parallel_group"] == "build"

    with pytest.raises(HTTPException) as e:
        await group_run(["design", "test"])
    assert e.value.status_code == 400
    assert "同一并行组" in e.value.detail


async def test_group_run_reports_blocked_members_with_missing_upstream(wired):
    """共同上游未确认 → 组内成员逐个被拦下，如实回报缺哪个上游。"""
    orch, _, rm = wired
    await set_parallel("build")
    res = await group_run(["design", "build"])

    assert res["started"] == 0 and res["blocked"] == 2
    assert all(s["missing"] for s in res["stages"])
    eff = await orch.effective_pipeline(REQ)
    assert "research" in res["stages"][0]["missing"]
    assert res["stages"][0]["missing_names"][0] == eff["stages"]["research"]["label"]
    assert rm.started == []


async def test_group_run_skips_already_running_member(wired):
    orch, _, rm = wired
    await set_parallel("build")
    await _confirm("research", "plan")
    rm.running[("design", "")] = "t-design"   # 该阶段已有在跑的任务

    res = await group_run(["design", "build"])
    assert [s["stage"] for s in res["stages"] if s["status"] == "already_running"] == [
        "design"]
    assert rm.started == [("build", "")]


async def test_group_run_reports_locked_member_with_holder(wired):
    """被别人占着 ≠ 已在跑：前者本机无从订阅，必须带回文案与持有者。"""
    orch, _, rm = wired
    await set_parallel("build")
    await _confirm("research", "plan")
    rm.locked.add("build")

    res = await group_run(["design", "build"])
    locked = [s for s in res["stages"] if s["status"] == "locked"]
    assert [s["stage"] for s in locked] == ["build"]
    assert locked[0]["message"] and locked[0]["locked_by"] == {"x": 1}
    assert res["started"] == 1


async def test_group_run_requires_two_stages(wired):
    _, _, _ = wired
    with pytest.raises(HTTPException) as e:
        await group_run(["design"])
    assert e.value.status_code == 400


async def test_group_run_rejects_unknown_stage(wired):
    _, _, _ = wired
    with pytest.raises(HTTPException) as e:
        await group_run(["design", "ghost"])
    assert e.value.status_code == 400
    assert "不在当前需求的有效管道" in e.value.detail
