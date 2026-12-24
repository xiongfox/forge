"""启动收敛：上代进程遗留的 agent 任务与需求锁（`converge_stale_node_work`）。

背景：`reconcile_orphans` 只收敛 stage_runs；执行节点任务与需求锁此前只靠
租约超时（TTL 1800s）收敛——全栈重启后最长 30 分钟显示「运行中 / 被占用」。

两套归属判据不合并：
- 执行节点：`agent_nodes.last_seen`（20s 心跳，45s 阈值）；
- 控制面：`control_planes.lease_expires_at` 倒计时租约（20s 心跳 / 120s 租约）
  或 `status=stopped`。活进程的 boot_id 不在 stale 集合 → 它的锁必然不动。

锁定行为：
1. 心跳过旧 / 已吊销 / 无心跳的节点，其 claimed/running 任务 → interrupted，
   且不写 failure_reason（10 值闭集不污染）；
2. 心跳新鲜的节点任务一律不动；无主任务不判（没有「谁在跑」的事实就不编结论）；
3. stale 节点 / stale 控制面的 active 锁 → expired；老锁无 boot_id 回退 local_ 口径；
4. 心跳续租、优雅退出标记、收敛幂等、多控制面不互踩。
"""

from datetime import datetime, timedelta

from forge.store.db_agent import AgentRepoMixin


class FakeAgentDB(AgentRepoMixin):
    """内存替身：agent_nodes / agent_tasks / requirement_locks / control_planes 最小语义。"""

    def __init__(self):
        self.nodes = {}
        self.tasks = {}
        self.locks = {}
        self.planes = {}

    @staticmethod
    def _rid_obj(rid):
        return rid

    @staticmethod
    def _id_str(v):
        return v if isinstance(v, str) else str(v)

    def _store_for(self, rid):
        rid = self._id_str(rid)
        for store in (self.tasks, self.locks, self.planes):
            if rid in store:
                return store
        return None

    async def _q(self, query, params=None):
        params = params or {}
        if query.startswith("SELECT * FROM agent_nodes"):
            return [dict(r) for r in self.nodes.values()]
        if query.startswith("SELECT * FROM $rid"):
            rec = self._store_for(params["rid"])
            return [dict(rec)] if rec else []
        if query.startswith("SELECT * FROM control_planes"):
            return [dict(r) for r in self.planes.values()]
        if query.startswith("SELECT * FROM agent_tasks WHERE status IN"):
            return [dict(r) for r in self.tasks.values()
                    if r.get("status") in ("claimed", "running")]
        if query.startswith("SELECT * FROM requirement_locks"):
            return [dict(r) for r in self.locks.values()
                    if r.get("status") == "active"]
        if query.startswith("CREATE $rid CONTENT $data"):
            rid = self._id_str(params["rid"])
            data = dict(params["data"])
            data.setdefault("id", rid)
            store = self.locks if rid.startswith("requirement_locks:") else self.planes
            store[rid] = data
            return [dict(data)]
        if query.startswith("UPDATE $rid MERGE $patch WHERE status = 'active'"):
            rec = self.planes.get(self._id_str(params["rid"]))
            if rec is None or rec.get("status") != "active":
                return []
            rec.update(params.get("patch") or {})
            return [dict(rec)]
        if query.startswith("UPDATE $rid MERGE $patch"):
            store = self._store_for(params["rid"])
            if store is None:
                return []
            rec = store[self._id_str(params["rid"])]
            rec.update(params.get("patch") or {})
            return [dict(rec)]
        if query.startswith("UPDATE $target MERGE $patch"):
            rec = self.locks.get(self._id_str(params["target"]))
            if rec is None:
                return []
            rec.update(params.get("patch") or {})
            return [dict(rec)]
        return [{"result": []}]


def _node(db, nid, last_seen):
    db.nodes[f"agent_nodes:{nid}"] = {
        "id": f"agent_nodes:{nid}", "node_id": nid,
        "status": "active", "last_seen": last_seen,
    }


