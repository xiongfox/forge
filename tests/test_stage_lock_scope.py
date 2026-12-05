"""阶段级并行在**建任务**这一层的口径：锁按「阶段|系统」分键。

为什么单独守这一层：并行不是前端按钮的事，第一道闸门在建任务。早先默认按
「整需求」抢锁，同需求的第二个阶段在这里就被 409 挡掉；而前端把这类 409 当
「已在跑，去订阅」处理 → 探测本阶段没有任务 → 静默返回。用户看到的是
「点了运行什么也没发生，也不报错」，现象上等同于「并行没生效」。

本文件只断言判据本身（默认粒度 / 键构造 / 非法值 / 同阶段仍然互斥），
端点编排在 test_stage_parallel.py 与 test_stage_fanout.py。
"""

import pytest
from fastapi import HTTPException

import forge.api.agent as agent_api
from test_agent_api import ADMIN, REQ, _req, wired  # noqa: F401 - wired 是 fixture


def _body(stage: str, codebase_id: str = "", **extra):
    return {
        "type": "stage_run", "requirement_id": REQ, "stage": stage,
        "codebase_id": codebase_id, "params": {}, **extra,
    }


def test_default_scope_is_stage_for_stage_run():
    """阶段运行默认按阶段互斥——这是「同需求不同阶段可并行」的唯一开关。"""
    assert agent_api._default_lock_scope("stage_run") == "stage"
    # 改共享产物的任务保持整需求串行
    assert agent_api._default_lock_scope("review_collect") == "requirement"
    assert agent_api._default_lock_scope("ledger_recheck") == "requirement"


def test_scope_key_keeps_exactly_the_declared_dimensions():
    """键里少一个维度会把不相干的两件事串起来，多一个维度等于没锁。"""
    assert agent_api._lock_scope_key("requirement", "plan", "cb1") == ""
    assert agent_api._lock_scope_key("codebase", "plan", "cb1") == "cb1"
    assert agent_api._lock_scope_key("stage", "plan", "cb1") == "plan|cb1"
    # 无系统的需求：键里只剩阶段，仍然按阶段互斥
    assert agent_api._lock_scope_key("stage", "plan", "") == "plan|"


async def test_two_stages_of_same_requirement_can_run_together(wired):
    """同一需求的两个阶段各建一条任务 = 真并行（不再共用一把整需求锁）。"""
    a = await agent_api.api_create_task(_req(ADMIN), _body("plan"))
    b = await agent_api.api_create_task(_req(ADMIN), _body("design"))

    assert a["task_id"] != b["task_id"]
    assert wired.locks[(REQ, "plan|")]["holder_task_id"] == a["task_id"]
    assert wired.locks[(REQ, "design|")]["holder_task_id"] == b["task_id"]


async def test_same_stage_is_still_exclusive(wired):
    """同一阶段重复点击 → 去重返回同一条任务，不起第二条。"""
    a = await agent_api.api_create_task(_req(ADMIN), _body("plan"))
    b = await agent_api.api_create_task(_req(ADMIN), _body("plan"))

    assert b.get("deduplicated") is True
    assert b["task_id"] == a["task_id"]
    assert len(wired.created_tasks) == 1


async def test_two_systems_of_same_stage_are_independent(wired):
    """同阶段不同系统：键含系统维度，两个系统各持一把，同样可并行。"""
    a = await agent_api.api_create_task(_req(ADMIN), _body("plan", "cb1"))
    b = await agent_api.api_create_task(_req(ADMIN), _body("plan", "cb2"))

    assert a["task_id"] != b["task_id"]
    assert wired.locks[(REQ, "plan|cb1")]["holder_task_id"] == a["task_id"]
    assert wired.locks[(REQ, "plan|cb2")]["holder_task_id"] == b["task_id"]


async def test_explicit_requirement_scope_keeps_old_serialisation(wired):
    """显式声明 requirement 粒度时，第二个阶段照旧被挡（旧语义仍可达）。"""
    await agent_api.api_create_task(_req(ADMIN), _body("plan", lock_scope="requirement"))
    with pytest.raises(HTTPException) as e:
        await agent_api.api_create_task(_req(ADMIN), _body("design", lock_scope="requirement"))
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "requirement_locked"


async def test_unknown_scope_is_rejected(wired):
    with pytest.raises(HTTPException) as e:
        await agent_api.api_create_task(_req(ADMIN), _body("plan", lock_scope="team"))
    assert e.value.status_code == 400
    assert "lock_scope" in e.value.detail
