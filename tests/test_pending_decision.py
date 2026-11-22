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


# ---------------------------------------------------------------------------
# 「需输入」否定式：不要求用户提供资料，确认按钮不得永久置灰
# ---------------------------------------------------------------------------
NEGATED_INPUT = (
    "- [ ] 订单主流程回归测试范围是否覆盖退款链路\n"
    "  - 需输入：无（按现状实现）\n"
)


def test_needs_input_negation_is_not_required():
    """`需输入：无（按现状实现）` = 不需要用户提供资料 → needs_input=False（前端不再必填）。"""
    items = StagePendingMixin.extract_pending_items(_doc(NEGATED_INPUT))
    assert len(items) == 1
    assert items[0]["needs_input"] is False
    # 原文保留，便于审阅时看到模型的说明
    assert items[0]["input_hint"] == "无（按现状实现）"


def test_negated_input_item_can_be_confirmed():
    """否定式「需输入」项可直接确认（不必填任何内容），确认后不再出现在待确认清单。"""
    orch = make_orchestrator()

    text = asyncio.run(_seed_and_confirm(
        orch, _doc(NEGATED_INPUT), "订单主流程回归测试范围是否覆盖退款链路"))

    assert "- [x] 订单主流程回归测试范围是否覆盖退款链路" in text
    remaining = StagePendingMixin.extract_pending_items(text)
    assert [it["text"] for it in remaining] == []


def test_real_input_hint_still_required():
    """真正需要资料的「需输入」（请提供…）仍为必填，不能被否定式判定误伤。"""
    items = StagePendingMixin.extract_pending_items(_doc(PENDING_NEEDS_INPUT))
    assert items[0]["needs_input"] is True


def test_input_required_variants():
    """`input_required` 判定表：否定式 → False，实质诉求 → True。"""
    from forge.stage_constants import input_required

    for hint in ("无", "无（按现状实现）", "无，按现状实现", "暂无", "无需额外资料",
                 "不需要", "不涉及", "（无）", "-", "n/a"):
        assert input_required(hint) is False, hint
    for hint in ("请提供标准字典对照表", "字段映射表（asset_code → 资产编码）",
                 "生产环境账号与密码", "无字段映射表需补充"):
        assert input_required(hint) is True, hint


