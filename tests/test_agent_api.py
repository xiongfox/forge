"""Agent 通道 API：节点鉴权 / 任务创建校验 / 令牌只存哈希。

只测「这一层自己该保证的事」：身份怎么认、参数怎么拒、令牌怎么存。
任务执行与写回的正确性在 test_agent_result / test_agent_lease 里。
"""

import hashlib

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import forge.api.agent as agent_api
import forge.api.deps as deps

REQ = "requirements:req1"
ADMIN = {"id": "users:admin", "username": "admin", "role": "admin"}
MEMBER = {"id": "users:m", "username": "m", "role": "member"}


class FakeDB:
    def __init__(self):
        self.nodes = {}
        self.tasks = {}
        self.created_tasks = []
        self.gates = {}
        self.locks = {}
        self.heartbeat_calls = []

    async def get_requirement(self, rid):
        return {"id": REQ, "collaborators": ["users:m"]} if rid == REQ else None

    async def create_agent_node(self, node_id, label, token_hash, created_by=None,
                                owner_user=None):
        self.nodes[node_id] = {"node_id": node_id, "label": label, "token_hash": token_hash,
                               "status": "active", "capabilities": {},
                               "owner_user": owner_user or created_by}
        return {k: v for k, v in self.nodes[node_id].items() if k != "token_hash"}

    async def get_agent_node(self, node_id):
        return self.nodes.get(node_id)

    async def get_agent_node_by_token_hash(self, h):
        for rec in self.nodes.values():
            if rec.get("token_hash") == h and rec.get("status") == "active":
                return dict(rec)
        return None

    async def list_agent_nodes(self):
        return [dict(r) for r in self.nodes.values()]

    async def revoke_agent_node(self, node_id):
        if node_id not in self.nodes:
            return False
        self.nodes[node_id]["status"] = "revoked"
        return True

    async def touch_agent_node(self, node_id, capabilities=None):
        if node_id in self.nodes and capabilities is not None:
            self.nodes[node_id]["capabilities"] = capabilities

    async def renew_agent_lease(self, node_id, seconds, active_task_ids=None):
        self.heartbeat_calls.append(("lease", node_id, active_task_ids))
        return 0

    async def expire_agent_tasks(self):
        return 0

    async def claim_next_agent_task(self, node_id, lease_seconds=900):
        for t in self.tasks.values():
            if t.get("status") == "pending":
                t.update({"status": "claimed", "lease_owner": node_id,
                          "lease_expires_at": "2099-01-01T00:00:00"})
                return dict(t)
        return None

    async def create_agent_task(self, task_id, data):
        rec = {"id": f"agent_tasks:{task_id}", "task_id": task_id, "status": "pending", **data}
        self.tasks[task_id] = rec
        self.created_tasks.append(rec)
        return rec

    async def get_agent_task(self, task_id):
        rec = self.tasks.get(task_id)
        return dict(rec) if rec else None

    async def list_agent_tasks(self, status=None, requirement_id=None, node_id=None, limit=0):
        return [dict(t) for t in self.tasks.values()]

    async def list_stage_overrides(self, rid):
        return {}

    async def list_custom_stages(self, rid):
        return []

    async def list_stage_templates(self):
        return []

    async def list_gate_results(self, rid):
        return self.gates

    async def list_run_events(self, execution_id, after_seq=0):
        return []

    async def get_user(self, user_id):
        return {"id": user_id, "username": "u", "display_name": "U"}

    async def get_current_revision(self, requirement_id, stage_id, codebase_id=None):
        return None

    async def append_stage_revision(self, requirement_id, stage_id, codebase_id=None,
                                    content="", **kw):
        return {"requirement_id": requirement_id, "stage_id": stage_id,
                "revision_no": 1, "content_hash": "h", "created_at": "2026-01-01T00:00:00",
                "status": kw.get("status") or "current"}

    # ---- 需求锁（内存版）----
    async def acquire_requirement_lock(self, requirement_id, task_id, *, node_id=None,
                                       user=None, stage=None, ttl_seconds=1800,
                                       scope_key=None):
        key = (requirement_id, scope_key or "")
        cur = self.locks.get(key)
        if cur and cur["status"] == "active" and cur["holder_task_id"] != task_id:
            return {"acquired": False, "holder": cur}
        holder = {"requirement_id": requirement_id, "scope_key": scope_key or "",
                  "holder_task_id": task_id, "holder_node": node_id,
                  "holder_user": user, "holder_stage": stage,
                  "acquired_at": "2026-01-01T00:00:00",
                  "expires_at": "2099-01-01T00:00:00", "status": "active"}
        self.locks[key] = holder
        return {"acquired": True, "holder": holder}

    async def release_requirement_lock(self, requirement_id, task_id=None, reason=None,
                                       scope_key=None):
        key = (requirement_id, scope_key or "")
        cur = self.locks.get(key)
        if cur and cur["status"] == "active" and (not task_id
                                                  or cur["holder_task_id"] == task_id):
            cur["status"] = "released"
            return True
        return False

    async def force_release_requirement_lock(self, requirement_id, by_user=None,
                                            reason=None, scope_key=None):
        key = (requirement_id, scope_key or "")
        cur = self.locks.get(key)
        if cur and cur["status"] == "active":
            cur.update({"status": "released", "released_by": by_user,
                        "release_reason": reason, "forced": True})
            return True
        return False

    async def list_requirement_locks(self, requirement_id=None):
        return [dict(v) for k, v in self.locks.items()
                if requirement_id is None or k[0] == requirement_id]

    async def renew_requirement_locks_for_node(self, node_id, ttl_seconds=1800,
                                               active_task_ids=None):
        self.heartbeat_calls.append(("locks", node_id, active_task_ids))
        return 0

    async def expire_requirement_locks(self, grace_seconds=0):
        return 0


