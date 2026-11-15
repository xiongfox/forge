"""自定义阶段编辑/删除权限：严格创建人归属（管理员也不放行；legacy 空归属放行）。"""

import pytest
from starlette.requests import Request

from test_pipeline_customization import PipelineDB, compliance_def, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl
from conftest import REQ


def make_request(username, role="member"):
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": f"users:{username}", "username": username, "role": role}},
    })


@pytest.fixture
def env(monkeypatch):
    orch, pdb = make_orch()
    monkeypatch.setattr(pl, "db", pdb)
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", pdb)   # _require_requirement_access 用 deps 模块级 db

    # 让 alice / bob / admin 都是该需求的协作人，从而通过 _require_requirement_access，
    # 把测试焦点收敛到「自定义阶段创建人归属」这一层（而非需求协作可见性）。
    async def _fake_get_requirement(requirement_id):
        return {"id": requirement_id, "name": "x",
                "collaborators": ["users:alice", "users:bob", "users:admin"]}

    monkeypatch.setattr(pdb, "get_requirement", _fake_get_requirement)
    return orch, pdb


async def test_owner_can_update_and_delete(env):
    orch, pdb = env
    alice = make_request("alice")
    bob = make_request("bob")
    # alice 创建
    await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), alice)
    # bob 修改 -> 403
    with pytest.raises(Exception) as ei:
        await pl.update_custom_stage(
            REQ, "compliance", pl.CustomStageReq(**compliance_def(name="x")), bob)
    assert ei.value.status_code == 403
    # alice 修改 -> 200
    view = await pl.update_custom_stage(
        REQ, "compliance", pl.CustomStageReq(**compliance_def(name="x")), alice)
    assert view["custom"] == ["compliance"]
    # bob 删除 -> 403
    with pytest.raises(Exception) as ei:
        await pl.delete_custom_stage(REQ, "compliance", bob)
    assert ei.value.status_code == 403
    # alice 删除 -> 200
    view = await pl.delete_custom_stage(REQ, "compliance", alice)
    assert view["custom"] == []


async def test_admin_not_exempt(env):
    orch, pdb = env
    alice = make_request("alice")
    admin = make_request("admin", role="admin")
    await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), alice)
    # 管理员也不放行：非创建人改他人自定义阶段 -> 403
    with pytest.raises(Exception) as ei:
        await pl.update_custom_stage(
            REQ, "compliance", pl.CustomStageReq(**compliance_def(name="y")), admin)
    assert ei.value.status_code == 403


async def test_legacy_empty_owner_allowed_for_anyone(env):
    orch, pdb = env
    bob = make_request("bob")
    # 直接塞入一条 legacy 自定义阶段（created_by 为空，旧数据无归属）
    await pdb.save_custom_stage(REQ, {**compliance_def(), "created_by": ""})
    # 任意用户应可修改：legacy 阶段放宽，避免无人可维护
    view = await pl.update_custom_stage(
        REQ, "compliance", pl.CustomStageReq(**compliance_def(name="z")), bob)
    assert view["custom"] == ["compliance"]
