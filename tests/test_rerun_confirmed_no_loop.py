"""重跑（含带反馈重跑）不复发已确认事项的回归锁。

死循环根因（2026-12-19）：
  1) `get_own_confirmed_items` 只读文档「已确认事项」章节，忽略人工确认痕
     `human_confirmed_items`——模型重跑时把该章节删掉/改写，确认过的决策就丢了。
  2) 对齐的问句匹配（`match_decision_text` / `same_question_strong`）对短句换措辞
     复述认不出，已确认项换个问法又被列为 `- [ ]`，用户被迫再次确认。
两者叠加 → 确认 → 重跑 → 又待确认 → 再确认……死循环。

这里锁住：确认痕并入读取、文档章节丢失仍可回填、换措辞复述被摘除。
"""

import asyncio

from forge.stage_constants import bigram_coverage, _ECHO_QUESTION_VERY_HIGH

from conftest import CB_PAY, REQ, make_orchestrator


DOC = (
    "# 技术方案\n\n## 一、改动点\n\n略。\n\n## 待确认事项\n\n"
    "- [ ] 扣款接口超时时间取哪个值\n"
    "  - 建议：沿用代码现状 5s\n"
    "  - 影响：影响失败重试次数\n\n"
    "- [ ] 退款幂等键怎么生成\n"
    "  - 建议：用订单号+时间戳\n"
)


def _pending_texts(items):
    return [it["text"] for it in items]


# ---------------------------------------------------------------------------
# 缺陷 1：人工确认痕是权威来源，文档章节丢失也要带回
# ---------------------------------------------------------------------------
def test_get_own_confirmed_items_includes_human_trace_when_section_missing():
    """文档的「已确认事项」章节被删光后，人工确认痕仍须被读回。

    这是死循环的第一环：只读文档时，模型重跑删章节 = 用户白确认。
    """
    orch = make_orchestrator()

    async def _run():
        orch.state.put("plan", CB_PAY, DOC, status="draft")
        await orch.confirm_pending_item(
            REQ, "plan", "扣款接口超时时间取哪个值",
            confirmation_input="改成 3s", codebase_id=CB_PAY)
        # 模拟带反馈重跑：模型重写正文，彻底删掉「已确认事项」章节
        st = await orch.state.get_state(REQ, "plan", CB_PAY)
        st["draft_content"] = "# 技术方案 V2\n\n## 一、改动点\n\n模型重写，删掉了确认章节。\n"
        await orch.state._persist(REQ, "plan", st, CB_PAY)
        return await orch.get_own_confirmed_items(REQ, "plan", CB_PAY)

    items = asyncio.run(_run())
    assert any(it["text"] == "扣款接口超时时间取哪个值" for it in items), (
        "人工确认过的决策在文档确认章节丢失后必须仍能带回，否则重跑即死循环")


def test_reconcile_backfills_confirmed_from_human_trace():
    """确认痕里的条目即使新产出完全不复述，也要回填进「已确认事项」。"""
    orch = make_orchestrator()

    async def _run():
        orch.state.put("plan", CB_PAY, DOC, status="draft")
        await orch.confirm_pending_item(
            REQ, "plan", "扣款接口超时时间取哪个值",
            confirmation_input="改成 3s", codebase_id=CB_PAY)
        # 清空文档里的确认章节，只留痕
        st = await orch.state.get_state(REQ, "plan", CB_PAY)
        st["draft_content"] = "# 技术方案 V2\n\n## 一、改动点\n\n新正文，无确认章节。\n"
        await orch.state._persist(REQ, "plan", st, CB_PAY)
        fresh = "# 技术方案 V3\n\n## 一、改动点\n\n再次重跑的新正文。\n"
        return await orch.reconcile_prior_confirmed(fresh, REQ, "plan", CB_PAY)

    merged = asyncio.run(_run())
    assert "- [x] 扣款接口超时时间取哪个值" in merged


# ---------------------------------------------------------------------------
# 缺陷 2：短句换措辞复述已确认决策，须摘除（极高覆盖档）
# ---------------------------------------------------------------------------
def test_very_high_coverage_detects_reworded_short_question():
    """短句（<20字）词序重排、覆盖 ≥0.85 → 判为同一事项，不看长度/决策回声。"""
    a = "接口超时时间取哪个值, 扣款相关的"
    b = "扣款接口超时时间取哪个值"
    assert bigram_coverage(a, b) >= _ECHO_QUESTION_VERY_HIGH
    from forge.pending.pending_confirm import _echo_repeat_hit
    # 决策只有 4 字（够不着中档 12 字门槛），仍须靠极高覆盖档命中
    assert _echo_repeat_hit(a, "建议：改成 3s", [(b, "改成 3s")]) == b


def test_very_high_coverage_does_not_merge_distinct_questions():
    """共享前缀但不同的两个问题（覆盖 0.78）不能被误摘。"""
    a = "退款接口是否需要重试"
    b = "退款接口是否需要对接银联"
    assert bigram_coverage(a, b) < _ECHO_QUESTION_VERY_HIGH
    from forge.pending.pending_confirm import _echo_repeat_hit
    assert _echo_repeat_hit(a, "", [(b, "沿用现状")]) == ""


# ---------------------------------------------------------------------------
# 端到端：两轮带反馈重跑，已确认项不再复发
# ---------------------------------------------------------------------------
def test_two_rounds_of_gate_fix_rerun_do_not_resurface_confirmed_item():
    """确认一项后连续两轮带反馈重跑，模型每轮都删确认章节并换措辞重列——
    已确认项都不该再出现在待确认清单，只剩真正未确认的那条。"""
    orch = make_orchestrator()

    async def _rerun(stage_label, wording):
        fresh = (
            f"# 技术方案 {stage_label}\n\n## 一、改动点\n\n重跑。\n\n## 待确认事项\n\n"
            f"- [ ] {wording}\n  - 建议：改成 3s\n\n"
            "- [ ] 退款幂等键怎么生成\n  - 建议：用订单号+时间戳\n"
        )
        merged, _ = await orch._apply_post_run_transforms(
            fresh, orch.get_stage("plan"), REQ, "plan", CB_PAY, "self", "m")
        await orch.state.save_draft(
            REQ, "plan", merged, codebase_id=CB_PAY, fix_mode="gate_fix")
        return await orch.get_own_pending(REQ, "plan", CB_PAY)

    async def _run():
        orch.state.put("plan", CB_PAY, DOC, status="draft")
        await orch.confirm_pending_item(
            REQ, "plan", "扣款接口超时时间取哪个值",
            confirmation_input="改成 3s", codebase_id=CB_PAY)
        r1 = await _rerun("V2", "接口超时时间取哪个值, 扣款相关的")
        r2 = await _rerun("V3", "扣款接口超时时间到底取哪个值呢")
        return r1, r2

    r1, r2 = asyncio.run(_run())
    assert _pending_texts(r1) == ["退款幂等键怎么生成"], _pending_texts(r1)
    assert _pending_texts(r2) == ["退款幂等键怎么生成"], _pending_texts(r2)
