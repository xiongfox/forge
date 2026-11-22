"""需求锁的对外契约：两类 409 必须可区分，且锁文案只有一处实现。

为什么值得专门测：这两类冲突在后端都是「409」，但**前端处置完全相反**——
  * 本机同阶段已在跑（stage_running）→ 改走 GET /stream 续看；
  * 需求被别人占着（requirement_locked）→ 必须停手并显示占用条，去订阅只会 404 静默。
旧实现两者都是字符串 detail，前端只能「一律当已在跑」，跨节点占用时表现为
「点了运行什么也没发生」——用户无从解释，也无从自救。
"""

import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import forge.api.agent as agent_api
import forge.api.stage_run as sr
from forge.stage_run_manager import RequirementLocked, lock_message


HOLDER = {
    "requirement_id": "requirements:r1",
    "holder_task_id": "task-1",
    "holder_user": "users:zhang",
    "holder_node": "MacBook-A",
    "holder_stage": "plan",
    "acquired_at": "2026-11-19T14:00:00.123456",
    "status": "active",
}


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


class _LockedManager:
    """把 start 换成「锁冲突」：模拟别的节点已占着该需求。"""

    async def start(self, *_a, **_k):
        raise RequirementLocked(HOLDER)


class _ExistingManager:
    """本机同阶段已在跑：返回 (session, existing=True)。"""

    async def start(self, *_a, **_k):
        return object(), True


def test_lock_conflict_carries_structured_detail(monkeypatch):
    monkeypatch.setattr(sr, "run_manager", _LockedManager())
    monkeypatch.setattr(sr, "_require_requirement_access", lambda *a, **k: asyncio.sleep(0))

    with pytest.raises(HTTPException) as ei:
        asyncio.run(sr.api_stage_run("plan", requirement_id="r1", request=admin_request()))

    ex = ei.value
    assert ex.status_code == 409
    assert ex.detail["code"] == "requirement_locked"
    assert ex.detail["holder"]["holder_user"] == "users:zhang"
    assert ex.detail["requirement_id"] == "r1"
    assert "张" in ex.detail["message"] or "zhang" in ex.detail["message"]


def test_local_running_409_is_distinguishable(monkeypatch):
    """本机同阶段在跑仍是 409，但 code 必须是 stage_running（前端据此去续看）。"""
    monkeypatch.setattr(sr, "run_manager", _ExistingManager())
    monkeypatch.setattr(sr, "_require_requirement_access", lambda *a, **k: asyncio.sleep(0))

    with pytest.raises(HTTPException) as ei:
        asyncio.run(sr.api_stage_run("plan", requirement_id="r1", request=admin_request()))

    assert ei.value.status_code == 409
    assert ei.value.detail["code"] == "stage_running"
    assert "holder" not in ei.value.detail


def test_lock_message_single_implementation():
    """单机通道与 Agent 通道说的是同一句话（历史上一个说「本机」一个说「尚未被节点认领」）。"""
    assert RequirementLocked(HOLDER).message() == lock_message(HOLDER)
    assert agent_api._lock_message(HOLDER) == lock_message(HOLDER)
    # 没有节点时给出中性占位，而不是「本机」（跨节点场景下「本机」是错的）
    assert "尚未被节点认领" in lock_message({**HOLDER, "holder_node": None})
