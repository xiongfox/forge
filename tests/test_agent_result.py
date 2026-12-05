"""结果提交应用器：原子写回 + 幂等 + 越界拒绝。

这三条是拆分后最容易退化的地方：
- 不幂等 → 断网重传把同一份产出重复落库 / 报错，用户看到「保存失败」但数据其实已到；
- 不校验归属 → 一个配错的节点能把 A 需求的产出写进 B 需求，且事后没有任何痕迹；
- 把晚到结果当冲突丢掉 → 租约超时误判后，真正跑完的那次产出被白扔。
"""

import pytest

from forge.agent_result import ResultConflict, ResultScopeError, apply_result
from forge.store.backend import stage_state_rid
from forge.store.common import norm_mid, review_findings_rid, review_scope_rid

REQ = "requirements:req1"
OTHER = "requirements:req2"


class FakeDB:
    def __init__(self):
        self.states = {}
        self.findings = {}
        self.scope = {}
        self.gates = []
        self.tasks = {}
        self.runs = []
        # 版本链（内存版）：只为验证「冲突不移动指针 / 内容不变不涨版本」这两条不变量
        self.revisions = []
        self.released = []

    async def upsert_stage_state(self, rid, data):
        self.states[rid] = data

    async def save_review_findings(self, requirement_id, content_hash, findings):
        rid = review_findings_rid(requirement_id)
        self.findings[rid] = {"content_hash": content_hash, "findings": findings}
        return self.findings[rid]

    async def save_review_scope_state(self, requirement_id, data, codebase_id=None):
        rid = review_scope_rid(requirement_id, codebase_id)
        self.scope[(rid, codebase_id)] = data
        return data

    async def delete_review_scope_state(self, requirement_id, codebase_id=None):
        rid = review_scope_rid(requirement_id, codebase_id)
        self.scope.pop((rid, codebase_id), None)

    async def save_gate_result(self, *a, **kw):
        self.gates.append({"args": a, "kwargs": kw})
        # 与真实实现同形：返回实际生效的那一条（含 discarded 标记），调用方据此计数
        return {"passed": a[3] if len(a) > 3 else None, "discarded": False}

    async def update_agent_task(self, task_id, patch):
        self.tasks[task_id] = {**self.tasks.get(task_id, {}), **patch}

    # ---- 署名用到的身份查询 ----
    async def get_agent_node(self, node_id):
        return {"node_id": node_id, "label": f"机器 {node_id}", "owner_user": "users:alice"}

    async def get_user(self, user_id):
        return {"id": user_id, "username": "alice", "display_name": "爱丽丝"}

    # ---- 版本链 ----
    def _revs(self, requirement_id, stage_id, codebase_id):
        mid = norm_mid(requirement_id)
        return [r for r in self.revisions
                if r["requirement_id"] == mid and r["stage_id"] == stage_id
                and r["codebase_id"] == (codebase_id or "")]

    async def get_current_revision(self, requirement_id, stage_id, codebase_id=None):
        rows = self._revs(requirement_id, stage_id, codebase_id)
        current = [r for r in rows if r["status"] == "current"]
        return (current or rows or [None])[-1]

    async def append_stage_revision(self, requirement_id, stage_id, codebase_id=None,
                                    content="", **kw):
        rows = self._revs(requirement_id, stage_id, codebase_id)
        if rows and rows[-1]["content"] == content and rows[-1]["status"] != "conflict":
            return {**rows[-1], "unchanged": True}
        no = (rows[-1]["revision_no"] if rows else 0) + 1
        status = kw.get("status") or "current"
        if status == "current":
            for r in rows:
                if r["status"] == "current":
                    r["status"] = "superseded"
        rec = {"requirement_id": norm_mid(requirement_id), "stage_id": stage_id,
               "codebase_id": codebase_id or "", "revision_no": no, "content": content,
               "content_hash": f"h{no}", "status": status,
               "source": kw.get("source"), "actor_user": kw.get("actor_user"),
               "actor_label": kw.get("actor_label"), "actor_node": kw.get("actor_node"),
               "execution_id": kw.get("execution_id"), "model": kw.get("model"),
               "created_at": "2026-01-01T00:00:00"}
        self.revisions.append(rec)
        return rec

    async def release_requirement_lock(self, requirement_id, task_id=None, reason=None,
                                       scope_key=None):
        self.released.append({"requirement_id": norm_mid(requirement_id),
                              "task_id": task_id, "scope_key": scope_key})
        return True

    # StageRunStore 需要的原语（真实实现里是 SurrealQL 出口）
    async def ensure_schema(self):
        return None

    @staticmethod
    def _rid_obj(rid):
        return rid

    async def _q(self, query, params=None):
        self.runs.append((query, params))
        return [{"result": []}]


