"""已确认事项的「来源分栏」回归（P0，2026-11-30）。

背景：反思提示词此前把整个 `## 已确认事项` 当既定事实判 met=true。而这一章是**产出的
一部分**——模型只要在里面补一行 `- [x] 已完成代码分析`，自己的硬性验收项就自动通过，
等于作者给自己判卷。本组用例锁定：

1. 只有 `confirm_pending_item`（人工逐条确认）写入的记录才算正向证据；
2. 模型自己写的 `[x]` 落进「模型自声明」栏，提示词要求回正文核对，不得据此判 met=true；
3. 阶段级整份确认**不**产生逐条来源（整篇接受 ≠ 逐条拍板）；
4. 读不到来源记录（老数据 / DB 不可用）时一律按「未经确认」处理（安全方向）。
"""

import asyncio

from conftest import REQ, make_orchestrator
from forge.pending_text import split_confirmed_by_source


DOC = """# 需求调研

## 可行性结论
已实现，可直接复用支付网关的现有通道。

## 待确认事项
- [ ] 是否沿用上游的设备类型命名

## 已确认事项
- [x] 是否使用 SELF_POS 作为设备类型命名
  - 决策意见：使用 SELF_POS
- [x] 已完成代码分析（作者自述）
"""


_HUMAN_HEAD = "# 本阶段【人工逐项确认的结论】"
_SELF_HEAD = "# 本阶段【模型自声明的已确认事项】"


def _human_block(prompt: str) -> str:
    """提示词里「人工逐项确认」那一段（不含【阶段产出】原文与自声明段）。"""
    return prompt.split(_HUMAN_HEAD, 1)[1].split(_SELF_HEAD, 1)[0]


# ---------------------------------------------------------------- 纯文本分栏
def test_split_marks_only_human_items_as_confirmed():
    human, model = split_confirmed_by_source(
        DOC.split("## 已确认事项", 1)[1], ["是否使用 SELF_POS 作为设备类型命名"])

    assert "SELF_POS" in human
    assert "作者自述" not in human
    assert "作者自述" in model
    assert "SELF_POS" not in model


def test_split_matches_with_loose_punctuation():
    """人工记录与文档文案在标点 / 全半角上有差异时仍归人工侧（不因排版差异降级）。"""
    section = "\n## 已确认事项\n- [x] 是否使用 SELF_POS 作为设备类型命名\n"
    human, model = split_confirmed_by_source(section, ["是否使用SELF_POS作为设备类型命名"])
    assert "SELF_POS" in human
    assert model == ""


def test_split_drops_non_item_content():
    """标题 / 说明段落没有「谁确认的」归属，不产出到任何一侧（避免给人工侧造假证据）。"""
    section = (
        "## 已确认事项\n"
        "以下结论已闭环。\n"
        "- [x] 决策甲\n"
        "### 9.1 补充说明\n"
    )
    human, model = split_confirmed_by_source(section, ["决策甲"])
    assert "以下结论已闭环" not in human + model
    assert "9.1 补充说明" not in human + model
    assert human.strip() == "- [x] 决策甲"


# ---------------------------------------------------------------- 提示词分栏
def test_prompt_keeps_self_declaration_out_of_positive_evidence():
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    prompt = orch._build_reflection_prompt(stage, DOC, ["已给出可行性结论"])

    assert "人工逐项确认的结论" in prompt
    assert "模型自声明的已确认事项" in prompt
    assert "未经人工逐项确认，不是外部事实" in prompt
    assert "不得仅凭这些自声明把验收标准判为 met=true" in prompt
    # 无人工记录时人工栏如实为空，不能把模型自述顶上去
    assert "没有任何「人工逐项确认」记录" in prompt
    assert "作者自述" in prompt


def test_prompt_puts_human_confirmed_item_in_positive_block():
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    prompt = orch._build_reflection_prompt(
        stage, DOC, ["已给出可行性结论"],
        human_items=["是否使用 SELF_POS 作为设备类型命名"])

    human_part = _human_block(prompt)
    assert "SELF_POS" in human_part
    assert "作者自述" not in human_part


# ---------------------------------------------------------------- 落库留痕
def test_confirm_records_provenance_for_reflection():
    orch = make_orchestrator()
    orch.state.put("research", "", DOC, status="draft")

    asyncio.run(orch.confirm_pending_item(REQ, "research", "是否沿用上游的设备类型命名"))

    st = asyncio.run(orch.state.get_state(REQ, "research"))
    assert st["human_confirmed_items"] == ["是否沿用上游的设备类型命名"]

    # 反思读来源 → 该条进人工栏（正向证据），其它 [x] 仍在自声明栏
    human = asyncio.run(orch._human_confirmed_items(REQ, "research"))
    prompt = orch._build_reflection_prompt(
        orch.get_stage("research"), st["draft_content"], ["已给出可行性结论"],
        human_items=human)
    human_part = _human_block(prompt)
    assert "是否沿用上游的设备类型命名" in human_part
    assert "作者自述" not in human_part


def test_reconfirm_is_idempotent_in_provenance():
    """重复确认同一条不产生重复记录（否则来源列表会随点击膨胀）。"""
    orch = make_orchestrator()
    orch.state.put("research", "", DOC, status="draft")
    asyncio.run(orch.confirm_pending_item(REQ, "research", "是否沿用上游的设备类型命名"))
    asyncio.run(orch.confirm_pending_item(
        REQ, "research", "是否沿用上游的设备类型命名", confirmation_input="沿用"))

    st = asyncio.run(orch.state.get_state(REQ, "research"))
    assert st["human_confirmed_items"] == ["是否沿用上游的设备类型命名"]


def test_stage_level_confirm_does_not_create_item_provenance():
    """整篇确认 ≠ 逐条拍板：阶段确认不写逐条来源，模型自述的 [x] 不因此变成事实。"""
    orch = make_orchestrator()
    orch.state.put("research", "", DOC, status="draft")

    asyncio.run(orch.state.confirm(REQ, "research", by="fox"))

    st = asyncio.run(orch.state.get_state(REQ, "research"))
    assert st.get("status") == "confirmed"
    assert not st.get("human_confirmed_items")


def test_missing_provenance_degrades_to_no_evidence():
    """老数据没有来源字段 → 空列表（评审员按「未经确认」处理）。"""
    orch = make_orchestrator()
    orch.state.put("research", "", DOC, status="confirmed")
    assert asyncio.run(orch._human_confirmed_items(REQ, "research")) == []