def _task(db, tid, owner, status="running"):
    db.tasks[f"agent_tasks:{tid}"] = {
        "id": f"agent_tasks:{tid}", "task_id": tid, "type": "stage_run",
        "status": status, "lease_owner": owner,
    }


def _lock(db, lid, *, holder_node=None, holder_task=None, holder_boot=None):
    db.locks[f"requirement_locks:{lid}"] = {
        "id": f"requirement_locks:{lid}", "requirement_id": "requirements:r1",
        "status": "active", "holder_node": holder_node,
        "holder_task_id": holder_task, "holder_boot_id": holder_boot,
    }


def _plane(db, boot_id, *, status="active", lease_in=60):
    """倒计时租约语义：lease_in 秒后过期（负数为已过期）。"""
    db.planes[f"control_planes:{boot_id}"] = {
        "id": f"control_planes:{boot_id}", "boot_id": boot_id,
        "status": status,
        "lease_expires_at": (datetime.now() + timedelta(seconds=lease_in)).isoformat(),
        "started_at": _ago(3600),
    }


def _ago(seconds):
    return (datetime.now() - timedelta(seconds=seconds)).isoformat()


# ---- 节点判据（沿用） --------------------------------------------------

async def test_stale_node_tasks_marked_interrupted():
    db = FakeAgentDB()
    _node(db, "dead", _ago(120))          # 心跳停在重启前 → 上代死节点
    _node(db, "alive", _ago(5))           # 心跳新鲜 → 只重启了后端，节点还活着
    _task(db, "orphan", "dead")
    _task(db, "live", "alive")
    _task(db, "ownerless", None)          # 无主任务：不判

    out = await db.converge_stale_node_work()
    assert out == {"tasks": 1, "locks": 0}

    orphan = db.tasks["agent_tasks:orphan"]
    assert orphan["status"] == "interrupted" and orphan["outcome"] == "interrupted"
    assert "failure_reason" not in orphan
    assert "服务重启" in orphan["reason_detail"]
    assert db.tasks["agent_tasks:live"]["status"] == "running"
    assert db.tasks["agent_tasks:ownerless"]["status"] == "running"


async def test_legacy_local_plane_lock_expired():
    """老锁无 holder_boot_id → 回退 local_ 前缀口径（升级过渡窗口）。"""
    db = FakeAgentDB()
    _node(db, "alive", _ago(5))
    _lock(db, "l1", holder_task="local_1")
    _lock(db, "l2", holder_node="alive", holder_task="agent_9")

    out = await db.converge_stale_node_work()
    assert out == {"tasks": 0, "locks": 1}
    assert db.locks["requirement_locks:l1"]["status"] == "expired"
    assert db.locks["requirement_locks:l2"]["status"] == "active"


async def test_stale_node_locks_expired():
    db = FakeAgentDB()
    _node(db, "dead", _ago(120))
    _lock(db, "l1", holder_node="dead", holder_task="agent_1")
    out = await db.converge_stale_node_work()
    assert out == {"tasks": 0, "locks": 1}
    rec = db.locks["requirement_locks:l1"]
    assert rec["status"] == "expired"
    assert "服务重启" in rec["release_reason"]


async def test_revoked_node_counts_as_stale():
    db = FakeAgentDB()
    _node(db, "gone", _ago(10))
    db.nodes["agent_nodes:gone"]["status"] = "revoked"
    _task(db, "orphan", "gone")
    out = await db.converge_stale_node_work()
    assert out["tasks"] == 1
    assert db.tasks["agent_tasks:orphan"]["status"] == "interrupted"


async def test_node_without_heartbeat_is_stale():
    db = FakeAgentDB()
    _node(db, "ghost", None)
    _task(db, "orphan", "ghost")
    out = await db.converge_stale_node_work()
    assert out == {"tasks": 1, "locks": 0}


# ---- 控制面 boot_id 判据 -----------------------------------------------

