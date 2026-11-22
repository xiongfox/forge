"""阶段级「跨系统契约台账参与模式」：off / consume / require。

用户诉求（2026-11-17）：**不是所有阶段都需要契约台账** —— 参与程度要在「流程编排」
里按阶段可配，而不是只有 sdlc.yaml 里 plan/design 的 require_ledger_confirmed 硬开关。

本文件锁住三件事：
1. 判定单一来源：`StageConfigMixin.ledger_mode` 的优先级（全局关 → 覆盖 → 定义 →
   旧字段 → consumers 白名单 → 默认 consume）；
2. 三处消费口径一致：提示词投影（render_interaction_ledger）、确认门禁
   （check_ledger_gate）、契约修订传导（mark_systems_stale）都只认这个字段 ——
   「编排里关掉了」不能只是 UI 关了；
3. API 落覆盖记录、可清除、非法值拒绝。
"""

import pytest
from starlette.requests import Request

from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator, seed_downstream, stale_of
from test_pipeline_customization import PipelineDB, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl
from forge.stage_config import (
    LEDGER_MODE_CONSUME,
    LEDGER_MODE_OFF,
    LEDGER_MODE_REQUIRE,
)


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch(linear=False)
    monkeypatch.setattr(pl, "db", pdb)
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", pdb)
    return orch, pdb


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "PUT", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


async def _seed_open_contracts(orch):
    """两套系统 research 入库：deduct/cancel 自动闭环，refund（单侧证据）待确认。"""
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    entries = await orch.get_ledger_entries(REQ)
    by_iface = {e["iface"]: e for e in entries}
    assert by_iface["POST /api/pay/refund"]["status"] == "draft"


# ---------------------------------------------------------------------------
# 1) 默认口径（未在编排里配置时）
# ---------------------------------------------------------------------------
def test_default_modes_follow_config():
    orch = make_orchestrator()
    assert orch.ledger_enabled() is True
    # sdlc.yaml 里 plan / design 声明了 require_ledger_confirmed: true
    assert orch.ledger_mode("plan") == LEDGER_MODE_REQUIRE
    assert orch.ledger_mode("design") == LEDGER_MODE_REQUIRE
    # 其余阶段（含来源阶段）默认只注入不拦截 —— 与引入本字段前行为一致
    for sid in ("research", "build", "review", "test"):
        assert orch.ledger_mode(sid) == LEDGER_MODE_CONSUME
    assert orch.ledger_require_confirmed("plan") is True
    assert orch.ledger_require_confirmed("build") is False


def test_global_switch_off_beats_every_stage():
    """全局关 = 恒 off：阶段级配什么都不该生效（面板据此显示只读）。"""
    orch = make_orchestrator()
    orch.ledger_config["enabled"] = False
    for sid in ("research", "plan", "design", "build"):
        assert orch.ledger_mode(sid) == LEDGER_MODE_OFF


# ---------------------------------------------------------------------------
# 2) 有效管道携带生效模式（覆盖 > 定义）
# ---------------------------------------------------------------------------
async def test_effective_pipeline_carries_resolved_mode():
    orch, pdb = make_orch(linear=False)
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["plan"]["ledger_mode"] == LEDGER_MODE_REQUIRE
    assert eff["stages"]["build"]["ledger_mode"] == LEDGER_MODE_CONSUME

    await pdb.save_stage_override(REQ, "design", {"ledger_mode": "off"})
    eff2 = await orch.effective_pipeline(REQ)
    assert eff2["stages"]["design"]["ledger_mode"] == LEDGER_MODE_OFF
    # 与门禁读取同一字段：编排里关了，require 判定立刻为 False
    assert orch.ledger_require_confirmed(
        "design", stage=eff2["stages"]["design"]) is False


async def test_custom_stage_declares_mode_and_rejects_bad_value():
    orch, _ = make_orch(linear=False)
    base = {
        "id": "compliance", "name": "合规审查", "kind": "doc",
        "prompt": "你是合规审查员。", "acceptance": ["逐条给出合规结论"],
    }
    ok, err, defn = orch.validate_custom_stage(
        {**base, "ledger_mode": "require"}, REQ)
    assert ok, err
    assert defn["ledger_mode"] == LEDGER_MODE_REQUIRE

    ok, err, _ = orch.validate_custom_stage({**base, "ledger_mode": "always"}, REQ)
    assert ok is False and "ledger_mode" in err

    # 不写该字段 = 走全局默认（不落库无意义默认值）
    ok, err, defn = orch.validate_custom_stage(dict(base), REQ)
    assert ok, err
    assert "ledger_mode" not in defn


