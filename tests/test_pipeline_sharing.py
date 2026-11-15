"""自定义阶段「共享 / 不共享」标志 + 共享阶段库 + 需求管道摘要回归。

语义：shared=true 才进入共享库供其它需求 / 用户复制选用；选用后是独立定义
（默认不共享），编辑 / 删除原定义不影响已复制的实例。
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from conftest import REQ
from test_pipeline_customization import CATALOG_ORDER, compliance_def, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl
import forge.api.requirements as rq

REQ2 = "requirements:other"


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch()
    monkeypatch.setattr(pl, "db", pdb)
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", pdb)
    return orch, pdb


def request(username="admin", role="admin") -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": f"users:{username}", "username": username, "role": role}},
    })


def outsider() -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:outsider", "role": "member"}},
    })


def shared_payload(**kw):
    return pl.CustomStageReq(**{**compliance_def(), "shared": True, **kw})


async def test_private_by_default_and_library_empty(wired):
    """不传 shared 时默认不共享，共享库不返回。"""
    admin = request()
    view = await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), admin)
    row = next(s for s in view["stages"] if s["id"] == "compliance")
    assert row["shared"] is False
    assert row["created_by"] == "admin"       # 归属只认登录态
    assert (await pl.list_shared_stages(REQ, admin))["stages"] == []


async def test_shared_stage_visible_with_owner_and_source(wired):
    admin = request()
    await pl.create_custom_stage(REQ, shared_payload(), admin)
    lib = (await pl.list_shared_stages(REQ, admin))["stages"]
    assert len(lib) == 1
    d = lib[0]
    assert d["id"] == "compliance" and d["shared"] is True
    assert d["created_by"] == "admin"
    assert d["source_requirement_id"] == REQ
    assert d["source_requirement_name"] == "跨系统支付改造"
    # 预填表单所需字段齐全
    for key in ("name", "prompt", "acceptance", "input_doc_types", "kind", "provider", "model"):
        assert key in d


async def test_unshare_removes_from_library_and_owner_survives_edit(wired):
    admin = request()
    await pl.create_custom_stage(REQ, shared_payload(), admin)
    # 由创建者本人编辑并取消共享：归属仍是最初创建者（不被改写；且按新权限口径，
    # 仅创建人可改/删自定义阶段，非创建人（含管理员）会被 403 拦截）
    edited = pl.CustomStageReq(**{**compliance_def(), "shared": False})
    view = await pl.update_custom_stage(REQ, "compliance", edited, admin)
    row = next(s for s in view["stages"] if s["id"] == "compliance")
    assert row["shared"] is False and row["created_by"] == "admin"
    assert (await pl.list_shared_stages(REQ, admin))["stages"] == []


async def test_copied_shared_stage_is_independent(wired):
    """其它需求复制选用：默认不共享、归属为选用者；删除原定义不影响复制品。"""
    admin = request("owner")
    await pl.create_custom_stage(REQ, shared_payload(), admin)
    lib = (await pl.list_shared_stages(REQ2, request("picker")))["stages"]
    src = lib[0]
    copy_fields = {
        k: src[k] for k in ("name", "label", "order", "kind", "execution_mode",
                            "provider", "model", "prompt", "acceptance",
                            "input_doc_types", "doc_type")
        if src.get(k) is not None
    }
    copy_fields.update({"id": "compliance_copy", "shared": False})
    view = await pl.create_custom_stage(REQ2, pl.CustomStageReq(**copy_fields), request("picker"))
    row = next(s for s in view["stages"] if s["id"] == "compliance_copy")
    assert row["shared"] is False and row["created_by"] == "picker"
    # 从共享库复制出来的阶段不自动共享
    assert [d["id"] for d in (await pl.list_shared_stages(REQ2, admin))["stages"]] == ["compliance"]

    # 删除原定义 → 复制品仍在，互不影响
    await pl.delete_custom_stage(REQ, "compliance", admin)
    _, pdb = wired
    assert await pdb.get_custom_stage(REQ2, "compliance_copy") is not None
    assert (await pl.list_shared_stages(REQ2, admin))["stages"] == []


async def test_shared_library_requires_requirement_access(wired):
    with pytest.raises(HTTPException) as e:
        await pl.list_shared_stages(REQ, outsider())
    assert e.value.status_code == 403


async def test_summary_exposes_pipeline_digest(wired, monkeypatch):
    """需求摘要带管道定义：阶段数 / 自定义数 / 停用数 / 阶段链。"""
    orch, pdb = wired
    # 复用 wired 的同一个内存 DB：pl / deps / rq / orch 四条读取路径必须指向同一份数据
    async def _list_requirements():
        return [{"id": REQ, "name": "跨系统支付改造",
                 "created_at": "2026-11-11", "collaborators": []}]
    pdb.list_requirements = _list_requirements
    monkeypatch.setattr(rq, "db", pdb)
    monkeypatch.setattr(rq, "state", orch.state)
    monkeypatch.setattr(rq, "orchestrator", orch)
    admin = request()

    base = (await rq.requirements_summary(admin))["summaries"][0]["pipeline"]
    assert base["total"] == len(CATALOG_ORDER)
    assert base["custom_count"] == 0 and base["disabled_count"] == 0
    assert len(base["labels"]) == len(CATALOG_ORDER)

    # 定制后：停用 research + 注入自定义阶段 → total 5+1，摘要同步变化
    await pl.set_stage_enabled(REQ, pl.PipelineEnabledReq(stage_id="research", enabled=False), admin)
    await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), admin)
    digest = (await rq.requirements_summary(admin))["summaries"][0]["pipeline"]
    assert digest["total"] == len(CATALOG_ORDER)      # 停 1 个 + 加 1 个
    assert digest["disabled_count"] == 1
    assert digest["custom_count"] == 1
    assert "合规审查" in digest["labels"] and "需求调研" not in digest["labels"]
