"""旧本地执行通道下线后的行为边界：状态与取消只认 Agent 任务表。

背景：单阶段运行早已全部走 Agent 任务通道，但本机 `run_manager` 会话仍被状态查询 /
取消当作兜底。2026-12-16 下线旧通道后，这两个端点只读 `agent_tasks` 表，
不再存在「任务表与会话表给出两个答案」的可能。
"""

import asyncio

import pytest
from starlette.requests import Request

import forge.api.agent as agent_api
import forge.api.stage_run as sr
from conftest import REQ


def _request():
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


class FakeTaskDB:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.updates = []
        self.released = []

    async def list_agent_tasks(self, requirement_id=None):
        return [dict(r) for r in self.rows
                if requirement_id is None or r.get("requirement_id") == requirement_id]

    async def update_agent_task(self, task_id, patch):
        self.updates.append((task_id, dict(patch)))
        for r in self.rows:
            if str(r.get("task_id") or "") == task_id:
                r.update(patch)

    async def release_requirement_lock(self, requirement_id, task_id=None,
                                       scope_key=None, reason=None):
        self.released.append((requirement_id, task_id, scope_key, reason))
        return True


@pytest.fixture
def wired(monkeypatch):
    db = FakeTaskDB()
    monkeypatch.setattr(sr, "db", db)
    # cancel_task_record 在 agent 模块内读写任务表 / 锁，两处 db 都要指向替身
    monkeypatch.setattr(agent_api, "db", db)
    monkeypatch.setattr(sr, "_require_requirement_access",
                        lambda *a, **k: asyncio.sleep(0))
    return db


def test_stage_run_state_reads_only_task_table(wired):
    """有进行中任务 → running；没有任务 → 空闲，且模块上不再挂 run_manager。"""
    assert not hasattr(sr, "run_manager")
    wired.rows.append({
        "task_id": "t1", "requirement_id": REQ, "type": "stage_run",
        "stage": "plan", "codebase_id": "", "status": "running",
        "created_at": "2026-12-16T10:00:00",
    })
    # 直调端点函数时 FastAPI 的 Query 默认值不会被解析，显式传 None
    state = asyncio.run(sr.api_stage_run_status(
        "plan", requirement_id=REQ, codebase_id=None, request=_request()))
    assert state["running"] is True
    assert state["status"] == "running"

    idle = asyncio.run(sr.api_stage_run_status(
        "research", requirement_id=REQ, codebase_id=None, request=_request()))
    assert idle == {"running": False, "status": None, "started_at": None,
                    "finished_at": None, "event_count": 0, "error": None}


def test_cancel_all_cancels_active_tasks_only(wired):
    """整阶段取消：只取消任务表里未结束的 stage_run（按阶段过滤），其余任务不动。"""
    wired.rows += [
        {"task_id": "t1", "requirement_id": REQ, "type": "stage_run",
         "stage": "plan", "codebase_id": "cb1", "status": "running", "attempt_no": "t1"},
        {"task_id": "t2", "requirement_id": REQ, "type": "stage_run",
         "stage": "plan", "codebase_id": "", "status": "pending", "attempt_no": "t2"},
        # 已终态 / 其它阶段 / 其它类型：都不该被动
        {"task_id": "t3", "requirement_id": REQ, "type": "stage_run",
         "stage": "plan", "codebase_id": "cb2", "status": "done", "attempt_no": "t3"},
        {"task_id": "t4", "requirement_id": REQ, "type": "stage_run",
         "stage": "design", "codebase_id": "", "status": "running", "attempt_no": "t4"},
        {"task_id": "t5", "requirement_id": REQ, "type": "review_collect",
         "stage": "plan", "codebase_id": "", "status": "running", "attempt_no": "t5"},
    ]
    res = asyncio.run(sr.api_stage_run_cancel_all(
        "plan", requirement_id=REQ, request=_request()))
    assert set(res["cancelled"]) == {"cb1", None}
    assert res["count"] == 2
    cancelled = {tid for tid, patch in wired.updates if patch["status"] == "cancelled"}
    assert cancelled == {"t1", "t2"}
    assert {r[1] for r in wired.released} == {"t1", "t2"}
