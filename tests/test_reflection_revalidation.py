"""决策确认 / 重新确认后的「反思局部重验」回归测试（F8）。

背景：运行期反思是在待确认事项尚未拍板时算出的。用户确认后，若 reflection 仍是
旧的未达标结论，`reflection_unmet` 确认门会一直拦截 → 决策已闭环却无法确认阶段。
本组用例锁定：只重判未达标项、已通过项不动、确定性事实不被翻案、失败不影响确认。
"""

import pytest

from forge.stage_orchestrator import StageOrchestrator
from forge.stage_config import LEDGER_STAGE_ID
from tests.conftest import REQ


DOC = """# 需求调研

## 结论
- 自助 POS 设备类型命名已定。

## 待确认事项
- [ ] 是否沿用上游的设备类型命名

## 已确认事项
- [x] 是否使用 SELF_POS 作为设备类型命名
  - 决策意见：使用 SELF_POS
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


def _seed(orch: StageOrchestrator, items, **extra):
    return orch.state.put(
        "research", "", DOC, status="draft",
        reflection=_reflection(items), **extra)


def test_prompt_focus_only_unmet_criteria(orch: StageOrchestrator):
    """常规反思列全部标准；局部重验只列未达标标准，并注入刚闭环的决策与判定纪律。"""
    stage = orch.get_stage("research")
    all_crit = ["标准甲：可行性结论", "标准乙：设备命名已闭环", "标准丙：影响范围"]
    normal = orch._build_reflection_prompt(stage, DOC, all_crit)
    assert "局部重验" not in normal
    assert "（共 3 条）" in normal
    assert "1. 标准甲：可行性结论" in normal

    focused = orch._build_reflection_prompt(
        stage, DOC, all_crit,
        focus_criteria=["标准乙：设备命名已闭环"],
        decision_note="- 事项：是否使用 SELF_POS 命名\n- 决策意见：使用 SELF_POS\n",
        human_items=["是否使用 SELF_POS 作为设备类型命名"])
    assert "本轮是【局部重验】" in focused
    assert "（共 1 条）" in focused
    assert "1. 标准乙：设备命名已闭环" in focused
    assert "1. 标准甲：可行性结论" not in focused
    assert "用户刚闭环的决策" in focused
    assert "使用 SELF_POS" in focused
    assert "严禁" in focused and "不得改判" in focused
    # 决策变更后文档里的「已确认事项」章节仍照常注入；且该条属于**人工逐项确认**，
    # 归入正向证据栏，而不是「模型自声明」栏（后者不得据以判 met=true）
    human_part = focused.split("# 本阶段【人工逐项确认的结论】", 1)[1] \
                        .split("# 本阶段【模型自声明的已确认事项】", 1)[0]
    assert "是否使用 SELF_POS 作为设备类型命名" in human_part


async def test_revalidate_skips_when_no_unmet(orch: StageOrchestrator):
    """反思全通过（或无反思）时不触发 LLM 调用。"""
    called = []

    async def fake(*args, **kwargs):
        called.append(kwargs)
        return {}

    orch._run_reflection_llm = fake
    _seed(orch, [{"criterion": "标准甲", "met": True, "comment": "ok", "source": "met"}])
    res = await orch.revalidate_unmet_reflection(REQ, "research", item_text="某决策")
    assert res["revalidated"] is False
    assert res["reason"] == "no_unmet"
    assert not called

    # 虚拟阶段（台账）不参与管道，直接跳过
    res2 = await orch.revalidate_unmet_reflection(REQ, LEDGER_STAGE_ID)
    assert res2["reason"] == "virtual_stage"


async def test_revalidate_updates_only_unmet_and_unlocks_gate(orch: StageOrchestrator):
    """确认后只重判 2 条未达标项 → 全部转满足，已通过项原样保留，确认门放行。"""
    captured = {}

    async def fake(*args, **kwargs):
        captured.update(kwargs)
        return {
            "overall": "pass", "summary": "设备命名已由用户决策闭环",
            "items": [
                {"criterion": "标准乙：设备命名已闭环", "met": True,
                 "comment": "已确认使用 SELF_POS，结论明确", "source": "met"},
                {"criterion": "标准丙：影响范围", "met": True,
                 "comment": "决策已闭环，影响范围随之确定", "source": "met"},
            ],
            "suggestions": [], "checked": 2, "unmet": 0,
            "generated_at": "2026-01-02T00:00:00", "model": "vllm/chat",
        }

    orch._run_reflection_llm = fake
    _seed(orch, [
        {"criterion": "标准甲：可行性结论", "met": True, "comment": "原文已有结论", "source": "met"},
        {"criterion": "标准乙：设备命名已闭环", "met": False, "comment": "命名未定", "source": "llm"},
        {"criterion": "标准丙：影响范围", "met": False, "comment": "待命名确定", "source": "llm"},
    ], reflection_stale=True)

    # 确认门原本拦截（本用例同时种子了 reflection_stale，故只断言被拦）
    gate_before = await orch.check_reflection_gate(REQ, "research")
    assert gate_before["ok"] is False

    res = await orch.revalidate_unmet_reflection(
        REQ, "research", item_text="是否使用 SELF_POS 作为设备类型命名",
        decision="使用 SELF_POS")

    assert res["revalidated"] is True
    assert res["before_unmet"] == 2 and res["after_unmet"] == 0
    assert res["turned_met"] == 2 and res["overall"] == "pass"
    assert captured["focus_criteria"] == ["标准乙：设备命名已闭环", "标准丙：影响范围"]
    assert "SELF_POS" in captured["decision_note"]

    st = await orch.state.get_state(REQ, "research")
    refl = st["reflection"]
    assert refl["unmet"] == 0 and refl["overall"] == "pass"
    assert refl["checked"] == 3
    assert refl["revalidated_at"] and refl["revalidation_trigger"]
    assert refl["revalidated_criteria"] == captured["focus_criteria"]
    # 已通过项一字不动（连重验时间戳都不能有）
    assert refl["items"][0] == {
        "criterion": "标准甲：可行性结论", "met": True,
        "comment": "原文已有结论", "source": "met"}
    for it in refl["items"][1:]:
        assert it["met"] is True and it["source"] == "met"
        assert it["revalidated_at"] == refl["revalidated_at"]
    # update_reflection 顺带清掉反思过期标记
    assert "reflection_stale" not in st
    # 新结论落库后，确认门不再拦截
    gate_after = await orch.check_reflection_gate(REQ, "research")
    assert gate_after["ok"] is True


async def test_revalidate_keeps_objective_unmet(orch: StageOrchestrator):
    """构建/测试失败（objective）与章节缺失（section_contract）不因一次确认被翻案。"""
    async def fake(*args, **kwargs):
        return {
            "items": [
                {"criterion": "本地构建/编译通过", "met": True,
                 "comment": "文档说已通过", "source": "met"},
                {"criterion": "必备章节：结论", "met": True,
                 "comment": "文档说有", "source": "met"},
                {"criterion": "命名结论已闭环", "met": True,
                 "comment": "已确认 SELF_POS", "source": "met"},
            ],
            "overall": "pass", "summary": "", "suggestions": [],
            "checked": 3, "unmet": 0,
        }

    orch._run_reflection_llm = fake
    _seed(orch, [
        {"criterion": "本地构建/编译通过", "met": False, "comment": "构建失败", "source": "objective"},
        {"criterion": "必备章节：结论", "met": False, "comment": "缺章节", "source": "section_contract"},
        {"criterion": "命名结论已闭环", "met": False, "comment": "命名未定", "source": "llm"},
    ])
    res = await orch.revalidate_unmet_reflection(REQ, "research", item_text="命名决策")
    assert res["revalidated"] is True
    assert res["turned_met"] == 1
    assert res["after_unmet"] == 2 and res["overall"] == "partial"
    st = await orch.state.get_state(REQ, "research")
    assert [i["met"] for i in st["reflection"]["items"]] == [False, False, True]


async def test_revalidate_failure_is_non_fatal(orch: StageOrchestrator):
    """LLM 重验失败只返回 reason，不抛异常、不破坏原反思结论。"""
    async def fake(*args, **kwargs):
        raise RuntimeError("LiteLLM 不可用")

    orch._run_reflection_llm = fake
    before = _seed(orch, [
        {"criterion": "命名结论已闭环", "met": False, "comment": "未定", "source": "llm"},
    ])["reflection"]
    res = await orch.revalidate_unmet_reflection(REQ, "research", item_text="命名决策")
    assert res["revalidated"] is False and res["reason"] == "error"
    assert "LiteLLM 不可用" in res["error"]
    st = await orch.state.get_state(REQ, "research")
    assert st["reflection"] == before


async def test_confirm_pending_api_triggers_revalidation(monkeypatch, orch: StageOrchestrator):
    """确认 API 成功后自动触发重验；重验异常也不影响确认响应。"""
    confirm_api = pytest.importorskip("forge.api.confirm")

    async def noop_access(*args, **kwargs):
        return None

    async def fake_confirm(*args, **kwargs):
        return {"stage": "research", "item": "命名决策", "reconfirmed": False}

    async def fake_reval(*args, **kwargs):
        return {"revalidated": True, "before_unmet": 1, "after_unmet": 0,
                "turned_met": 1, "overall": "pass"}

    monkeypatch.setattr(confirm_api, "orchestrator", orch)
    monkeypatch.setattr(confirm_api, "_require_requirement_access", noop_access)
    monkeypatch.setattr(orch, "confirm_pending_item", fake_confirm)
    monkeypatch.setattr(orch, "revalidate_unmet_reflection", fake_reval)

    req = confirm_api.PendingConfirmReq(stage="research", text="命名决策", input="使用 SELF_POS")
    out = await confirm_api.confirm_pending(req, requirement_id=REQ)
    assert out["success"] is True
    assert out["reflection_revalidation"]["revalidated"] is True

    async def boom(*args, **kwargs):
        raise RuntimeError("重验挂了")

    monkeypatch.setattr(orch, "revalidate_unmet_reflection", boom)
    out2 = await confirm_api.confirm_pending(req, requirement_id=REQ)
    assert out2["success"] is True
    assert out2["reflection_revalidation"]["reason"] == "error"
