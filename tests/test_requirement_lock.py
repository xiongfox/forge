"""需求锁：同需求跨节点并发互斥。

真实实现靠两条 SQL 原子操作（`CREATE` 抢建 + CAS 条件更新），这里用只实现该语义的
内存替身锁定四条行为：

1. 空闲时能建锁；第二次抢同一需求返回当前持有者（不是抛错，UI 要展示是谁在跑）；
2. **已释放 / 已过期的锁能被抢占**——写死 `status='active'` 会让这类锁永久抢不到，
   表现为「需求被一个早就结束的任务锁死」；
3. 释放只能放自己那把（否则 A 结束后能把 B 正在跑的锁放掉）；
4. 强制释放写审计（谁、为什么）——这是唯一会解开别人正在跑的任务的操作。
"""

from datetime import datetime, timedelta

import pytest

from forge.store.db_agent import AgentRepoMixin, requirement_lock_rid

REQ = "requirements:req1"


class FakeLockDB(AgentRepoMixin):
    """只实现 requirement_locks 相关语句的内存替身。"""

    def __init__(self):
        self.locks = {}
        self.queries = []

    @staticmethod
    def _rid_obj(rid):
        return rid

    async def _q(self, query, params=None):
        params = params or {}
        self.queries.append(query)
        if query.startswith("CREATE $rid CONTENT $data"):
            rid = params["rid"]
            if rid in self.locks:
                raise RuntimeError("Database record already exists")
            # 真实 SurrealDB 会把 record id 回填到记录里；这里补上，
            # 否则按 id 定位的语句（过期扫描 / 续租）在替身上永远找不到记录
            self.locks[rid] = {**dict(params["data"]), "id": rid}
            return [dict(self.locks[rid])]
        if query.startswith("SELECT * FROM $rid"):
            rec = self.locks.get(params["rid"])
            return [dict(rec)] if rec else []
        if query.startswith("UPDATE $target MERGE $patch"):
            rec = self.locks.get(params["target"])
            if not rec:
                return []
            # 条件更新语义：status / holder_task_id 不匹配 → 空结果（= 抢输了）
            if "$old_status" in query and rec.get("status") != params.get("old_status"):
                return []
            if "$old" in query and str(rec.get("holder_task_id") or "") != str(params.get("old")):
                return []
            if "$tid" in query and str(rec.get("holder_task_id") or "") != str(params.get("tid")):
                return []
            if "status = 'active'" in query and rec.get("status") != "active":
                return []
            rec.update(params.get("patch") or {})
            return [dict(rec)]
        if "FROM requirement_locks WHERE status = 'active'" in query:
            return [dict(r) for r in self.locks.values() if r.get("status") == "active"]
        if "FROM requirement_locks WHERE holder_node" in query:
            return [dict(r) for r in self.locks.values()
                    if r.get("holder_node") == params.get("node")
                    and r.get("status") == "active"]
        if "FROM requirement_locks WHERE requirement_id" in query:
            return [dict(r) for r in self.locks.values()
                    if r.get("requirement_id") == params.get("mid")]
        if query.startswith("SELECT * FROM requirement_locks"):
            return [dict(r) for r in self.locks.values()]
        return [{"result": []}]


async def test_acquire_on_free_requirement():
    db = FakeLockDB()
    out = await db.acquire_requirement_lock(REQ, "t1", node_id="node_a", user="users:alice",
                                            stage="product_design")
    assert out["acquired"] is True
    assert out["holder"]["holder_task_id"] == "t1"
    assert out["holder"]["status"] == "active"
    assert requirement_lock_rid(REQ) in db.locks