def _task(**over):
    task = {"task_id": "t1", "type": "stage_run", "requirement_id": REQ,
            "stage": "product_design", "codebase_id": "cb1", "attempt_no": "a1",
            "status": "running", "lease_owner": "node_1", "execution_id": None}
    task.update(over)
    return task


def _payload(**over):
    payload = {
        "execution_id": "a1",
        "attempt_no": "a1",
        "outcome": "success",
        "writes": {
            "stage_states": {
                stage_state_rid(REQ, "product_design", "cb1"): {
                    "requirement_id": REQ, "stage_id": "product_design",
                    "codebase_id": "cb1", "status": "draft", "draft_content": "产出"},
            },
            "runs": [{"attempt_no": "a1", "requirement_id": REQ,
                      "stage_id": "product_design", "status": "done"}],
        },
        "gate": {"passed": True, "blockers": [], "evaluated_at": "2026-01-01T00:00:00",
                 "node_id": "node_1", "config_version": "v1"},
    }
    payload.update(over)
    return payload


async def test_apply_writes_and_converge_task():
    db = FakeDB()
    task = _task()
    out = await apply_result(db, task, _payload())

    assert out["ok"] is True and out["duplicate"] is False and out["late_upload"] is False
    assert out["applied"]["stage_states"] == 1
    rid = stage_state_rid(REQ, "product_design", "cb1")
    assert db.states[rid]["draft_content"] == "产出"
    # 运行埋点经 StageRunStore 落库（UPSERT 走 _q）
    assert any("UPSERT" in q for q, _ in db.runs)
    # 门禁结论只存不重算（位置参数：需求 / 阶段 / 系统 / passed / blockers / ...）
    assert db.gates and db.gates[0]["args"][3] is True
    # 任务收敛
    assert db.tasks["t1"]["status"] == "done"
    assert db.tasks["t1"]["outcome"] == "success"
    assert db.tasks["t1"]["execution_id"] == "a1"


async def test_duplicate_submission_is_idempotent():
    db = FakeDB()
    task = _task(status="done", execution_id="a1")
    out = await apply_result(db, task, _payload())
    assert out["duplicate"] is True
    assert db.states == {} and db.tasks == {}


async def test_other_execution_cannot_overwrite_terminal_task():
    db = FakeDB()
    task = _task(status="done", execution_id="a1")
    with pytest.raises(ResultConflict):
        await apply_result(db, task, _payload(execution_id="a2"))


async def test_execution_id_mismatch_rejected():
    db = FakeDB()
    with pytest.raises(ResultConflict):
        await apply_result(db, _task(), _payload(execution_id="other"))


async def test_late_upload_accepted_after_lease_timeout():
    """租约超时是「我们以为节点没了」，真实结果回来就该收敛，而不是丢进冲突。"""
    db = FakeDB()
    out = await apply_result(db, _task(status="interrupted"), _payload())
    assert out["late_upload"] is True
    assert db.tasks["t1"]["status"] == "done"


async def test_cross_requirement_write_rejected():
    db = FakeDB()
    bad = _payload()
    bad["writes"]["stage_states"] = {
        stage_state_rid(OTHER, "product_design", "cb1"): {
            "requirement_id": OTHER, "stage_id": "product_design",
            "draft_content": "别人的产出"}}
    with pytest.raises(ResultScopeError):
        await apply_result(db, _task(), bad)
    assert db.states == {}


async def test_runs_from_other_requirement_rejected():
    db = FakeDB()
    bad = _payload()
    bad["writes"]["runs"] = [{"attempt_no": "a1", "requirement_id": OTHER}]
    with pytest.raises(ResultScopeError):
        await apply_result(db, _task(), bad)


async def test_unknown_write_section_rejected():
    """闭集拒绝：多出来的一类写说明两端版本不一致，静默丢弃会变成「产出没了」。"""
    db = FakeDB()
    bad = _payload()
    bad["writes"]["secret_extra"] = {"x": 1}
    with pytest.raises(ValueError):
        await apply_result(db, _task(), bad)


async def test_bad_outcome_and_missing_execution_id():
    db = FakeDB()
    with pytest.raises(ValueError):
        await apply_result(db, _task(), _payload(outcome="weird"))
    p = _payload()
    p.pop("execution_id")
    with pytest.raises(ValueError):
        await apply_result(db, _task(), p)


async def test_review_writes_scoped():
    db = FakeDB()
    p = _payload()
    p["writes"]["review_findings"] = {
        review_findings_rid(REQ): {"content_hash": "h1", "findings": [{"id": "f1"}]}}
    p["writes"]["review_scope"] = [{"codebase_id": "", "data": {"confirmed": True}}]
    await apply_result(db, _task(), p)
    assert db.findings[review_findings_rid(REQ)]["content_hash"] == "h1"
    # codebase_id 为空 → 「无系统」共享记录（cb 归一为 None）
    assert db.scope[(review_scope_rid(REQ, None), None)] == {"confirmed": True}


