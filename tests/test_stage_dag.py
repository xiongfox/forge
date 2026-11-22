"""阶段级 DAG 编排：显式上游（needs）而非「并行组」快捷语义。

用户口径：要的是**类似 DAG 的编排**——每个阶段自由指定依赖哪些阶段，可以分叉
（一个上游喂多个下游）、可以汇合（一个下游等多个上游），而不是只能表达「跟上一组
并行」这种一维折叠。

实现约束：**顺序即拓扑序**（上游只能选自排在前面的阶段），因此 DAG 由构造保证无环，
用户永远不会看到「环」这种错误；UI 也只需列出前序阶段做勾选。

本文件锁住三条线：
1. 推导：依赖**只来自显式 needs**（初始各阶段互不依赖），分叉/汇合都成立；
2. 校验：上游不存在 / 排在后序 / 自指一律 400，`needs=null` 等同清空；
3. 运行语义：汇合阶段要等全部上游确认，分叉兄弟互不阻塞。
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from conftest import REQ
from test_pipeline_customization import CATALOG_ORDER, compliance_def, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl
import forge.api.stages as stage_api


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch()
    monkeypatch.setattr(pl, "db", pdb)
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", pdb)
    return orch, pdb


async def set_needs(orch, stage_id: str, needs):
    await orch.forge_db.save_stage_override(REQ, stage_id, {"needs": needs})


async def api_needs(stage_id: str, needs):
    return await pl.set_stage_needs(
        REQ, pl.PipelineNeedsReq(stage_id=stage_id, needs=needs), admin_request())


def _rows(view):
    return {s["id"]: s for s in view["stages"]}


# ---------------------------------------------------------------------------
# 推导：依赖只来自显式声明
# ---------------------------------------------------------------------------
async def test_explicit_needs_overrides_linear_upstream(wired):
    """review 只依赖 research（跳连）：不再等 plan / design / build。"""
    orch, _ = wired
    await set_needs(orch, "review", ["research"])

    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["review"]["input_doc_types"] == ["research"]
    # 其它阶段不受影响：build 仍是线性依赖
    assert eff["stages"]["build"]["input_doc_types"] == ["research", "plan", "design"]


async def test_fork_two_stages_on_same_upstream(wired):
    """分叉：design 与 build 都只依赖 research → 同层并行，互不为上游。"""
    orch, _ = wired
    await set_needs(orch, "design", ["research"])
    await set_needs(orch, "build", ["research"])

    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["design"]["input_doc_types"] == ["research"]
    assert eff["stages"]["build"]["input_doc_types"] == ["research"]
    # plan 的默认上游同样是 [research]，三者同层（第 1 层），plan 是该层组首
    assert eff["stages"]["design"]["layer"] == 1
    assert eff["stages"]["build"]["layer"] == 1
    assert eff["stages"]["build"]["parallel"] is True
    assert eff["stages"]["build"]["parallel_group"] == "plan"


async def test_join_waits_for_every_upstream(wired):
    """汇合：test 同时依赖 design 与 review，两者都要确认才放行。"""
    orch, _ = wired
    await set_needs(orch, "test", ["design", "review"])
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["test"]["input_doc_types"] == ["design", "review"]

    # 只确认 design → 仍被 review 拦住；补确认 review 后放行
    orch.state.put("design", None, "# 设计", status="confirmed")
    states = await orch.state.list_states_for_system(REQ, None)
    gate = await orch.check_gate(REQ, "test", states, pipeline=eff)
    assert gate["ok"] is False and gate["missing"] == ["review"]

    orch.state.put("review", None, "# 评审", status="confirmed")
    states = await orch.state.list_states_for_system(REQ, None)
    assert (await orch.check_gate(REQ, "test", states, pipeline=eff))["ok"] is True


async def test_empty_needs_means_no_dependency(wired):
    """needs=[] → 没有上游，可从第一步就跑（与首阶段同层）。"""
    orch, _ = wired
    await set_needs(orch, "test", [])

    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["test"]["input_doc_types"] == []
    assert eff["stages"]["test"]["layer"] == 0


async def test_layer_reflects_real_depth_and_may_go_back(wired):
    """层号 = 依赖深度（允许回退）：无上游的靠后阶段确实能第一步就跑。"""
    orch, _ = wired
    await set_needs(orch, "test", [])

    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["test"]["layer"] == 0
    assert eff["stages"]["research"]["layer"] == 0
    assert eff["stages"]["plan"]["layer"] == 1
    assert eff["stages"]["build"]["layer"] == 3


async def test_disabled_upstream_is_dropped_from_edges(wired):
    """上游被停用 → 依赖边自动收敛，不留悬空上游（否则门禁永远等不到产出）。"""
    orch, _ = wired
    await set_needs(orch, "test", ["design", "review"])
    await orch.forge_db.save_stage_override(REQ, "review", {"enabled": False})

    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["test"]["input_doc_types"] == ["design"]


# ---------------------------------------------------------------------------
# API：声明 / 校验 / 恢复默认
# ---------------------------------------------------------------------------
async def test_api_needs_roundtrip_and_view_flags(wired):
    orch, _ = wired
    view = await api_needs("build", ["research"])
    row = _rows(view)["build"]
    assert row["input_doc_types"] == ["research"]
    assert row["needs"] == ["research"] and row["needs_declared"] is True


async def test_api_needs_null_clears_to_no_upstream(wired):
    """`needs=null` 与 `needs=[]` 同义：清空上游 → 独立节点（没有隐含默认依赖）。"""
    orch, _ = wired
    await api_needs("build", ["research"])
    view = await api_needs("build", None)
    row = _rows(view)["build"]
    assert row["input_doc_types"] == []
    assert row["needs"] is None and row["needs_declared"] is False


async def test_api_needs_rejects_later_stage(wired):
    """顺序即拓扑序：不允许依赖排在后面的阶段（否则就不是可执行的 DAG）。"""
    orch, _ = wired
    with pytest.raises(HTTPException) as e:
        await api_needs("plan", ["build"])
    assert e.value.status_code == 400
    assert "之前" in e.value.detail


async def test_api_needs_rejects_unknown_stage(wired):
    orch, _ = wired
    with pytest.raises(HTTPException) as e:
        await api_needs("build", ["ghost"])
    assert e.value.status_code == 400
    assert "不在当前有效流程" in e.value.detail


async def test_api_needs_rejects_self_reference(wired):
    orch, _ = wired
    with pytest.raises(HTTPException) as e:
        await api_needs("build", ["build"])
    assert e.value.status_code == 400
    assert "不能依赖自己" in e.value.detail


async def test_api_needs_dedupes_and_ignores_blank(wired):
    orch, _ = wired
    view = await api_needs("build", ["research", "research", "  ", "plan"])
    assert _rows(view)["build"]["needs"] == ["research", "plan"]


async def test_api_needs_rejects_disabled_stage(wired):
    orch, _ = wired
    await orch.forge_db.save_stage_override(REQ, "build", {"enabled": False})
    with pytest.raises(HTTPException) as e:
        await api_needs("build", ["research"])
    assert e.value.status_code == 400
    assert "已停用" in e.value.detail


async def test_reset_clears_needs(wired):
    """恢复默认流程会连依赖一起清掉：回到「每个阶段都是独立节点」。"""
    orch, _ = wired
    req = admin_request()
    await api_needs("build", ["research"])
    view = await pl.reset_pipeline(REQ, req)
    row = _rows(view)["build"]
    assert row["needs"] is None
    assert row["input_doc_types"] == []


# ---------------------------------------------------------------------------
# 批量：一键串成线性链 / 全部断开
# ---------------------------------------------------------------------------
async def bulk(mode: str):
    return await pl.bulk_set_needs(
        REQ, pl.PipelineNeedsBulkReq(mode=mode), admin_request())


async def test_bulk_chain_connects_every_stage_to_previous(wired):
    """chain：按当前顺序逐段相连，首个阶段仍无上游（顺序执行的等价形态）。"""
    _, _ = wired
    rows = _rows(await bulk("chain"))
    assert rows["research"]["input_doc_types"] == []
    assert rows["plan"]["input_doc_types"] == ["research"]
    assert rows["design"]["input_doc_types"] == ["plan"]
    assert rows["test"]["input_doc_types"] == ["review"]
    # 串完是一条直线：每层只有自己，不再有同层兄弟
    assert all(r["parallel"] is False for r in rows.values())


async def test_bulk_clear_disconnects_everything(wired):
    """clear：所有阶段回到独立节点（依赖声明被清空）。"""
    _, _ = wired
    await bulk("chain")
    rows = _rows(await bulk("clear"))
    assert all(r["input_doc_types"] == [] for r in rows.values())
    assert all(r["needs"] is None for r in rows.values())
    assert all(r["layer"] == 0 for r in rows.values())


async def test_bulk_rejects_unknown_mode(wired):
    _, _ = wired
    with pytest.raises(HTTPException) as e:
        await bulk("reverse")
    assert e.value.status_code == 400


# ---------------------------------------------------------------------------
# 编排健康度：工作台点开需求就要看见「配了却没生效」的依赖
# ---------------------------------------------------------------------------
async def health(orch, pdb):
    eff = await orch.effective_pipeline(REQ)
    return orch.pipeline_health(eff, overrides=await pdb.list_stage_overrides(REQ))


async def test_health_ok_for_valid_pipeline(wired):
    orch, pdb = wired
    assert (await health(orch, pdb))["ok"] is True


async def test_health_reports_empty_pipeline(wired):
    orch, pdb = wired
    for sid in CATALOG_ORDER:
        await orch.forge_db.save_stage_override(REQ, sid, {"enabled": False})
    h = await health(orch, pdb)
    assert h["ok"] is False
    assert h["issues"][0]["code"] == "empty_pipeline"
    assert "可运行阶段" in h["issues"][0]["message"]


async def test_health_reports_self_and_later_upstream_from_legacy_overrides(wired):
    """写 API 会 400，但绕开口子落库的旧数据 / 直接改库必须仍被健康度点出来。"""
    orch, pdb = wired
    await orch.forge_db.save_stage_override(REQ, "plan", {"needs": ["plan", "build"]})
    codes = {i["code"] for i in (await health(orch, pdb))["issues"]}
    assert {"self_dependency", "upstream_not_before"} <= codes


async def test_health_reports_upstream_disabled_after_declared(wired):
    """上游先声明后停用：边被静默收敛，健康度要把这条失效连线点出来。"""
    orch, pdb = wired
    await set_needs(orch, "test", ["design", "review"])
    await orch.forge_db.save_stage_override(REQ, "review", {"enabled": False})
    issues = (await health(orch, pdb))["issues"]
    stale = [i for i in issues if i["code"] == "unknown_upstream" and i["upstream"] == "review"]
    assert stale and any(i["stage"] == "test" for i in stale)


async def test_health_reports_cycle_in_effective_graph(wired):
    orch, _ = wired
    eff = {
        "stages": {"a": {"input_doc_types": ["b"]}, "b": {"input_doc_types": ["a"]}},
        "order": ["a", "b"], "custom": [],
    }
    h = orch.pipeline_health(eff, {})
    assert h["ok"] is False
    assert any(i["code"] == "cycle" for i in h["issues"])


async def test_health_reports_invalid_custom_phase_dag(wired):
    orch, pdb = wired
    await pdb.save_custom_stage(REQ, compliance_def(
        kind="multi_doc",
        phases=[
            {"role": "draft", "prompt": "起草"},
            {"role": "check", "prompt": "复核", "needs": ["draft", "ghost"]},
        ],
    ))
    h = await health(orch, pdb)
    assert h["ok"] is False
    assert any(i["code"] == "invalid_phases" and i["stage"] == "compliance"
               for i in h["issues"])


async def test_list_stages_exposes_pipeline_health(wired, monkeypatch):
    orch, pdb = wired
    monkeypatch.setattr(stage_api, "db", pdb)
    monkeypatch.setattr(stage_api, "state", orch.state)
    monkeypatch.setattr(stage_api, "orchestrator", orch)
    data = await stage_api.list_stages(admin_request(), requirement_id=REQ)
    assert data["pipeline_health"] == {"ok": True, "issues": []}

    for sid in CATALOG_ORDER:
        await orch.forge_db.save_stage_override(REQ, sid, {"enabled": False})
    data = await stage_api.list_stages(admin_request(), requirement_id=REQ)
    assert data["pipeline_health"]["ok"] is False
    assert data["pipeline_health"]["issues"][0]["code"] == "empty_pipeline"
    assert data["stages"] == []
