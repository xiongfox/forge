"""需求级管道定制 API 层冒烟：CRUD 全流程 + 停用项展示 + 恢复默认。

单元测试覆盖解析器，本文件直接调用 FastAPI 端点函数（monkeypatch 单例为内存桩），
验证请求模型 → 校验 → 落库 → `_pipeline_view` 返回结构这条完整链路。
"""

import pytest
from starlette.requests import Request

from conftest import REQ
from test_pipeline_customization import CATALOG_ORDER, PipelineDB, compliance_def, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch()
    monkeypatch.setattr(pl, "db", pdb)
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", pdb)   # _require_requirement_access 用 deps 模块级 db
    return orch, pdb


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


async def test_get_pipeline_default(wired):
    _, _ = wired
    view = await pl.get_pipeline(REQ, admin_request())
    assert [s["id"] for s in view["stages"]] == CATALOG_ORDER
    assert all(s["enabled"] for s in view["stages"])
    assert view["custom"] == [] and view["disabled"] == []


async def test_disable_stage_still_visible_and_can_be_reenabled(wired):
    _, _ = wired
    req = admin_request()
    view = await pl.set_stage_enabled(
        REQ, pl.PipelineEnabledReq(stage_id="research", enabled=False), req)
    assert view["disabled"] == ["research"]
    assert [s["id"] for s in view["stages"] if s["enabled"]] == CATALOG_ORDER[1:]
    # 停用阶段仍出现在配置里（enabled=false），否则面板无法重新启用
    off = [s for s in view["stages"] if s["id"] == "research"]
    assert len(off) == 1 and off[0]["enabled"] is False

    view = await pl.set_stage_enabled(
        REQ, pl.PipelineEnabledReq(stage_id="research", enabled=True), req)
    assert [s["id"] for s in view["stages"]] == CATALOG_ORDER


async def test_custom_stage_crud_and_order(wired):
    _, pdb = wired
    req = admin_request()
    payload = pl.CustomStageReq(**compliance_def())
    view = await pl.create_custom_stage(REQ, payload, req)
    ids = [s["id"] for s in view["stages"]]
    assert ids == ["research", "plan", "design", "build", "compliance", "review", "test"]
    assert view["custom"] == ["compliance"]
    assert view["stages"][4]["prompt"].startswith("你是合规审查员")

    # 改序：把 compliance 提到最前
    orders = {s["id"]: i + 1 for i, s in enumerate(
        sorted(view["stages"], key=lambda s: 0 if s["id"] == "compliance" else s["order"]))}
    view = await pl.set_pipeline_order(REQ, pl.PipelineOrderReq(orders=orders), req)
    assert view["stages"][0]["id"] == "compliance"

    # 编辑：改名称与验收标准
    edited = pl.CustomStageReq(**compliance_def(name="合规复审", acceptance=["必须给出法条依据"]))
    view = await pl.update_custom_stage(REQ, "compliance", edited, req)
    row = next(s for s in view["stages"] if s["id"] == "compliance")
    assert row["name"] == "合规复审"
    assert row["acceptance"] == ["必须给出法条依据"]

    # 删除：定义移除，产出保留（本测试只验证配置层）
    view = await pl.delete_custom_stage(REQ, "compliance", req)
    assert view["custom"] == []
    assert await pdb.get_custom_stage(REQ, "compliance") is None


async def test_custom_stage_payload_dependencies_are_ignored(wired):
    """请求体里写死 input_doc_types 也不生效：依赖只认编排声明，且不落库。

    新建阶段默认没有上游（独立节点），所以这里读回的是空数组。
    """
    _, pdb = wired
    req = admin_request()
    payload = pl.CustomStageReq(**compliance_def(input_doc_types=["research"]))
    view = await pl.create_custom_stage(REQ, payload, req)
    row = next(s for s in view["stages"] if s["id"] == "compliance")
    assert row["input_doc_types"] == []
    # 落库是「干净定义」：不含任何推导出来的依赖，改序后不会被旧值绑死
    assert (await pdb.get_custom_stage(REQ, "compliance"))["input_doc_types"] == []

    # 改序后重新拉配置，依赖同步变化（不残留上一次推导结果）
    orders = {s["id"]: i + 1 for i, s in enumerate(
        sorted(view["stages"], key=lambda s: 0 if s["id"] == "compliance" else s["order"]))}
    moved = await pl.set_pipeline_order(REQ, pl.PipelineOrderReq(orders=orders), req)
    first = next(s for s in moved["stages"] if s["id"] == "compliance")
    assert first["input_doc_types"] == []


