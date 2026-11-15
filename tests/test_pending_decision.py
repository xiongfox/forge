"""确认后的「决策意见」口径回归。

产品约定：待确认事项被确认后，在「已确认事项」里**不再展示建议，只展示决策意见**；
决策意见 = 用户确认时填写的意见，用户未填写则沿用该项「建议」原文（等于直接采纳建议）。

用例锁住：
1. 确认动作把 `- 建议：` 改写成 `- 决策意见：`（未填意见 → 建议原文；填了 → 用户输入）；
2. 「需输入」类事项的历史 `- 确认：` 子行并入决策意见，不再同块出现两行结论；
3. 重新确认：填新意见覆盖、留空保留原决策；
4. 旧文档（只有建议 / 确认子行）读取时 decision 按同一口径回退，下游注入也归一为决策意见；
5. 重跑对齐回填用决策意见，不复活「建议」。
"""

import asyncio

from forge.stage_pending import StagePendingMixin

from conftest import CB_PAY, REQ, make_orchestrator


def _doc(pending_block: str, confirmed: str = "") -> str:
    body = "# 技术方案（支付系统）\n\n## 一、改动点\n\n略。\n\n## 待确认事项\n\n" + pending_block
    if confirmed:
        body += "\n" + confirmed
    return body + "\n"


PENDING = (
    "- [ ] 扣款接口超时时间取哪个值\n"
    "  - 建议：沿用代码现状 5s\n"
    "  - 影响：影响失败重试次数\n"
)
PENDING_NEEDS_INPUT = (
    "- [ ] 状态码与内部状态的对照关系\n"
    "  - 建议：按现有枚举映射\n"
    "  - 需输入：请提供标准字典对照表\n"
)


async def _seed_and_confirm(orch, doc, item_text, input_=None):
    orch.state.put("plan", CB_PAY, doc, status="draft")
    await orch.confirm_pending_item(
        REQ, "plan", item_text, confirmation_input=input_, codebase_id=CB_PAY)
    st = await orch.state.get_state(REQ, "plan", CB_PAY)
    return st["draft_content"]


# ---------------------------------------------------------------------------
# 确认动作：建议 → 决策意见
# ---------------------------------------------------------------------------
def test_confirm_without_input_uses_suggestion_as_decision():
    """未填意见 → 决策意见沿用建议原文；已确认块里不再出现「建议」。"""
    orch = make_orchestrator()

    text = asyncio.run(_seed_and_confirm(orch, _doc(PENDING), "扣款接口超时时间取哪个值"))

    assert "- [x] 扣款接口超时时间取哪个值" in text
    assert "  - 决策意见：沿用代码现状 5s" in text
    assert "- 建议：" not in text
    # 影响行保留（它不属于「建议」，仍是有用上下文）
    assert "  - 影响：影响失败重试次数" in text


def test_confirm_with_input_overrides_suggestion():
    """填了意见 → 决策意见用用户输入，原建议被丢弃。"""
    orch = make_orchestrator()

    text = asyncio.run(_seed_and_confirm(
        orch, _doc(PENDING), "扣款接口超时时间取哪个值", input_="改成 3s，失败立即冲正"))

    assert "  - 决策意见：改成 3s，失败立即冲正" in text
    assert "沿用代码现状 5s" not in text
    assert "- 建议：" not in text


def test_needs_input_confirm_keeps_single_decision_line():
    """「需输入」类事项：历史 `- 确认：` 并入决策意见，块内只剩一行结论。"""
    orch = make_orchestrator()

    text = asyncio.run(_seed_and_confirm(
        orch, _doc(PENDING_NEEDS_INPUT), "状态码与内部状态的对照关系",
        input_="SUCCESS=1, FAIL=2, UNKNOWN=9"))

    assert text.count("决策意见：") == 1
    assert "  - 决策意见：SUCCESS=1, FAIL=2, UNKNOWN=9" in text
    assert "- 确认：" not in text
    assert "- 建议：" not in text
    # 「需输入」诉求本身保留（下游仍需知道这条信息的来源）
    assert "  - 需输入：请提供标准字典对照表" in text