async def test_two_control_planes_only_stale_one_cleaned():
    """A/B 两控制面共享 DB：A 死（租约过期）只清 A 的锁，B 活着则锁不动。

    两条锁的 holder_task_id 都是 local_*——旧口径会一起清掉，boot_id 口径不会。
    """
    db = FakeAgentDB()
    _plane(db, "boot_A", lease_in=-10)   # A 租约已过期
    _plane(db, "boot_B", lease_in=90)    # B 租约未过期（仍活着）
    _lock(db, "la", holder_task="local_1", holder_boot="boot_A")
    _lock(db, "lb", holder_task="local_2", holder_boot="boot_B")

    out = await db.converge_stale_node_work()
    assert out == {"tasks": 0, "locks": 1}
    assert db.locks["requirement_locks:la"]["status"] == "expired"
    assert db.locks["requirement_locks:lb"]["status"] == "active"


async def test_stopped_control_plane_lock_expired_immediately():
    """优雅退出标 stopped → 不等 120s 租约，下次启动立即收敛。"""
    db = FakeAgentDB()
    _plane(db, "boot_A", status="stopped", lease_in=90)  # 租约还未过期，但已标停止
    _lock(db, "la", holder_task="local_1", holder_boot="boot_A")
    out = await db.converge_stale_node_work()
    assert out == {"tasks": 0, "locks": 1}
    assert db.locks["requirement_locks:la"]["status"] == "expired"


async def test_plane_without_lease_is_stale():
    """control_planes 记录缺租约字段 → 按 stale 处理（不让需求被永久锁死）。"""
    db = FakeAgentDB()
    _plane(db, "boot_A")
    del db.planes["control_planes:boot_A"]["lease_expires_at"]
    _lock(db, "la", holder_task="local_1", holder_boot="boot_A")
    assert await db.converge_stale_node_work() == {"tasks": 0, "locks": 1}


async def test_plane_lock_without_local_prefix_still_converged():
    """新口径按 boot_id 归属判定，不看 task_id 前缀。"""
    db = FakeAgentDB()
    _plane(db, "boot_A", lease_in=-10)
    _lock(db, "la", holder_task="local_1", holder_boot="boot_A")
    out = await db.converge_stale_node_work()
    assert out == {"tasks": 0, "locks": 1}


async def test_converge_is_idempotent():
    db = FakeAgentDB()
    _node(db, "dead", _ago(120))
    _task(db, "orphan", "dead")
    _lock(db, "l1", holder_task="local_1")
    first = await db.converge_stale_node_work()
    assert first == {"tasks": 1, "locks": 1}
    second = await db.converge_stale_node_work()
    assert second == {"tasks": 0, "locks": 0}


# ---- 注册表 / 锁写入 / 心跳 --------------------------------------------

async def test_register_touch_stop_lifecycle():
    db = FakeAgentDB()
    rec = await db.register_control_plane("boot_1", label="host:123")
    assert rec["status"] == "active" and rec["boot_id"] == "boot_1"
    old_lease = db.planes["control_planes:boot_1"]["lease_expires_at"]

    assert await db.touch_control_plane("boot_1") is True
    assert db.planes["control_planes:boot_1"]["lease_expires_at"] >= old_lease

    assert await db.mark_control_plane_stopped("boot_1") is True
    assert db.planes["control_planes:boot_1"]["status"] == "stopped"
    # 停止后心跳不再续（只有 active 本人能续）
    await db.touch_control_plane("boot_1")
    assert db.planes["control_planes:boot_1"]["status"] == "stopped"


async def test_acquire_lock_writes_holder_boot_id():
    """控制面抢锁写入 boot_id；执行节点不传 → 由 holder_node 归属。"""
    db = FakeAgentDB()
    out = await db.acquire_requirement_lock(
        "requirements:r1", "local_1", holder_boot_id="boot_A", ttl_seconds=60)
    assert out["acquired"] is True
    assert out["holder"]["holder_boot_id"] == "boot_A"
    # 落库记录也要带上，否则启动收敛无法识别归属
    created = next(iter(db.locks.values()))
    assert created["holder_boot_id"] == "boot_A"

    out2 = await db.acquire_requirement_lock(
        "requirements:r2", "agent_9", node_id="node_x", ttl_seconds=60)
    assert out2["holder"]["holder_boot_id"] is None
    assert out2["holder"]["holder_node"] == "node_x"
