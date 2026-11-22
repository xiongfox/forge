"""任务租约：认领原子性 / 续租 / 超时收敛。

真实实现用条件更新（`WHERE id = $tid AND status = 'pending'`）保证「先查后改」之间
不会双抢。这里用一个只实现该语义的内存替身，锁定三条行为：

1. 同一条 pending 只能被认领一次（第二次返回 None，而不是再抢一遍）；
2. 心跳续租只推自己持有的任务，别人的不动；
3. 租约过期的 claimed/running 收敛为 `interrupted`，**且不写 failure_reason**
   （那是 10 值闭集，混进生命周期事件会污染失败归因）。
"""

from datetime import datetime, timedelta

import pytest

from forge.store.db_agent import AgentRepoMixin


class FakeAgentDB(AgentRepoMixin):
    """只实现 agent_tasks 相关语句的内存替身（语义与 SurrealQL 版本一一对应）。"""

    def __init__(self):
        self.tasks = {}     # rid -> record
        self.queries = []

    @staticmethod
    def _rid_obj(rid):
        return rid

    @staticmethod
    def _id_str(v):
        return v if isinstance(v, str) else str(v)

    async def _q(self, query, params=None):
        params = params or {}
        self.queries.append(query)
        if query.startswith("SELECT * FROM agent_tasks WHERE status = 'pending'"):
            rows = [dict(r) for r in self.tasks.values()
                    if r.get("status") == "pending"]
            rows.sort(key=lambda r: r.get("created_at") or "")
            return rows[:5]
        if query.startswith("UPDATE agent_tasks SET status = 'claimed'"):
            rid = self._id_str(params["tid"])
            rec = self.tasks.get(rid)
            if not rec or rec.get("status") != "pending":
                return []          # 条件不成立 → 空结果（这就是「抢输了」）
            rec.update({"status": "claimed", "lease_owner": params["node"],
                        "lease_expires_at": params["exp"], "claimed_at": params["now"]})
            return [dict(rec)]
        if query.startswith("SELECT * FROM agent_tasks WHERE status IN"):
            return [dict(r) for r in self.tasks.values()
                    if r.get("status") in ("claimed", "running")]
        if query.startswith("SELECT * FROM agent_tasks WHERE lease_owner = $node"):
            return [dict(r) for r in self.tasks.values()
                    if r.get("lease_owner") == params.get("node")
                    and r.get("status") in ("claimed", "running")]
        if query.startswith("UPDATE $rid MERGE $patch"):
            rid = self._id_str(params["rid"])
            rec = self.tasks.get(rid)
            if rec is None:
                return []
            rec.update(params.get("patch") or {})
            return [dict(rec)]
        return [{"result": []}]


def _add(db, tid, status="pending", **over):
    rec = {"id": f"agent_tasks:{tid}", "task_id": tid, "type": "stage_run",
           "requirement_id": "requirements:r1", "stage": "product_design",
           "codebase_id": "", "status": status, "created_at": "2026-01-01T00:00:00",
           "lease_owner": None, "lease_expires_at": None}
    rec.update(over)
    db.tasks[rec["id"]] = rec
    return rec


async def test_claim_once_only():
    db = FakeAgentDB()
    _add(db, "t1")
    first = await db.claim_next_agent_task("node_a")
    assert first["task_id"] == "t1" and first["status"] == "claimed"
    assert first["lease_owner"] == "node_a"
    # 已被认领 → 再拉为空（不能把同一任务发给第二个节点）
    assert await db.claim_next_agent_task("node_b") is None


async def test_claim_picks_oldest_first():
    db = FakeAgentDB()
    _add(db, "t2", created_at="2026-01-02T00:00:00")
    _add(db, "t1", created_at="2026-01-01T00:00:00")
    first = await db.claim_next_agent_task("node_a")
    assert first["task_id"] == "t1"


async def test_renew_only_touches_own_tasks():
    db = FakeAgentDB()
    _add(db, "mine", status="running", lease_owner="node_a",
         lease_expires_at="2026-01-01T00:00:00")
    _add(db, "other", status="running", lease_owner="node_b",
         lease_expires_at="2026-01-01T00:00:00")
    n = await db.renew_agent_lease("node_a", 600)
    assert n == 1
    assert db.tasks["agent_tasks:mine"]["lease_expires_at"] > "2026-01-01T00:00:00"
    assert db.tasks["agent_tasks:other"]["lease_expires_at"] == "2026-01-01T00:00:00"


async def test_expire_marks_interrupted_without_failure_reason():
    db = FakeAgentDB()
    past = (datetime.now() - timedelta(hours=2)).isoformat()
    future = (datetime.now() + timedelta(hours=2)).isoformat()
    _add(db, "stale", status="running", lease_owner="node_a", lease_expires_at=past)
    _add(db, "alive", status="running", lease_owner="node_b", lease_expires_at=future)

    marked = await db.expire_agent_tasks()
    assert marked == 1
    stale = db.tasks["agent_tasks:stale"]
    assert stale["status"] == "interrupted" and stale["outcome"] == "interrupted"
    # 生命周期事件不许写失败归因（10 值闭集）
    assert "failure_reason" not in stale
    assert db.tasks["agent_tasks:alive"]["status"] == "running"


async def test_expire_is_idempotent():
    db = FakeAgentDB()
    past = (datetime.now() - timedelta(hours=2)).isoformat()
    _add(db, "stale", status="claimed", lease_owner="node_a", lease_expires_at=past)
    assert await db.expire_agent_tasks() == 1
    assert await db.expire_agent_tasks() == 0


async def test_claimed_without_lease_is_not_expired():
    """租约字段缺失（历史数据 / 手工插入）不判失联：没有到期时间就没有「超时」。"""
    db = FakeAgentDB()
    _add(db, "no-lease", status="running", lease_owner="node_a", lease_expires_at=None)
    assert await db.expire_agent_tasks() == 0