# ---------------------------------------------------------------------------
# 重跑对齐：复述项以用户此前决策为准，不被本轮模型「建议」顶掉
# ---------------------------------------------------------------------------
def test_reconcile_relisted_item_keeps_prior_decision():
    """重跑把已确认项重新列为 `- [ ]` 时，迁入已确认区且结论仍是用户此前拍板的值，
    本轮模型新给的 `- 建议：` 不得覆盖它（重跑后决策结论丢失的根因）。"""
    orch = make_orchestrator()

    async def _run():
        await _seed_and_confirm(orch, _doc(PENDING), "扣款接口超时时间取哪个值",
                                input_="改成 3s")
        fresh = _doc(
            "- [ ] 扣款接口超时时间取哪个值\n"
            "  - 建议：沿用代码现状 5s\n"
            "  - 影响：影响失败重试次数\n"
        )
        return await orch.reconcile_prior_confirmed(fresh, REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    # 待确认区不再残留该项
    assert "- [ ] 扣款接口超时时间取哪个值" not in merged
    # 已确认区只留用户拍板的结论，模型的临时建议不得留下
    assert "- [x] 扣款接口超时时间取哪个值" in merged
    assert "  - 决策意见：改成 3s" in merged
    assert "沿用代码现状 5s" not in merged
    assert "- 建议：" not in merged
    # 影响行作为上下文保留
    assert "  - 影响：影响失败重试次数" in merged
    # 已确认清单里能读到该结论（下游注入依据）
    confirmed = StagePendingMixin.extract_confirmed_items(merged)
    assert [it["decision"] for it in confirmed] == ["改成 3s"]


# ---------------------------------------------------------------------------
# 重跑对齐：换问法重复提问（重复卡片）também要闭环
# ---------------------------------------------------------------------------
LONG_CONFIRMED = (
    "- [ ] 需求要求「梳理订单系统单主流程」，但未明确「单主流程」的具体业务边界"
    "（如是否包含POS、云图、周期购、自提等分支）。代码中存在多条并行流程。\n"
    "  - 建议：按订单类型梳理\n"
    "  - 影响：影响测试用例覆盖范围与流程梳理深度。\n"
)
DECISION = "所有的订单类型，包括不限于POS,云超、周期购、预订单、跨境购、自提、线上配送"
# 模型重跑后的「换问法」复述：问句缩短到 20 余字（char 相似度仅 0.27），建议里抄回决策结论
REWORDED_ASK = (
    "- [ ] 明确“单主流程”的具体业务边界与测试覆盖范围\n"
    "  - 建议：基于历史确认，回归测试应覆盖所有订单类型，包括但不限于 POS、云超、周期购、"
    "预订单、跨境购、自提、线上配送，确保状态机全链路验证。\n"
    "  - 需输入：无（按现状实现）\n"
)


def test_reconcile_drops_rereworded_repeat_ask():
    """已确认项被换问法重新提问、且「建议」原样复述原决策 → 直接摘除，不留第二张卡片。"""
    orch = make_orchestrator()

    async def _run():
        await _seed_and_confirm(orch, _doc(LONG_CONFIRMED),
                                "需求要求「梳理订单系统单主流程」，但未明确「单主流程」的具体业务边界"
                                "（如是否包含POS、云图、周期购、自提等分支）。代码中存在多条并行流程。",
                                input_=DECISION)
        return await orch.reconcile_prior_confirmed(_doc(REWORDED_ASK), REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    # 重复项不再出现在待确认
    assert "明确“单主流程”的具体业务边界与测试覆盖范围" not in merged
    # 也没被迁进已确认（否则已确认列表出现两张同义卡片 = 看起来重复确认）
    confirmed = StagePendingMixin.extract_confirmed_items(merged)
    assert len(confirmed) == 1
    assert confirmed[0]["decision"] == DECISION
    assert StagePendingMixin.extract_pending_items(merged) == []


def test_reconcile_keeps_new_question_that_quotes_decision():
    """以已确认决策为前提、但问的是**新问题** → 必须保留为待确认（双信号判据的误摘防护）。"""
    orch = make_orchestrator()

    async def _run():
        await _seed_and_confirm(orch, _doc(LONG_CONFIRMED),
                                "需求要求「梳理订单系统单主流程」，但未明确「单主流程」的具体业务边界"
                                "（如是否包含POS、云图、周期购、自提等分支）。代码中存在多条并行流程。",
                                input_=DECISION)
        fresh = _doc(
            "- [ ] 退款链路的通知时序是否需要补偿重试\n"
            f"  - 建议：{DECISION}，退款是否也按同一口径覆盖\n"
        )
        return await orch.reconcile_prior_confirmed(fresh, REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    assert "- [ ] 退款链路的通知时序是否需要补偿重试" in merged


def test_echo_helpers_thresholds():
    """判据单测：二元组覆盖 / 决策回声的边界行为。"""
    from forge.stage_constants import bigram_coverage, decision_echoed_in

    assert bigram_coverage("明确“单主流程”的具体业务边界与测试覆盖范围",
                           "需求要求“梳理订单系统单主流程”，但未明确“单主流程”的具体业务边界"
                           "（如是否包含POS、云图、周期购、自提等分支）") > 0.6
    assert bigram_coverage("退款链路的通知时序是否需要补偿重试",
                           "需求要求“梳理订单系统单主流程”，但未明确具体业务边界") < 0.3
    # 短决策不做判定（常被当成前提自然引用）
    assert decision_echoed_in("沿用代码现状 5s", "沿用代码现状 5s，退款是否同样处理") is False
    # 长决策被原样复述 → 命中
    assert decision_echoed_in(DECISION, f"建议：基于历史确认，{DECISION}，确保全链路验证") is True


def test_reconcile_upstream_echoes_decision_with_new_wording():
    """下游换问法复述上游决策（文本匹配认不出）→ 同样自动继承，无需再次确认。"""
    orch = make_orchestrator()
    research_doc = (
        "# 调研（支付系统）\n\n## 一、结论\n\n略。\n\n"
        "## 已确认事项\n\n"
        "- [x] 需求要求梳理订单系统单主流程，但未明确单主流程的具体业务边界"
        "（如是否包含POS、云图、周期购、自提等分支）\n"
        f"  - 决策意见：{DECISION}\n"
    )
    orch.state.put("research", CB_PAY, research_doc, status="confirmed")
    plan_doc = _doc(REWORDED_ASK)

    async def _run():
        await orch.forge_db.save_stage_override(REQ, "plan", {"needs": ["research"]})
        return await orch.reconcile_upstream_confirmed(plan_doc, REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    assert "- [ ] 明确“单主流程”的具体业务边界与测试覆盖范围" not in merged
    assert "自动继承上游" in merged
    assert DECISION in merged


# ---------------------------------------------------------------------------
# 强同题档：模型不复述决策、只换个措辞把同一问题再问一遍，也必须摘除
# ---------------------------------------------------------------------------
# 真实数据（requirements:c75f434c / research 第二次重跑）：模型这次没在「建议」里抄决策，
# 只把 87 字的问句改写成 44 字再问一次 → 旧的双信号判据（决策回声为 False）漏判，
# 用户看到「已确认过的又被问一遍」。
REWORDED_NO_ECHO = (
    "- [ ] 需明确回归测试“单主流程”的具体业务边界（如是否包含POS、云图、周期购、自提等并行分支）\n"
    "  - 建议：选取一条标准主线（如线上普通订单）作为核心回归基线，其余分支作为扩展用例；"
    "或输出全分支覆盖矩阵。\n"
    "  - 影响：决定测试用例的映射范围与工作量。\n"
    "  - 需输入：产品/测试负责人确认的主流程业务线优先级。\n"
)


def test_reconcile_drops_strongly_same_question_without_decision_echo():
    """强同题（覆盖 0.784）+ 建议未复述决策 → 仍判重复提问并摘除。"""
    orch = make_orchestrator()

    async def _run():
        await _seed_and_confirm(orch, _doc(LONG_CONFIRMED),
                                "需求要求「梳理订单系统单主流程」，但未明确「单主流程」的具体业务边界"
                                "（如是否包含POS、云图、周期购、自提等分支）。代码中存在多条并行流程。",
                                input_=DECISION)
        return await orch.reconcile_prior_confirmed(_doc(REWORDED_NO_ECHO), REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    assert "需明确回归测试" not in merged, "强同题的换问法重复项必须摘除"
    assert StagePendingMixin.extract_pending_items(merged) == []
    # 不得把重复项迁进已确认（否则已确认区出现两张同义卡）
    assert len(StagePendingMixin.extract_confirmed_items(merged)) == 1


def test_strong_question_guard_short_pair_sharing_prefix():
    """短问句共享前缀覆盖率虚高（0.778）→ 长度门槛拦住，那是**新问题**不是重复。"""
    from forge.stage_constants import same_question_strong, bigram_coverage

    new_q = "退款接口是否需要重试"
    confirmed_q = "退款接口是否需要对接冶商平台退款接口"
    assert bigram_coverage(new_q, confirmed_q) > 0.7   # 覆盖率不可信
    assert same_question_strong(new_q, confirmed_q) is False  # 但强档必须拒收


def test_strong_question_guard_keeps_premise_plus_new_ask():
    """以已确认决策为前提追问新主题（覆盖 0.462）→ 不得误摘。"""
    from forge.stage_constants import same_question_strong

    assert same_question_strong(
        "单主流程是否包含退款售后链路",
        "需求要求梳理订单系统单主流程，但未明确单主流程的具体业务边界"
        "（如是否包含POS、云图、周期购、自提等分支）。代码中存在多条并行流程。") is False


def test_medium_band_still_requires_decision_echo():
    """中档（0.5~0.7）没有决策回声时不摘除——这一档靠回声区分「复述」与「新问题」。"""
    from forge.pending.pending_confirm import _echo_repeat_hit

    # 中等相似、建议里也没抄决策 → 不摘
    assert _echo_repeat_hit(
        "单主流程覆盖哪些订单类型与分支",
        "单主流程覆盖哪些订单类型与分支\n  - 建议：按订单类型逐条梳理",
        [("需求要求梳理订单系统单主流程，但未明确单主流程的具体业务边界"
          "（如是否包含POS、云图、周期购、自提等分支）", DECISION)]) == ""


# ---------------------------------------------------------------------------
# 章节整洁：确认迁走后不留空壳「待确认事项」
# ---------------------------------------------------------------------------
def test_confirm_last_item_drops_empty_pending_section():
    """唯一一条待确认项被确认迁走后，「## 待确认事项」空壳章节整段清掉。

    回归（真实截图）：confirm_pending_item 直接 `_persist`、不经 save_draft，
    因此不会跑 separate_confirmed。迁移走最后一条后章节只剩标题，库里就永久留下一个
    只有标题没有内容的「待确认事项」；前端按章节性质分组后渲染成
    「待确认事项 → 已确认（1 项）」，标题与内容自相矛盾。
    """
    orch = make_orchestrator()

    text = asyncio.run(_seed_and_confirm(orch, _doc(PENDING), "扣款接口超时时间取哪个值"))

    assert "## 待确认事项" not in text
    assert "## 已确认事项" in text
    assert "- [x] 扣款接口超时时间取哪个值" in text


def test_confirm_one_of_many_keeps_pending_section():
    """还有其它未确认项时，「## 待确认事项」章节必须保留（不能一刀切删掉）。"""
    orch = make_orchestrator()
    doc = _doc(PENDING + "\n- [ ] 第二个待定问题\n  - 建议：B\n")

    text = asyncio.run(_seed_and_confirm(orch, doc, "扣款接口超时时间取哪个值"))

    assert "## 待确认事项" in text
    assert "- [ ] 第二个待定问题" in text
    assert "## 已确认事项" in text
    assert "- [x] 扣款接口超时时间取哪个值" in text