async def test_duplicate_and_invalid_custom_stage_rejected(wired):
    req = admin_request()
    await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), req)
    with pytest.raises(Exception) as e:
        await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), req)
    assert "已存在" in str(e.value)


async def test_reset_clears_all_structure_customization(wired):
    _, pdb = wired
    req = admin_request()
    await pl.set_stage_enabled(REQ, pl.PipelineEnabledReq(stage_id="research", enabled=False), req)
    await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), req)
    await pl.set_pipeline_order(REQ, pl.PipelineOrderReq(orders={"test": 1.5}), req)

    view = await pl.reset_pipeline(REQ, req)
    assert [s["id"] for s in view["stages"]] == CATALOG_ORDER
    assert view["custom"] == [] and view["disabled"] == []
    assert await pdb.list_custom_stages(REQ) == []


async def test_access_control_is_enforced(wired, monkeypatch):
    """非协作人访问被 403 拦截（写端点授权纪律）。"""
    _, _ = wired
    outsider = Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:outsider", "role": "member"}},
    })
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await pl.get_pipeline(REQ, outsider)
    assert e.value.status_code == 403


# ---------------------------------------------------------------------------
# 自定义 multi_doc 阶段：phases 的 API 往返 / 运行期取词 / 共享库导出
# ---------------------------------------------------------------------------
def multi_doc_payload(**kw):
    return pl.CustomStageReq(**{
        **compliance_def(kind="multi_doc"),
        "phases": [
            {"role": "compliance_checker", "label": "合规核对",
             "prompt": "逐条核对法条：{requirement_content}"},
            {"role": "legal_reviewer",
             "prompt": "复核上一子阶段：{phase.compliance_checker}"},
        ],
        **kw,
    })


async def test_multi_doc_custom_stage_roundtrip_and_prompt_lookup(wired):
    """phases 随定义落库 → 配置面板可回填 → 运行期按 role 取到子阶段提示词。"""
    orch, pdb = wired
    req = admin_request()
    view = await pl.create_custom_stage(REQ, multi_doc_payload(), req)
    row = next(s for s in view["stages"] if s["id"] == "compliance")
    assert [p["role"] for p in row["phases"]] == ["compliance_checker", "legal_reviewer"]
    assert row["phases"][0]["label"] == "合规核对"
    assert row["input_doc_types"] == []      # 新建阶段默认没有上游

    stored = await pdb.get_custom_stage(REQ, "compliance")
    assert [p["role"] for p in stored["phases"]] == ["compliance_checker", "legal_reviewer"]

    # 运行期取词：get_stage_prompts / _prompt_tpl 都按 role 命中自定义阶段的 phases
    prompts = await orch.get_stage_prompts("compliance", REQ)
    assert [p["key"] for p in prompts["prompts"]] == ["compliance_checker", "legal_reviewer"]
    assert "逐条核对法条" in prompts["prompts"][0]["prompt"]
    tpl, src = await orch._prompt_tpl(orch.get_stage("compliance"), "legal_reviewer", REQ)
    assert "复核上一子阶段" in tpl and src == "default"


async def test_multi_doc_without_phases_is_rejected(wired):
    """空 phases 不得创建：否则运行期会静默产出空草稿。"""
    req = admin_request()
    with pytest.raises(Exception) as e:
        await pl.create_custom_stage(
            REQ, pl.CustomStageReq(**compliance_def(kind="multi_doc")), req)
    assert "至少需要一个子阶段" in str(e.value)


