"""需求锁对外契约 + 旧本地执行通道退场后的边界。

锁的两类冲突必须可区分，且文案只有一处实现：
  * 需求被别人占着（`requirement_locked`）→ 409 带结构体 detail，前端停手并显示占用条；
  * 同一阶段重复点击 → 建任务去重返回既有任务（不起第二条）。
「本机已在跑」这一类已随旧本地执行通道下线消失；第三个测试守住三条旧端点
只返回 410 迁移指引、不再启动任何进程。锁的细粒度口径见 test_stage_lock_scope.py。
"""

import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import forge.api.agent as agent_api
import forge.api.stage_run as sr
from forge.requirement_lock import RequirementLocked, lock_message
from test_agent_api import ADMIN, REQ, _req, wired  # noqa: F401 - wired 是 fixture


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


def test_lock_conflict_carries_structured_detail(wired):  # noqa: F811
    """需求被别人占着：建任务返回 409，detail 是结构体且文案来自 lock_message。"""
    key = (REQ, "plan|")
    wired.locks[key] = {
        **HOLDER, "requirement_id": REQ, "holder_task_id": "other-task",
        "holder_node": "MacBook-B", "scope_key": "plan|",
    }
    body = {"type": "stage_run", "requirement_id": REQ, "stage": "plan",
            "codebase_id": "", "params": {}}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(agent_api.api_create_task(_req(ADMIN), body))
    ex = ei.value
    assert ex.status_code == 409
    assert ex.detail["code"] == "requirement_locked"
    assert ex.detail["holder"]["holder_node"] == "MacBook-B"
    assert ex.detail["message"] == lock_message(wired.locks[key])
    assert "zhang" in ex.detail["message"]


def test_legacy_single_stage_endpoints_return_410(monkeypatch):
    """旧本地执行通道的三个端点保留路由但返回 410 + 迁移指引，不再起本机进程。"""
    monkeypatch.setattr(sr, "_require_requirement_access",
                        lambda *a, **k: asyncio.sleep(0))
    calls = [
        lambda: sr.api_stage_run("plan", requirement_id="r1", request=admin_request()),
        lambda: sr.api_stage_run_stream("plan", requirement_id="r1", request=admin_request()),
        lambda: sr.api_stage_run_cancel("plan", requirement_id="r1", request=admin_request()),
    ]
    for fn in calls:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(fn())
        assert ei.value.status_code == 410
        assert ei.value.detail["code"] == "legacy_channel_removed"
        assert "POST /api/agent/tasks" in ei.value.detail["message"]


def test_lock_message_single_implementation():
    """锁文案只有一份实现（建任务、扇出/并行组、前端占用条共用）。"""
    assert RequirementLocked(HOLDER).message() == lock_message(HOLDER)
    assert agent_api._lock_message(HOLDER) == lock_message(HOLDER)
    # 没有节点时给出中性占位，而不是「本机」（跨节点场景下「本机」是错的）
    assert "尚未被节点认领" in lock_message({**HOLDER, "holder_node": None})