def test_reconfirm_overwrites_and_empty_keeps_decision():
    """重新确认：填新意见覆盖；留空保留原决策意见（不回退成建议）。"""
    orch = make_orchestrator()

    async def _run():
        await _seed_and_confirm(orch, _doc(PENDING), "扣款接口超时时间取哪个值",
                                input_="改成 3s")
        await orch.confirm_pending_item(
            REQ, "plan", "扣款接口超时时间取哪个值",
            confirmation_input="最终定 4s", codebase_id=CB_PAY)
        st1 = (await orch.state.get_state(REQ, "plan", CB_PAY))["draft_content"]
        await orch.confirm_pending_item(
            REQ, "plan", "扣款接口超时时间取哪个值", codebase_id=CB_PAY)
        st2 = (await orch.state.get_state(REQ, "plan", CB_PAY))["draft_content"]
        return st1, st2

    st1, st2 = asyncio.run(_run())
    assert "  - 决策意见：最终定 4s" in st1
    assert "  - 决策意见：最终定 4s" in st2
    assert st2.count("决策意见：") == 1
    assert "- 建议：" not in st2


# ---------------------------------------------------------------------------
# 读取 / 注入：旧数据按同一口径回退
# ---------------------------------------------------------------------------
def test_extract_confirmed_items_falls_back_to_suggestion():
    """历史文档已确认块只有建议行 → decision 回退建议（UI 因此只展示决策意见）。"""
    legacy = _doc(
        "",
        "## 已确认事项\n\n"
        "- [x] 扣款接口超时时间取哪个值\n"
        "  - 建议：沿用代码现状 5s\n")
    items = StagePendingMixin.extract_confirmed_items(legacy)

    assert len(items) == 1
    assert items[0]["decision"] == "沿用代码现状 5s"
    assert items[0]["suggestion"] == "沿用代码现状 5s"  # 原字段保留，仅展示层不再用它


def test_extract_confirmed_items_prefers_decision_line():
    """新格式：决策意见优先于残留的建议行。"""
    new_doc = _doc(
        "",
        "## 已确认事项\n\n"
        "- [x] 扣款接口超时时间取哪个值\n"
        "  - 决策意见：改成 3s\n")
    items = StagePendingMixin.extract_confirmed_items(new_doc)

    assert items[0]["decision"] == "改成 3s"


def test_strip_pending_section_normalizes_legacy_suggestion():
    """下游注入：已确认块里的建议归一为决策意见，不再把建议当未定方案往下传。"""
    legacy = _doc(
        "",
        "## 已确认事项\n\n"
        "- [x] 扣款接口超时时间取哪个值\n"
        "  - 建议：沿用代码现状 5s\n"
        "  - 影响：影响失败重试次数\n")

    out = StagePendingMixin.strip_pending_section(legacy)

    assert "已确认决策" in out
    assert "- 扣款接口超时时间取哪个值" in out
    assert "决策意见：沿用代码现状 5s" in out
    assert "建议：" not in out
    assert "影响：影响失败重试次数" in out


def test_strip_pending_section_keeps_ai_declared_conclusion():
    """AI 自行拟定的已确认结论（无子行）不受影响：不加决策意见行、不被改写。"""
    doc = _doc("", "## 已确认事项\n\n- [x] 本次不涉及前端变动\n")

    out = StagePendingMixin.strip_pending_section(doc)

    assert "- 本次不涉及前端变动" in out
    assert "决策意见：" not in out


def test_ledger_status_ignores_subline_entry_mentions():
    """台账状态解析只认主项行：决策意见里顺带提到别的条目 ID，不能把那条误标已确认。"""
    from forge.stage_ledger import parse_ledger_status

    content = (
        "# 跨系统交互契约台账\n\n"
        "## 待确认事项\n\n"
        "- [ ] [C-1] POST /pay 超时时间\n"
        "  - 建议：改成 5s\n\n"
        "## 已确认事项\n\n"
        "- [x] [C-2] POST /refund 幂等键\n"
        "  - 决策意见：按 [C-1] 的时间口径实现\n"
    )
    status = parse_ledger_status(content)

    assert status.get("C-2") == "confirmed"
    assert "C-1" not in status