def _req(user=None, node_token=None) -> Request:
    headers = [(b"x-forge-node-token", node_token.encode())] if node_token else []
    scope = {"type": "http", "method": "GET", "path": "/", "headers": headers,
             "query_string": b"", "state": {}}
    r = Request(scope)
    if user:
        r.state.user = user
    return r


@pytest.fixture
def wired(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(agent_api, "db", db)
    monkeypatch.setattr(deps, "db", db)
    return db


# ---------------------------------------------------------------------------
# 节点登记
# ---------------------------------------------------------------------------
async def test_register_node_returns_token_once_and_stores_only_hash(wired):
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "苹果本"})
    assert out["node_token"].startswith("fna_")
    stored = wired.nodes[out["node_id"]]
    # 库里绝不能出现明文令牌
    assert stored["token_hash"] != out["node_token"]
    assert stored["token_hash"] == hashlib.sha256(out["node_token"].encode()).hexdigest()

    listed = await agent_api.api_list_nodes(_req(ADMIN))
    assert "token_hash" not in listed["nodes"][0]


async def test_register_node_requires_admin(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api.api_register_node(_req(MEMBER), {"label": "x"})
    assert e.value.status_code == 403


async def test_register_node_requires_label(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api.api_register_node(_req(ADMIN), {"label": "  "})
    assert e.value.status_code == 400


# ---------------------------------------------------------------------------
# 节点鉴权
# ---------------------------------------------------------------------------
async def test_node_endpoint_rejects_missing_token(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api._require_node(_req())
    assert e.value.status_code == 401


async def test_node_endpoint_rejects_unknown_token(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api._require_node(_req(node_token="fna_nope"))
    assert e.value.status_code == 401


async def test_revoked_node_token_immediately_invalid(wired):
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 A"})
    token = out["node_token"]
    # 吊销前可用
    node = await agent_api._require_node(_req(node_token=token))
    assert node["node_id"] == out["node_id"]

    await agent_api.api_revoke_node(out["node_id"], _req(ADMIN))
    with pytest.raises(HTTPException) as e:
        await agent_api._require_node(_req(node_token=token))
    assert e.value.status_code == 401


async def test_heartbeat_touches_capabilities(wired):
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 A"})
    await agent_api.api_node_heartbeat(
        _req(node_token=out["node_token"]), {"capabilities": {"cli": ["claude"]}})
    assert wired.nodes[out["node_id"]]["capabilities"] == {"cli": ["claude"]}
    # 旧节点未上报清单时保持全量续租（向后兼容）
    assert wired.heartbeat_calls == [("lease", out["node_id"], None),
                                     ("locks", out["node_id"], None)]


async def test_heartbeat_forwards_active_task_ids(wired):
    """节点上报活跃任务清单（含启动时的空清单）→ 租约与需求锁同口径透传。"""
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 A"})
    await agent_api.api_node_heartbeat(
        _req(node_token=out["node_token"]),
        {"capabilities": {}, "active_task_ids": ["t_alive"]})
    await agent_api.api_node_heartbeat(
        _req(node_token=out["node_token"]), {"capabilities": {}, "active_task_ids": []})
    assert wired.heartbeat_calls == [
        ("lease", out["node_id"], ["t_alive"]),
        ("locks", out["node_id"], ["t_alive"]),
        ("lease", out["node_id"], []),
        ("locks", out["node_id"], []),
    ]


# ---------------------------------------------------------------------------
# 任务创建（用户侧）
# ---------------------------------------------------------------------------
async def test_create_task_rejects_unknown_type(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api.api_create_task(_req(ADMIN), {"type": "rm_rf", "requirement_id": REQ})
    assert e.value.status_code == 400


async def test_create_task_stage_run_requires_stage(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api.api_create_task(_req(ADMIN), {"type": "stage_run", "requirement_id": REQ})
    assert e.value.status_code == 400


async def test_create_task_requires_collaborator(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api.api_create_task(
            _req({"id": "users:stranger", "role": "member"}),
            {"type": "stage_run", "requirement_id": REQ, "stage": "product_design"})
    assert e.value.status_code == 403


async def test_create_task_ok_shape(wired):
    rec = await agent_api.api_create_task(
        _req(MEMBER), {"type": "stage_run", "requirement_id": REQ,
                       "stage": "product_design", "params": {"mode": "self"}})
    assert rec["status"] == "pending"
    assert rec["attempt_no"] and rec["attempt_no"] == rec["task_id"]
    # 建任务时**不**算配置版本：它要把角色注册表算进去，角色可能正在被改；
    # 且同一件事只该有一处计算。版本在取快照时算并回写到任务上。
    # 回归：曾经这里用 4 个参数算了一份（漏掉 roles），再被快照端点优先采用，
    # 结果是「改了人格，config_version 一模一样」——事后完全无法区分两次产出。
    assert rec.get("config_version") is None


async def test_two_stages_of_one_requirement_get_their_own_locks(wired):
    """**阶段级并行的前提**：同需求不同阶段各持一把锁，不该被整需求锁串起来。

    回归点：默认 `lock_scope` 曾是 `requirement`，第二个阶段一建就 409；而 `sse.ts`
    只把「非 lock 类 409」当「已在跑」，于是探测不到任务、静默返回——表现就是
    「点了并行但什么都没跑」。
    """
    a = await agent_api.api_create_task(
        _req(MEMBER), {"type": "stage_run", "requirement_id": REQ, "stage": "review"})
    b = await agent_api.api_create_task(
        _req(MEMBER), {"type": "stage_run", "requirement_id": REQ, "stage": "test"})
    assert a["task_id"] != b["task_id"]
    assert not a.get("deduplicated") and not b.get("deduplicated")
    assert a["status"] == b["status"] == "pending"
    # 两把锁分别按阶段登记（`codebase_id` 为空时键是 `<stage>|`）
    assert {k[1] for k in wired.locks} == {"review|", "test|"}
    assert [t.get("lock_scope_key") for t in wired.tasks.values()] == ["review|", "test|"]


async def test_same_stage_twice_is_deduplicated_not_locked(wired):
    """同一阶段重复点运行：返回在跑的那条（去重在抢锁之前，不该报 409）。"""
    a = await agent_api.api_create_task(
        _req(MEMBER), {"type": "stage_run", "requirement_id": REQ, "stage": "review"})
    b = await agent_api.api_create_task(
        _req(MEMBER), {"type": "stage_run", "requirement_id": REQ, "stage": "review"})
    assert b["deduplicated"] is True
    assert b["task_id"] == a["task_id"]
    assert len(wired.tasks) == 1


async def test_explicit_requirement_scope_still_serializes(wired):
    """显式声明整需求粒度时仍串行：逃生口要留，否则共享产物的任务无法互斥。"""
    await agent_api.api_create_task(
        _req(MEMBER), {"type": "stage_run", "requirement_id": REQ, "stage": "review",
                       "lock_scope": "requirement"})
    with pytest.raises(HTTPException) as e:
        await agent_api.api_create_task(
            _req(MEMBER), {"type": "stage_run", "requirement_id": REQ, "stage": "test",
                           "lock_scope": "requirement"})
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "requirement_locked"


# ---------------------------------------------------------------------------
# 拉任务 / 快照归属
# ---------------------------------------------------------------------------
async def test_claim_returns_claimed_task(wired):
    wired.tasks["t1"] = {"id": "agent_tasks:t1", "task_id": "t1", "status": "pending",
                         "type": "stage_run", "requirement_id": REQ, "stage": "product_design",
                         "codebase_id": "", "attempt_no": "t1", "params": {}}

    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 B"})
    claimed = await agent_api.api_node_claim(_req(node_token=out["node_token"]), wait=0)
    assert claimed["task_id"] == "t1"
    assert claimed["lease_owner"] == out["node_id"]


async def test_claim_returns_204_when_empty(wired):
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 A"})
    resp = await agent_api.api_node_claim(_req(node_token=out["node_token"]), wait=0)
    assert getattr(resp, "status_code", None) == 204


async def test_snapshot_rejects_other_nodes_task(wired):
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 A", "node_id": "node_a"})
    wired.tasks["t1"] = {"id": "agent_tasks:t1", "task_id": "t1", "status": "claimed",
                         "lease_owner": "node_b", "requirement_id": REQ,
                         "stage": "product_design", "attempt_no": "t1"}
    with pytest.raises(HTTPException) as e:
        await agent_api.api_task_snapshot("t1", _req(node_token=out["node_token"]))
    assert e.value.status_code == 403


async def test_unclaimed_task_cannot_be_read(wired):
    out = await agent_api.api_register_node(_req(ADMIN), {"label": "机器 A", "node_id": "node_a"})
    wired.tasks["t1"] = {"id": "agent_tasks:t1", "task_id": "t1", "status": "pending",
                         "lease_owner": None, "requirement_id": REQ,
                         "stage": "product_design", "attempt_no": "t1"}
    with pytest.raises(HTTPException) as e:
        await agent_api.api_task_snapshot("t1", _req(node_token=out["node_token"]))
    assert e.value.status_code == 409