async def test_second_acquirer_gets_holder_not_error():
    """抢不到要返回持有者信息：界面得能说清「张三在 MacBook-A 上跑 research」。"""
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a", user="users:alice",
                                      stage="product_design")
    out = await db.acquire_requirement_lock(REQ, "t2", node_id="node_b", user="users:bob",
                                            stage="product_design")
    assert out["acquired"] is False
    assert out["holder"]["holder_task_id"] == "t1"
    assert out["holder"]["holder_user"] == "users:alice"
    # 锁没有被覆盖
    assert db.locks[requirement_lock_rid(REQ)]["holder_task_id"] == "t1"


async def test_expired_lock_can_be_taken_over():
    """过期 = 节点失联，锁必须能被下一个人拿走（否则需求被永久锁死）。"""
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a")
    rid = requirement_lock_rid(REQ)
    db.locks[rid]["expires_at"] = (datetime.now() - timedelta(hours=1)).isoformat()

    out = await db.acquire_requirement_lock(REQ, "t2", node_id="node_b")
    assert out["acquired"] is True
    assert db.locks[rid]["holder_task_id"] == "t2"
    assert out["taken_over_from"] == "t1"


async def test_released_lock_can_be_taken_over():
    """已释放的锁状态是 `released`，条件里写死 `status='active'` 会让它永远抢不到。"""
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a")
    await db.release_requirement_lock(REQ, task_id="t1", reason="完成")

    out = await db.acquire_requirement_lock(REQ, "t2", node_id="node_b")
    assert out["acquired"] is True
    assert db.locks[requirement_lock_rid(REQ)]["holder_task_id"] == "t2"


async def test_release_only_own_lock():
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a")
    # 别人的 task 释放不了（否则 A 跑完能把 B 正在跑的那次放掉）
    assert await db.release_requirement_lock(REQ, task_id="t_other") is False
    assert db.locks[requirement_lock_rid(REQ)]["status"] == "active"
    assert await db.release_requirement_lock(REQ, task_id="t1", reason="成功") is True
    assert db.locks[requirement_lock_rid(REQ)]["status"] == "released"


async def test_force_release_writes_audit():
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a")
    ok = await db.force_release_requirement_lock(REQ, by_user="admin", reason="节点已关机")
    assert ok is True
    rec = db.locks[requirement_lock_rid(REQ)]
    assert rec["status"] == "released"
    assert rec["released_by"] == "admin"
    assert rec["release_reason"] == "节点已关机"
    assert rec["forced"] is True


async def test_renew_only_active_and_own():
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a", ttl_seconds=10)
    rid = requirement_lock_rid(REQ)
    before = db.locks[rid]["expires_at"]
    assert await db.renew_requirement_lock(REQ, "t_other", ttl_seconds=600) is False
    assert await db.renew_requirement_lock(REQ, "t1", ttl_seconds=600) is True
    assert db.locks[rid]["expires_at"] > before


async def test_expire_marks_expired_not_deleted():
    """过期只改状态不删记录：审计要能看出「曾经被谁占过」。"""
    db = FakeLockDB()
    await db.acquire_requirement_lock(REQ, "t1", node_id="node_a")
    rid = requirement_lock_rid(REQ)
    db.locks[rid]["expires_at"] = (datetime.now() - timedelta(minutes=5)).isoformat()

    assert await db.expire_requirement_locks() == 1
    assert db.locks[rid]["status"] == "expired"
    assert db.locks[rid]["holder_task_id"] == "t1"
    # 幂等：再扫一次不该重复计数
    assert await db.expire_requirement_locks() == 0


async def test_scope_key_splits_locks():
    """lock_scope=codebase 时各系统独立串行（显式声明，不靠 UI 猜）。"""
    db = FakeLockDB()
    a = await db.acquire_requirement_lock(REQ, "t1", node_id="node_a", scope_key="cb1")
    b = await db.acquire_requirement_lock(REQ, "t2", node_id="node_b", scope_key="cb2")
    assert a["acquired"] and b["acquired"]
    same = await db.acquire_requirement_lock(REQ, "t3", node_id="node_c", scope_key="cb1")
    assert same["acquired"] is False