# ---------------------------------------------------------------------------
# 3) 三处消费口径：投影 / 门禁 / stale 传导
# ---------------------------------------------------------------------------
async def test_off_stops_projection_and_gate(seeded):
    orch = seeded
    await _seed_open_contracts(orch)
    # 未配置时 plan 既能投影也能被拦（有未闭环条目，归属订单系统）
    assert await orch.render_interaction_ledger(REQ, CB_ORDER, "plan") != ""
    assert (await orch.check_ledger_gate(REQ, "plan", CB_ORDER))["ok"] is False

    await orch.forge_db.save_stage_override(REQ, "plan", {"ledger_mode": "off"})
    # 「不涉及」= 不注入（模型不该读它不背的契约）+ 不拦（未闭环不该卡它）
    assert await orch.render_interaction_ledger(REQ, CB_ORDER, "plan") == ""
    assert (await orch.check_ledger_gate(REQ, "plan", CB_ORDER))["ok"] is True
    # 同页其它阶段不受影响：design 仍是 require
    assert (await orch.check_ledger_gate(REQ, "design", CB_ORDER))["ok"] is False


async def test_require_mode_can_be_turned_on_for_any_stage(seeded):
    """build 默认只读对齐；编排里改成 require 后同样受门禁约束（旧的 consumers 白名单写不死）。"""
    orch = seeded
    await _seed_open_contracts(orch)
    assert (await orch.check_ledger_gate(REQ, "build", CB_PAY))["ok"] is True

    await orch.forge_db.save_stage_override(REQ, "build", {"ledger_mode": "require"})
    gate = await orch.check_ledger_gate(REQ, "build", CB_PAY)
    assert gate["ok"] is False
    assert {e["iface"] for e in gate["entries"]} == {"POST /api/pay/refund"}

    # 清除覆盖 → 回到 consume，重新放行
    await orch.forge_db.save_stage_override(REQ, "build", {"ledger_mode": None})
    assert (await orch.check_ledger_gate(REQ, "build", CB_PAY))["ok"] is True


async def test_consume_keeps_projection_but_never_blocks(seeded):
    orch = seeded
    await _seed_open_contracts(orch)
    await orch.forge_db.save_stage_override(REQ, "plan", {"ledger_mode": "consume"})
    assert (await orch.check_ledger_gate(REQ, "plan", CB_ORDER))["ok"] is True
    assert await orch.render_interaction_ledger(REQ, CB_ORDER, "plan") != ""


async def test_contract_change_does_not_dirty_off_stages(orch):
    """契约修订只传导到参与台账的阶段：off 的阶段不读契约，标脏它只是白跑一次。"""
    seed_downstream(orch)
    await orch.forge_db.save_stage_override(REQ, "design", {"ledger_mode": "off"})
    await orch.mark_systems_stale(REQ, [CB_ORDER], source="interaction")
    assert stale_of(orch, "plan", CB_ORDER) is True
    assert stale_of(orch, "design", CB_ORDER) is False
    assert stale_of(orch, "build", CB_ORDER) is True


async def test_source_stage_off_stops_ingest(seeded):
    """来源阶段设为「不涉及」后，确认它不再往台账写条目（否则关掉形同虚设）。"""
    orch = seeded
    await orch.forge_db.save_stage_override(REQ, "research", {"ledger_mode": "off"})
    await orch._ingest_ledger_if_source(REQ, "research", CB_ORDER)
    assert await orch.get_ledger_entries(REQ) == []

    await orch.forge_db.save_stage_override(REQ, "research", {"ledger_mode": None})
    await orch._ingest_ledger_if_source(REQ, "research", CB_ORDER)
    assert len(await orch.get_ledger_entries(REQ)) >= 1


# ---------------------------------------------------------------------------
# 4) API：写覆盖 / 清除 / 非法值
# ---------------------------------------------------------------------------
async def test_api_sets_and_clears_mode(wired):
    orch, pdb = wired
    req = admin_request()

    view = await pl.set_stage_ledger_mode(
        REQ, pl.PipelineLedgerModeReq(stage_id="build", mode="require"), req)
    row = next(s for s in view["stages"] if s["id"] == "build")
    assert row["ledger_mode"] == LEDGER_MODE_REQUIRE
    assert row["ledger_mode_declared"] is True
    assert pdb.overrides[(REQ, "build")]["ledger_mode"] == "require"
    # 顶部全局口径：面板据此说明「已启用 / 来源阶段」，全局关闭时阶段开关只读
    assert view["ledger"]["enabled"] is True
    assert view["ledger"]["source_stage"] == "research"
    assert set(view["ledger"]["modes"]) == {"off", "consume", "require"}

    # 留空 = 清除覆盖，回到默认（build 默认 consume）
    view = await pl.set_stage_ledger_mode(
        REQ, pl.PipelineLedgerModeReq(stage_id="build", mode=""), req)
    row = next(s for s in view["stages"] if s["id"] == "build")
    assert row["ledger_mode"] == LEDGER_MODE_CONSUME
    assert row["ledger_mode_declared"] is False
    assert "ledger_mode" not in (pdb.overrides.get((REQ, "build")) or {})


async def test_api_rejects_bad_mode_and_unknown_stage(wired):
    from fastapi import HTTPException

    _, _ = wired
    req = admin_request()
    with pytest.raises(HTTPException) as ei:
        await pl.set_stage_ledger_mode(
            REQ, pl.PipelineLedgerModeReq(stage_id="plan", mode="always"), req)
    assert ei.value.status_code == 400

    with pytest.raises(HTTPException) as ei:
        await pl.set_stage_ledger_mode(
            REQ, pl.PipelineLedgerModeReq(stage_id="nope", mode="off"), req)
    assert ei.value.status_code == 400


