"""验收标准（判定基准）变更 → 既有反思失效的回归测试。

现场（requirements:74ec1971 / research）：用户通过「定制」把验收标准改成 7 条，
重新点「确定」仍按默认 8 条算出的旧反思结论拦截；卡片上也没有「重新反思」入口，
因为 `reflection_stale` 一直为空——界面上的黄条与按钮只在它置位时出现。

根因：反思结论 =「产出」对「验收标准」的判定，但只有产出变化（人工编辑 / 采用旧版本）
会标 stale，判定基准变化没有传递到同一通道，形成「改了标准却按旧标准判、还改不动」的死结。

判据：保存定制前后各取一次**生效验收标准**，真的变了才标过期（同值保存 / 只改提示词
与技能不该凭空多出一条黄条）。
"""

import pytest
from starlette.requests import Request

from conftest import REQ, CB_ORDER, CB_PAY
from conftest import make_orchestrator

import forge.api.deps as deps
import forge.api.overrides as ovr
from forge.api.overrides import StageOverrideReq

DOC = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、业务影响范围

订单域与支付域联调。
"""


def _reflection(items):
    return {
        "overall": "partial",
        "summary": "存在未达标项",
        "items": items,
        "suggestions": ["补齐结论"],
        "checked": len(items),
        "unmet": sum(1 for i in items if not i.get("met")),
        "generated_at": "2026-01-01T00:00:00",
        "model": "vllm/chat",
    }


UNMET = [{"criterion": "验收标准5：跨代码库数据交互专章及契约",
          "met": False, "comment": "缺专章", "source": "llm"}]


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "PUT", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


@pytest.fixture
def wired(monkeypatch):
    orch = make_orchestrator()
    monkeypatch.setattr(ovr, "orchestrator", orch)
    monkeypatch.setattr(ovr, "state", orch.state)
    monkeypatch.setattr(ovr, "db", orch.forge_db)
    monkeypatch.setattr(deps, "db", orch.forge_db)
    return orch


def _seed_reflection(orch, codebase: str = ""):
    orch.state.put("research", codebase, DOC, status="draft", reflection=_reflection(UNMET))


async def _save(orch, **fields):
    return await ovr.save_stage_override(
        REQ, "research", StageOverrideReq(**fields), admin_request())


async def test_acceptance_change_marks_reflection_stale(wired):
    """改验收标准 → 旧反思标过期（这是确认门与「重新反思」入口的唯一开关）。"""
    orch = wired
    _seed_reflection(orch)
    assert not (await orch.state.get_state(REQ, "research", "")).get("reflection_stale")

    res = await _save(orch, acceptance=["乙：新标准一", "丙：新标准二"])

    assert res["reflection_invalidated"] == 1
    rec = await orch.state.get_state(REQ, "research", "")
    assert rec["reflection_stale"] is True
    # 反思结论本身保留（历史事实），只是被标记为不再代表当前判定
    assert rec["reflection"]["unmet"] == 1


async def test_same_acceptance_keeps_reflection_valid(wired):
    """重复保存同一份标准（界面「保存定制」常见）不该误标过期。"""
    orch = wired
    _seed_reflection(orch)
    first = await _save(orch, acceptance=["乙：新标准一"])
    assert first["reflection_invalidated"] == 1
    # 清掉标记，模拟用户已完成「重新反思」
    rec = await orch.state.get_state(REQ, "research", "")
    rec.pop("reflection_stale", None)
    await orch.state._persist(REQ, "research", rec, codebase_id=None)

    second = await _save(orch, acceptance=["乙：新标准一"])

    assert second["reflection_invalidated"] == 0
    rec = await orch.state.get_state(REQ, "research", "")
    assert not rec.get("reflection_stale")


async def test_prompt_only_patch_keeps_reflection_valid(wired):
    """提示词 / 技能不是判定基准，改它们不触发反思失效。"""
    orch = wired
    _seed_reflection(orch)

    res = await _save(orch, prompts={"main": "改一改提示词"})

    assert res["reflection_invalidated"] == 0
    rec = await orch.state.get_state(REQ, "research", "")
    assert not rec.get("reflection_stale")


async def test_all_systems_marked(wired):
    """多代码库下各系统产出独立：标准是阶段级的，每个有反思的系统都要标。"""
    orch = wired
    _seed_reflection(orch, CB_ORDER)
    _seed_reflection(orch, CB_PAY)

    res = await _save(orch, acceptance=["乙：新标准"])

    assert res["reflection_invalidated"] == 2
    for cb in (CB_ORDER, CB_PAY):
        rec = await orch.state.get_state(REQ, "research", cb)
        assert rec["reflection_stale"] is True


async def test_stage_without_reflection_not_marked(wired):
    """还没跑过的阶段改标准，不该凭空冒出一条「反思已过期」。"""
    orch = wired
    orch.state.put("research", "", DOC, status="draft")   # 无 reflection

    res = await _save(orch, acceptance=["乙：新标准"])

    assert res["reflection_invalidated"] == 0
    rec = await orch.state.get_state(REQ, "research", "")
    assert not rec.get("reflection_stale")


async def test_gate_blocks_with_stale_message(wired):
    """标过期后确认门必须拦，并明确说「产出或验收标准」——用户才知道改哪里。"""
    orch = wired
    _seed_reflection(orch)
    await _save(orch, acceptance=["乙：新标准"])

    gate = await orch.check_reflection_gate(REQ, "research")

    assert gate["ok"] is False
    assert gate["blocked_by"] == "reflection_stale"
    assert gate["stale"] is True
    assert "验收标准" in gate["items"][0]["text"]
    assert "重新反思" in gate["items"][0]["text"]


async def test_delete_override_invalidates_when_acceptance_reverts(wired):
    """「恢复全部默认」同样改变了判定基准，也要让旧反思失效。"""
    orch = wired
    await _save(orch, acceptance=["乙：被定制的标准"])
    _seed_reflection(orch)   # 按定制标准跑出的反思

    res = await ovr.delete_stage_override(REQ, "research", admin_request())

    assert res["reflection_invalidated"] == 1
    rec = await orch.state.get_state(REQ, "research", "")
    assert rec["reflection_stale"] is True


async def test_mark_is_idempotent(wired):
    """已标过的不重复计数（前端刷新 / 连续保存不会累加）。"""
    orch = wired
    _seed_reflection(orch)

    assert await orch.state.mark_reflection_stale(REQ, "research") == 1
    assert await orch.state.mark_reflection_stale(REQ, "research") == 0