# ---------------------------------------------------------------------------
# 重跑对齐：回填用决策意见
# ---------------------------------------------------------------------------
def test_reconcile_backfills_decision_instead_of_suggestion():
    """前序已确认但本轮未复述的条目回填时写决策意见，不复活「建议」。"""
    orch = make_orchestrator()

    async def _run():
        await _seed_and_confirm(orch, _doc(PENDING), "扣款接口超时时间取哪个值",
                                input_="改成 3s")
        fresh = "# 技术方案（支付系统）\n\n## 一、改动点\n\n重跑后的新正文。\n"
        return await orch.reconcile_prior_confirmed(fresh, REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    assert "- [x] 扣款接口超时时间取哪个值" in merged
    assert "  - 决策意见：改成 3s" in merged
    assert "- 建议：" not in merged


# ---------------------------------------------------------------------------
# 跨阶段：上游已确认决策，下游 / 后续阶段不得再次确认为待确认
# ---------------------------------------------------------------------------
def test_reconcile_upstream_auto_resolves_repeated_decision():
    """上游(research)已确认 SELF_POS 命名，下游(plan)又把同一决策列为 `- [ ]` 时，
    落库前自动勾除并归并到「已确认事项」标注继承，用户无需再次确认。

    依赖没有默认值：先显式声明 plan → research，才有「上游已确认决策」可继承。
    """
    orch = make_orchestrator()
    research_doc = (
        "# 调研（支付系统）\n\n## 一、结论\n\n略。\n\n"
        "## 已确认事项\n\n"
        "- [x] 自助POS设备类型命名\n"
        "  - 决策意见：采用 SELF_POS 作为设备类型命名\n"
    )
    orch.state.put("research", CB_PAY, research_doc, status="confirmed")
    plan_doc = (
        "# 规划（支付系统）\n\n## 一、方案\n\n略。\n\n"
        "## 待确认事项\n\n"
        "- [ ] 自助POS设备类型命名\n"
        "  - 建议：沿用调研结论 SELF_POS\n"
    )

    async def _run():
        await orch.forge_db.save_stage_override(REQ, "plan", {"needs": ["research"]})
        return await orch.reconcile_upstream_confirmed(plan_doc, REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    # 待确认区不再残留该 `- [ ]` 项
    assert "- [ ] 自助POS设备类型命名" not in merged
    # 已归并到已确认事项并标注继承
    assert "- [x] 自助POS设备类型命名" in merged
    assert "自动继承上游" in merged
    assert "SELF_POS" in merged


def test_get_upstream_confirmed_items_is_transitive():
    """design 的上游显式包含 research，应触达其已确认决策（推导 / 传递闭包两条路径皆可）。"""
    orch = make_orchestrator()
    orch.state.put("research", CB_PAY,
                   "# 调研\n\n## 已确认事项\n\n"
                   "- [x] 自助POS设备类型命名\n  - 决策意见：SELF_POS\n",
                   status="confirmed")
    async def _run():
        # 依赖只在显式声明里存在（初始都是独立节点）
        await orch.forge_db.save_stage_override(REQ, "design", {"needs": ["research"]})
        return await orch.get_upstream_confirmed_items(REQ, "design", CB_PAY)
    items = asyncio.run(_run())
    texts = [it["text"] for it in items]
    assert "自助POS设备类型命名" in texts
    src = [it for it in items if it["text"] == "自助POS设备类型命名"][0]
    assert src["stage"] == "research"


def test_reconcile_upstream_does_not_touch_unrelated_pending():
    """下游真正的新待确认项（与上游无关）不得被误伤、仍保留为 `- [ ]`。"""
    orch = make_orchestrator()
    orch.state.put("research", CB_PAY,
                   "# 调研\n\n## 已确认事项\n\n"
                   "- [x] 自助POS设备类型命名\n  - 决策意见：SELF_POS\n",
                   status="confirmed")
    plan_doc = (
        "# 规划\n\n## 待确认事项\n\n"
        "- [ ] 全新的、与上游无关的决策项\n"
        "  - 建议：待定\n"
    )
    async def _run():
        await orch.forge_db.save_stage_override(REQ, "plan", {"needs": ["research"]})
        return await orch.reconcile_upstream_confirmed(plan_doc, REQ, "plan", CB_PAY)
    merged = asyncio.run(_run())
    assert "- [ ] 全新的、与上游无关的决策项" in merged
    assert "自动继承上游" not in merged


def test_format_upstream_confirmed_reference_blocks_reask():
    """上游已确认决策参考块须明确禁止下游再次确认，并携带决策结论。"""
    items = [{"stage": "research", "stageName": "调研", "text": "自助POS设备类型命名",
              "decision": "SELF_POS", "impact": ""}]
    block = StagePendingMixin._format_upstream_confirmed_reference(items)
    assert "调研" in block
    assert "SELF_POS" in block
    assert ("严禁" in block or "再次确认" in block)
    # 空列表返回空串（research 无上游时自然不注入）
    assert StagePendingMixin._format_upstream_confirmed_reference([]) == ""