# ---------------------------------------------------------------------------
# 5) 入口可见性判据：active_stages（来源阶段不计入，无下游消费才隐藏胶囊）
# ---------------------------------------------------------------------------
async def test_active_stage_count_tracks_every_stage_off():
    """默认非来源阶段消费台账 → 计数 >0；把全部下游逐个设 off → 归零。"""
    orch, pdb = make_orch(linear=False)
    eff = await orch.effective_pipeline(REQ)
    stages = [s for s in eff["order"] if s != orch.ledger_source_stage()]
    assert stages
    assert await orch.ledger_active_stage_count(REQ) == len(stages)

    # 只关一个下游不算隐藏（用户口径：所有下游 off 才隐藏）
    await pdb.save_stage_override(REQ, stages[0], {"ledger_mode": "off"})
    assert await orch.ledger_active_stage_count(REQ) == len(stages) - 1

    # 全部下游关掉才归零
    for sid in stages:
        await pdb.save_stage_override(REQ, sid, {"ledger_mode": "off"})
    assert await orch.ledger_active_stage_count(REQ) == 0

    # 重新打开任意一个下游 → 入口重新可见
    await pdb.save_stage_override(REQ, stages[-1], {"ledger_mode": "consume"})
    assert await orch.ledger_active_stage_count(REQ) == 1


async def test_active_stage_count_excludes_source_stage():
    """冶商场景：来源阶段 research 仍默认 consume，但它不算消费；评审 off → 0（入口隐藏）。

    用户 2026-11-17 定口径：来源阶段是台账的**产生者**，不能因为它是默认 consume
    就把「全部下游已 off」的需求顶住——冶商把评审设 off 后胶囊就该消失。
    """
    orch, pdb = make_orch(linear=False)
    eff = await orch.effective_pipeline(REQ)
    stages = list(eff["order"])
    source = orch.ledger_source_stage()
    assert source in stages
    downstream = [s for s in stages if s != source]

    # 只留来源 + 一个下游（模拟冶商：research + review）
    for sid in downstream[:-1]:
        await pdb.save_stage_override(REQ, sid, {"enabled": False})
    await pdb.save_stage_override(REQ, downstream[-1], {"ledger_mode": "off"})
    eff2 = await orch.effective_pipeline(REQ)
    assert set(eff2["order"]) == {source, downstream[-1]}
    # 来源仍是非 off，但被排除 → 计数 0
    assert (eff2["stages"][source] or {}).get("ledger_mode") != LEDGER_MODE_OFF
    assert await orch.ledger_active_stage_count(REQ) == 0

    # 把下游消费打开 → 入口重现
    await pdb.save_stage_override(REQ, downstream[-1], {"ledger_mode": "consume"})
    assert await orch.ledger_active_stage_count(REQ) == 1


async def test_active_stage_count_zero_when_global_off():
    """全局关闭时各阶段 mode 恒 off，计数自然归零（无需逐个配阶段）。"""
    orch, _ = make_orch(linear=False)
    assert await orch.ledger_active_stage_count(REQ) > 0
    orch.ledger_config["enabled"] = False
    assert await orch.ledger_active_stage_count(REQ) == 0


async def test_active_stage_count_ignores_disabled_stages():
    """被移出流程的阶段不参与计数：仅剩的生效阶段 off 即为 0。"""
    orch, pdb = make_orch(linear=False)
    eff = await orch.effective_pipeline(REQ)
    stages = list(eff["order"])
    for sid in stages[:-1]:
        await pdb.save_stage_override(REQ, sid, {"enabled": False})
    await pdb.save_stage_override(REQ, stages[-1], {"ledger_mode": "off"})
    eff2 = await orch.effective_pipeline(REQ)
    assert eff2["order"] == [stages[-1]]
    assert await orch.ledger_active_stage_count(REQ) == 0


async def test_api_get_ledger_downstreams_active_stages(monkeypatch):
    """GET 台账接口把 active_stages 下发给前端，入口胶囊据此显隐（接线回归）。"""
    import forge.api.ledger as lg

    orch, pdb = make_orch(linear=False)
    monkeypatch.setattr(lg, "orchestrator", orch)

    async def _allow(*a, **k):
        return None
    monkeypatch.setattr(lg, "_require_requirement_access", _allow)

    view = await lg.get_interaction_ledger(REQ, codebase_id=None, auto_ingest=False)
    stages = [s for s in (await orch.effective_pipeline(REQ))["order"]
              if s != orch.ledger_source_stage()]
    assert view["active_stages"] == len(stages)  # 默认下游消费台账（来源不计）

    for sid in stages:
        await pdb.save_stage_override(REQ, sid, {"ledger_mode": "off"})
    view2 = await lg.get_interaction_ledger(REQ, codebase_id=None, auto_ingest=False)
    assert view2["active_stages"] == 0  # 全部下游 off → 前端隐藏入口