async def test_multi_doc_phases_survive_reorder_and_export(wired):
    """改序不改写定义；共享库导出也带 phases，供其它需求复制选用。"""
    _, pdb = wired
    req = admin_request()
    await pl.create_custom_stage(REQ, multi_doc_payload(shared=True), req)
    view = await pl.set_pipeline_order(
        REQ, pl.PipelineOrderReq(orders={"compliance": 0.5}), req)
    assert view["stages"][0]["id"] == "compliance"
    stored = await pdb.get_custom_stage(REQ, "compliance")
    assert [p["role"] for p in stored["phases"]] == ["compliance_checker", "legal_reviewer"]

    lib = (await pl.list_shared_stages(REQ, req))["stages"]
    phases = next(s for s in lib if s["id"] == "compliance")["phases"]
    assert [p["role"] for p in phases] == ["compliance_checker", "legal_reviewer"]


# ---------------------------------------------------------------------------
# 运行层收口：策略字段 API 往返 / 级联清理 / stale 过滤
# ---------------------------------------------------------------------------
async def test_stage_policies_roundtrip_and_shared_export(wired):
    """自定义阶段能声明引擎策略；共享库导出时 doc_type 由 id 重指向。"""
    req = admin_request()
    payload = pl.CustomStageReq(**compliance_def(
        shared=True, require_ledger_confirmed=True,
        accept_role="compliance_lead", doc_type="legacy_name",
        reflection_policy={"auto_fix": "always", "gate_on_confirm": False},
    ))
    view = await pl.create_custom_stage(REQ, payload, req)
    row = next(s for s in view["stages"] if s["id"] == "compliance")
    assert row["require_ledger_confirmed"] is True
    assert row["accept_role"] == "compliance_lead"
    assert row["reflection_policy"]["auto_fix"] == "always"

    lib = (await pl.list_shared_stages(REQ, req))["stages"]
    src = next(s for s in lib if s["id"] == "compliance")
    assert src["require_ledger_confirmed"] is True
    assert src["reflection_policy"]["auto_fix"] == "always"
    assert src["doc_type"] == "compliance"      # 不带旧值，避免复制后脱钩


async def test_delete_custom_stage_purges_orphan_states(wired):
    """删除定义时级联清理全部 (阶段, 系统) 产出，不留永久孤儿。"""
    orch, _ = wired
    req = admin_request()
    await pl.create_custom_stage(REQ, pl.CustomStageReq(**compliance_def()), req)
    orch.state.put("compliance", "", "合规产出", status="confirmed")
    orch.state.put("compliance", "sys_a", "按系统产出", status="confirmed")
    orch.state.put("plan", "", "规划产出", status="confirmed")
    await pl.delete_custom_stage(REQ, "compliance", req)
    states = await orch.state.list_states(REQ)
    assert not any(sid == "compliance" for (sid, _cb) in states)
    assert ("plan", "") in states


async def test_mark_all_stages_stale_skips_disabled_stages(wired):
    """全量 stale 扫描只覆盖生效阶段，停用阶段的遗留产出不被误标。"""
    orch, _ = wired
    req = admin_request()
    await pl.set_stage_enabled(
        REQ, pl.PipelineEnabledReq(stage_id="research", enabled=False), req)
    orch.state.put("research", "", "旧调研", status="confirmed")
    orch.state.put("plan", "", "旧规划", status="confirmed")
    n = await orch.mark_all_stages_stale(REQ, "requirement")
    states = await orch.state.list_states(REQ)
    assert n == 1
    assert states[("plan", "")]["stale"] is True
    assert not states[("research", "")].get("stale")


async def test_structural_change_reconciles_stale(wired):
    """启停结构变更经 _validate_after_change 重算下游 stale。"""
    orch, _ = wired
    req = admin_request()
    orch.state.put("build", "", "构建产出", status="confirmed")
    await pl.set_stage_enabled(
        REQ, pl.PipelineEnabledReq(stage_id="design", enabled=False), req)
    states = await orch.state.list_states(REQ)
    assert states[("build", "")].get("stale") is True
