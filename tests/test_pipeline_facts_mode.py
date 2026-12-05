"""阶段级「代码事实清单参与模式」：off / consume / strict（P2-e）。

与 `test_pipeline_ledger_mode.py` 同构，锁的是同一件事在清单这一侧成立：

1. **判定单一来源**：`ConfigService.facts_mode` 的优先级（全局关 → 阶段/需求级显式值 →
   全局 `stage_modes` → 默认 consume）。投影注入、引用门禁、失效重算都只读这个解析结果；
2. **编排里的覆盖真的生效**：`effective_pipeline` 必须把需求级覆盖折进生效值。此前它只读
   阶段定义，于是「把 design 设成不参与清单」只关了面板上的开关，提示词照注入、门禁照拦；
3. **回显与写入成对**：API 落覆盖、可清除、非法值拒绝，停用阶段也按同口径现算回显 ——
   写得进读不出的配置等于死配置。
"""

import pytest
from starlette.requests import Request

from conftest import REQ, make_orchestrator
from test_pipeline_customization import PipelineDB, make_orch

import forge.api.deps as deps
import forge.api.pipeline as pl
from forge.stage_config import (
    FACTS_MODE_CONSUME,
    FACTS_MODE_OFF,
    FACTS_MODE_STRICT,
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


# ---------------------------------------------------------------------------
# 1) 解析口径（未配置时）
# ---------------------------------------------------------------------------
def test_default_modes_follow_config():
    orch = make_orchestrator()
    assert orch.facts_enabled() is True
    # sdlc.yaml 的 stage_modes 只给 design 开了 strict
    assert orch.facts_mode("design") == FACTS_MODE_STRICT
    for sid in ("research", "plan", "build", "review", "test"):
        assert orch.facts_mode(sid) == FACTS_MODE_CONSUME


def test_global_switch_off_beats_every_stage():
    """全局关 = 恒 off：阶段级配什么都不该生效（面板据此把开关显示为只读）。"""
    orch = make_orchestrator()
    orch.facts_config = dict(orch.facts_config, enabled=False)
    for sid in ("design", "plan", "build"):
        assert orch.facts_mode(sid) == FACTS_MODE_OFF


def test_explicit_value_beats_stage_modes_and_bad_value_falls_through():
    orch = make_orchestrator()
    assert orch.facts_mode("plan", {"facts_mode": "strict"}) == FACTS_MODE_STRICT
    assert orch.facts_mode("design", {"facts_mode": "off"}) == FACTS_MODE_OFF
    # 非法值不认，回落到全局 stage_modes（design 命中 strict）而不是当没配置直接用默认
    assert orch.facts_mode("design", {"facts_mode": "always"}) == FACTS_MODE_STRICT
    assert orch.facts_mode("plan", {"facts_mode": "always"}) == FACTS_MODE_CONSUME


# ---------------------------------------------------------------------------
# 2) 有效管道携带生效模式（需求级覆盖 > 阶段定义 > 全局）
# ---------------------------------------------------------------------------
async def test_effective_pipeline_carries_resolved_mode():
    orch, pdb = make_orch(linear=False)
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["design"]["facts_mode"] == FACTS_MODE_STRICT
    assert eff["stages"]["build"]["facts_mode"] == FACTS_MODE_CONSUME

    await pdb.save_stage_override(REQ, "build", {"facts_mode": "strict"})
    eff2 = await orch.effective_pipeline(REQ)
    assert eff2["stages"]["build"]["facts_mode"] == FACTS_MODE_STRICT

    # 关掉某阶段：与门禁读取同一字段，编排里关了就该立刻不注入、不拦
    await pdb.save_stage_override(REQ, "design", {"facts_mode": "off"})
    eff3 = await orch.effective_pipeline(REQ)
    assert orch.facts_mode("design", stage=eff3["stages"]["design"]) == FACTS_MODE_OFF


async def test_request_override_beats_stage_definition():
    """需求级覆盖把内置的 strict 关成 consume 也须成立（覆盖优先于定义，不是取严）。"""
    orch, pdb = make_orch(linear=False)
    await pdb.save_stage_override(REQ, "design", {"facts_mode": "consume"})
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["design"]["facts_mode"] == FACTS_MODE_CONSUME


async def test_global_off_freezes_effective_modes():
    orch, pdb = make_orch(linear=False)
    await pdb.save_stage_override(REQ, "build", {"facts_mode": "strict"})
    orch.facts_config = dict(orch.facts_config, enabled=False)
    eff = await orch.effective_pipeline(REQ)
    assert {s["facts_mode"] for s in eff["stages"].values()} == {FACTS_MODE_OFF}


# ---------------------------------------------------------------------------
# 3) 自定义阶段声明模式：非法值拒绝，不写不落字段
# ---------------------------------------------------------------------------
def test_custom_stage_validates_facts_mode():
    orch, _ = make_orch(linear=False)
    base = {
        "id": "security", "name": "安全审查", "kind": "doc",
        "prompt": "你是安全审查员。", "acceptance": ["逐条给出风险结论"],
    }
    ok, err, defn = orch.validate_custom_stage({**base, "facts_mode": "strict"}, REQ)
    assert ok, err
    assert defn["facts_mode"] == FACTS_MODE_STRICT

    # 静默回落会让「我明明设成不注入，为什么还在注入」无从排查 → 必须报错
    ok, err, _ = orch.validate_custom_stage({**base, "facts_mode": "always"}, REQ)
    assert ok is False and "facts_mode" in err

    ok, err, defn = orch.validate_custom_stage(dict(base), REQ)
    assert ok, err
    assert "facts_mode" not in defn


# ---------------------------------------------------------------------------
# 4) API：写覆盖 / 清除 / 非法值 / 全局口径回显
# ---------------------------------------------------------------------------
async def test_api_sets_and_clears_mode(wired):
    orch, pdb = wired
    req = admin_request()

    view = await pl.set_stage_facts_mode(
        REQ, pl.PipelineFactsModeReq(stage_id="build", mode="strict"), req)
    row = next(s for s in view["stages"] if s["id"] == "build")
    assert row["facts_mode"] == FACTS_MODE_STRICT
    assert row["facts_mode_declared"] is True
    assert pdb.overrides[(REQ, "build")]["facts_mode"] == "strict"
    # 顶部全局口径：面板据此说明「已启用 / 门禁是否开」，全局关闭时阶段开关只读
    assert view["facts"]["enabled"] is True
    assert view["facts"]["gate"] is True
    assert set(view["facts"]["modes"]) == {"off", "consume", "strict"}
    assert set(view["facts"]["labels"]) == {"off", "consume", "strict"}

    # 留空 = 清除覆盖，回到默认（build 默认 consume）
    view = await pl.set_stage_facts_mode(
        REQ, pl.PipelineFactsModeReq(stage_id="build", mode=""), req)
    row = next(s for s in view["stages"] if s["id"] == "build")
    assert row["facts_mode"] == FACTS_MODE_CONSUME
    assert row["facts_mode_declared"] is False
    assert "facts_mode" not in (pdb.overrides.get((REQ, "build")) or {})


async def test_api_rejects_bad_mode_and_unknown_stage(wired):
    from fastapi import HTTPException

    _, _ = wired
    req = admin_request()
    with pytest.raises(HTTPException) as ei:
        await pl.set_stage_facts_mode(
            REQ, pl.PipelineFactsModeReq(stage_id="plan", mode="always"), req)
    assert ei.value.status_code == 400

    with pytest.raises(HTTPException) as ei:
        await pl.set_stage_facts_mode(
            REQ, pl.PipelineFactsModeReq(stage_id="nope", mode="off"), req)
    assert ei.value.status_code == 400


async def test_disabled_stage_echoes_configured_mode(wired):
    """停用阶段也要回显**现算后的**模式：重新启用后按同一口径立刻生效。"""
    orch, pdb = wired
    req = admin_request()
    await pdb.save_stage_override(REQ, "review", {"enabled": False})
    await pdb.save_stage_override(REQ, "review", {"facts_mode": "strict"})

    view = await pl.get_pipeline(REQ, req)
    row = next(s for s in view["stages"] if s["id"] == "review")
    assert row["enabled"] is False
    assert row["facts_mode"] == FACTS_MODE_STRICT
    assert row["facts_mode_declared"] is True


async def test_api_reports_override_as_declared_when_global_off(wired):
    """全局关闭时：覆盖照样存（诚实回显 declared=True），但生效值恒 off（配了也不生效）。"""
    orch, pdb = wired
    req = admin_request()
    orch.facts_config = dict(orch.facts_config, enabled=False)

    view = await pl.set_stage_facts_mode(
        REQ, pl.PipelineFactsModeReq(stage_id="build", mode="strict"), req)
    row = next(s for s in view["stages"] if s["id"] == "build")
    assert row["facts_mode"] == FACTS_MODE_OFF
    assert row["facts_mode_declared"] is True
    assert view["facts"]["enabled"] is False

    # 重新打开全局 → 那条覆盖立即生效（不是被全局关闭时顺手清掉）
    orch.facts_config = dict(orch.facts_config, enabled=True)
    view = await pl._pipeline_view(REQ)
    row = next(s for s in view["stages"] if s["id"] == "build")
    assert row["facts_mode"] == FACTS_MODE_STRICT


async def test_pipeline_db_override_roundtrip(wired):
    """覆盖记录落库只留最新一份，且清除后不留空壳（否则面板误显示「已配置」）。"""
    _, pdb = wired
    await pdb.save_stage_override(REQ, "plan", {"facts_mode": "off"})
    assert pdb.overrides[(REQ, "plan")]["facts_mode"] == "off"
    await pdb.save_stage_override(REQ, "plan", {"facts_mode": None})
    assert "facts_mode" not in (pdb.overrides.get((REQ, "plan")) or {})
