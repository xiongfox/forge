"""自定义阶段「共享范围」三态回归（requirement / private / public）。

2026-11-14：共享从 bool 升级为三态——
  requirement = 仅当前需求可用（默认，旧 shared=false）
  private     = 创建人自己的所有需求可用（共享库仅对创建人可见）
  public      = 所有人的所有需求可用（旧 shared=true）
`shared` 保留为派生兼容字段，恒等于 scope == "public"。
"""

import pytest
from starlette.requests import Request

from conftest import REQ
from test_pipeline_customization import compliance_def, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl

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


def payload(**kw):
    return pl.CustomStageReq(**{**compliance_def(), **kw})


def row_of(view, sid="compliance"):
    return next(s for s in view["stages"] if s["id"] == sid)


async def test_default_scope_is_requirement_only(wired):
    """新建默认「仅当前需求可用」，不进共享库。"""
    view = await pl.create_custom_stage(REQ, payload(), request("alice"))
    row = row_of(view)
    assert row["shared_scope"] == "requirement" and row["shared"] is False
    assert (await pl.list_shared_stages(REQ, request("alice")))["stages"] == []


async def test_private_visible_only_to_creator(wired):
    """private：创建人在自己的任意需求里看得见；别人看不见。"""
    await pl.create_custom_stage(REQ, payload(shared_scope="private"), request("alice"))
    mine = (await pl.list_shared_stages(REQ2, request("alice")))["stages"]
    assert [d["id"] for d in mine] == ["compliance"]
    assert mine[0]["shared_scope"] == "private" and mine[0]["shared"] is False
    assert (await pl.list_shared_stages(REQ2, request("bob")))["stages"] == []


async def test_public_visible_to_everyone(wired):
    """public：任何登录用户都能在共享库里复制选用。"""
    await pl.create_custom_stage(REQ, payload(shared_scope="public"), request("alice"))
    lib = (await pl.list_shared_stages(REQ2, request("bob")))["stages"]
    assert len(lib) == 1
    assert lib[0]["shared_scope"] == "public" and lib[0]["shared"] is True
    assert lib[0]["created_by"] == "alice"


async def test_legacy_bool_is_normalized(wired):
    """旧客户端 / 旧数据只有 shared bool：true→public，false→requirement，不扩大可见范围。"""
    yes = await pl.create_custom_stage(REQ, payload(shared=True), request("alice"))
    assert row_of(yes)["shared_scope"] == "public"
    no = await pl.create_custom_stage(
        REQ2, payload(id="legacy_no", shared=False), request("alice"))
    assert row_of(no, "legacy_no")["shared_scope"] == "requirement"
    lib = (await pl.list_shared_stages(REQ, request("bob")))["stages"]
    assert [d["id"] for d in lib] == ["compliance"]        # legacy_no 不泄漏


async def test_old_client_can_unshare_public(wired):
    """编辑时旧客户端只传 shared=false，不能被 current 里的 public scope 反向覆盖。"""
    await pl.create_custom_stage(
        REQ, payload(shared_scope="public", shared=True), request("alice"))
    view = await pl.update_custom_stage(
        REQ, "compliance", payload(shared=False), request("alice"))
    row = row_of(view)
    assert row["shared_scope"] == "requirement" and row["shared"] is False
    assert (await pl.list_shared_stages(REQ, request("alice")))["stages"] == []


async def test_new_client_can_switch_scope(wired):
    """新客户端只传 shared_scope 也能改范围（shared 由后端派生，不信任请求体）。"""
    await pl.create_custom_stage(REQ, payload(), request("alice"))
    view = await pl.update_custom_stage(
        REQ, "compliance", payload(shared_scope="private"), request("alice"))
    row = row_of(view)
    assert row["shared_scope"] == "private" and row["shared"] is False
    assert [d["id"] for d in (await pl.list_shared_stages(REQ, request("alice")))["stages"]] == ["compliance"]
    assert (await pl.list_shared_stages(REQ, request("bob")))["stages"] == []


async def test_admin_defs_expose_scope(wired):
    """治理台（admin 全量视图）同时给出 scope 与兼容 bool，编辑 prefill 不丢范围。"""
    await pl.create_custom_stage(REQ, payload(shared_scope="private"), request("alice"))
    out = (await pl.list_all_custom_stage_defs(request()))["stages"]
    assert len(out) == 1
    assert out[0]["shared_scope"] == "private" and out[0]["shared"] is False
    assert out[0]["definition"]["shared_scope"] == "private"


def test_unknown_scope_falls_back_to_default(wired):
    """非法 scope 不落库：回落到旧的 bool 口径，默认收窄到 requirement。"""
    orch, _ = wired
    ok, err, d = orch.validate_custom_stage(
        compliance_def(shared_scope="everyone_forever"), REQ)
    assert ok, err
    assert d["shared_scope"] == "requirement" and d["shared"] is False