async def test_review_scope_tombstone_deletes():
    db = FakeDB()
    db.scope[(review_scope_rid(REQ, "cb1"), "cb1")] = {"confirmed": True}
    p = _payload()
    p["writes"]["review_scope"] = [{"codebase_id": "cb1", "data": None}]
    await apply_result(db, _task(), p)
    assert (review_scope_rid(REQ, "cb1"), "cb1") not in db.scope


# ---------------------------------------------------------------------------
# 版本链与署名（多人共享后最容易退化的三条）
# ---------------------------------------------------------------------------
async def test_revision_carries_actor_node_and_model():
    """署名必须落到 revision 上，且执行人取自节点归属人（不是发起人、不是节点自报）。"""
    db = FakeDB()
    p = _payload()
    p["run_context"] = {"provider": "claude", "model": "sonnet", "config_version": "v9"}
    await apply_result(db, _task(created_by="users:bob"), p)

    rev = db.revisions[-1]
    assert rev["actor_user"] == "users:alice"      # 节点归属人
    assert rev["actor_label"] == "爱丽丝"           # 展示名
    assert rev["actor_node"] == "node_1"
    assert rev["model"] == "sonnet"
    assert rev["source"] == "agent"
    # 指针所指的那条 stage_states 也带署名，界面不必再查一次版本链
    rid = stage_state_rid(REQ, "product_design", "cb1")
    assert db.states[rid]["last_actor"] == "users:alice"
    assert db.states[rid]["last_revision_no"] == 1
    # 发起人与执行人分开记录：谁点的不等于谁跑的
    assert db.states[rid]["requested_by"] == "users:bob"


async def test_identical_content_does_not_grow_revision_chain():
    """同一份正文重传 / 重复保存不涨版本号，否则变更记录全是「无变化」噪声。"""
    db = FakeDB()
    await apply_result(db, _task(), _payload())
    assert len(db.revisions) == 1

    await apply_result(db, _task(attempt_no="a2", execution_id=None, status="running"),
                       _payload(execution_id="a2"))
    assert len(db.revisions) == 1        # 内容一致 → 不新增
    assert db.revisions[0]["status"] == "current"


async def test_stale_base_conflict_keeps_pointer_and_reports():
    """别人先交了更新的一版：新正文进链但标 conflict、**不移动指针**，等人工决定。"""
    db = FakeDB()
    await apply_result(db, _task(), _payload())                 # r1（current）

    # 第二个执行基于 r1 起跑，但服务端已被第三个人推进到 r2
    db.revisions.append({"requirement_id": REQ, "stage_id": "product_design",
                         "codebase_id": "cb1", "revision_no": 2, "content": "别人的新版",
                         "content_hash": "h2", "status": "current",
                         "execution_id": "other-exec", "created_at": "2026-02-01T00:00:00"})

    p = _payload(execution_id="a3")
    p["base_revisions"] = {"product_design|cb1": 1}
    p["writes"]["stage_states"][stage_state_rid(REQ, "product_design", "cb1")]["draft_content"] = "我这份"
    out = await apply_result(db, _task(attempt_no="a3", execution_id=None), p)

    assert out["ok"] is True and len(out["conflicts"]) == 1
    assert out["conflicts"][0]["current_revision_no"] == 2
    # 指针仍是别人的 r2（服务端草稿未被本次写的「我这份」覆盖）
    assert db.states[stage_state_rid(REQ, "product_design", "cb1")]["draft_content"] == "产出"
    conflict = [r for r in db.revisions if r["status"] == "conflict"]
    assert conflict and conflict[0]["content"] == "我这份"
    assert db.tasks["t1"]["status"] == "done"      # 执行记录照常收敛，不被冲突吞掉


async def test_same_execution_resubmit_is_not_a_conflict():
    """自己的重传不能被判成并发冲突（否则断网补发永远失败）。"""
    db = FakeDB()
    await apply_result(db, _task(), _payload())
    p = _payload()
    p["base_revisions"] = {"product_design|cb1": 1}
    p["writes"]["stage_states"][stage_state_rid(REQ, "product_design", "cb1")]["draft_content"] = "改过"
    out = await apply_result(db, _task(attempt_no="a1", execution_id=None, status="running"), p)
    assert out["conflicts"] == []
    assert db.revisions[-1]["status"] == "current"


async def test_lock_released_after_result():
    """结果提交（无论成败）都要放锁：失败不放会让需求被锁死 30 分钟。"""
    db = FakeDB()
    await apply_result(db, _task(), _payload(outcome="failed", failure_reason="nonzero_exit"))
    assert db.released and db.released[0]["requirement_id"] == REQ
    assert db.released[0]["task_id"] == "t1"
