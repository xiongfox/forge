"""台账定稿时序：provisional（单侧说法）→ frozen（双侧齐备）。

为什么需要这套时序闸门（真实事故）：research 一次只注入一个系统的代码，先确认的那一侧
只能"替对端编"——C-1 `POST /pay/pos`、C-3 `POST /notify/yeshang` 在支付系统里根本不存在，
却因为 `evidence_sides` 只看"路径在两边代码里存不存在"而被自动确认。时序闸门回答的是
另一个问题：**对端到底有没有调研过并认这条交互**。

本文件锁住四条不变量：
  1. 还有系统没调研完 → phase=provisional，条目一律不自动闭环；
  2. provisional 期门禁拦的是「没调研完」（blocked_by=ledger_provisional），不是「条目未确认」；
  3. 最后一个系统确认 → 自动全量对账并落 frozen_at；
  4. 定稿动作幂等，且重判在定稿前拒绝执行。
"""

from conftest import (
    CB_ORDER, CB_PAY, REQ, RESEARCH_ORDER, RESEARCH_PAY, make_orchestrator,
)

from forge.stage_ledger import (
    PHASE_FROZEN,
    PHASE_PROVISIONAL,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
)


def _seed(orch, order="confirmed", pay="confirmed") -> None:
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status=order)
    if pay:
        orch.state.put("research", CB_PAY, RESEARCH_PAY, status=pay)


# ---------------------------------------------------------------------------
# 1. 阶段判定
# ---------------------------------------------------------------------------
async def test_phase_is_provisional_until_last_system_confirmed():
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    phase = await orch.ledger_phase(REQ)
    assert phase["phase"] == PHASE_PROVISIONAL
    assert [s["id"] for s in phase["pending_systems"]] == [CB_PAY]
    assert phase["pending_systems"][0]["name"] == "支付系统"
    assert phase["bound_systems"] == 2


async def test_phase_is_frozen_when_all_confirmed():
    orch = make_orchestrator()
    _seed(orch)
    phase = await orch.ledger_phase(REQ)
    assert phase["phase"] == PHASE_FROZEN
    assert phase["pending_systems"] == []


async def test_phase_frozen_for_single_system_requirement():
    """单库需求不该被时序闸门永远卡住（台账对它是零感知的）。"""
    orch = make_orchestrator(bindings=[
        {"id": CB_ORDER, "name": "订单系统", "git_url": "git@e.cn:order.git",
         "local_path": "/tmp/order"}])
    phase = await orch.ledger_phase(REQ)
    assert phase["phase"] == PHASE_FROZEN
    assert phase["reason"] == "single_system"


async def test_single_side_ingest_never_auto_confirms():
    """只有订单系统调研过时，即使两侧代码路径都存在也不许自动确认。"""
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entries = await orch.get_ledger_entries(REQ)
    assert entries and all(e["status"] == STATUS_DRAFT for e in entries)
    st = await orch.get_ledger_state(REQ)
    assert st["phase"] == PHASE_PROVISIONAL


# ---------------------------------------------------------------------------
# 2. 门禁：两类阻塞分得开
# ---------------------------------------------------------------------------
async def test_gate_reports_provisional_separately_from_unclosed_items():
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)

    gate = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate["ok"] is False
    assert gate["provisional"] is True
    assert [s["id"] for s in gate["pending_systems"]] == [CB_PAY]
    assert "支付系统" in gate["reason"] and "尚未完成" in gate["reason"]


async def test_gate_falls_back_to_entry_reason_once_frozen():
    """定稿后拦的就不再是「没调研完」，而是真正的条目未闭环（两类原因可分辨）。"""
    orch = make_orchestrator()
    _seed(orch)
    await orch.ingest_interaction_ledger(REQ)
    await orch.finalize_ledger_if_frozen(REQ)
    gate = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate["provisional"] is False
    # 夹具里两侧对 `topic: order.paid` 说法不同 → 争议条目仍需人工裁决，拦得合理
    assert gate["ok"] is False
    assert gate["items"]
    assert gate["reason"] == ""


async def test_gate_not_blocked_when_ledger_never_generated():
    """台账从未生成（或重置需求后被删除）：没有契约可守 → 不拦门禁，只回报未调研系统。

    「空台账」与「台账被清空」必须分开：前者没有任何单侧说法需要保护，拦下来就是让
    plan / design 顶着一个空台账无从运行；后者是用户主动作废契约，必须拦到重建为止。
    """
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    gate = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate["ok"] is True
    assert gate["cleared"] is False
    assert gate["provisional"] is True
    assert [s["id"] for s in gate["pending_systems"]] == [CB_PAY]
    # 单侧调研进来的条目如果进了候选池，候选按设计不拦门禁
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    st = await orch.get_ledger_state(REQ)
    if not (st.get("entries") or []):
        assert (await orch.check_ledger_gate(REQ, "plan", CB_ORDER))["ok"] is True


async def test_gate_ok_after_requirement_reset():
    """重置需求把台账记录整条删掉后，plan 门禁不能顶着一个「已重置」的空台账继续拦。"""
    orch = make_orchestrator()
    _seed(orch)
    await orch.ingest_interaction_ledger(REQ)
    await orch.finalize_ledger_if_frozen(REQ)
    await orch.reset_requirement_outputs(REQ)

    assert await orch.get_ledger_state(REQ) == {}
    gate = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate["ok"] is True
    assert gate["cleared"] is False
    assert gate["items"] == []


async def test_confirm_stage_raises_provisional_key():
    """确认下游阶段时，pending 里必须出现 ledger_provisional 这个独立键。"""
    from forge.stage_config import LEDGER_PROVISIONAL_KEY, LEDGER_STAGE_ID

    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    orch.state.put("plan", CB_ORDER,
                   "# 规划\n\n## 现状分析\n```mermaid\nflowchart LR\n A-->B\n```\n\n"
                   "## 需求规模评估\n判定为 Feature。\n",
                   status="draft")
    try:
        await orch.confirm_stage(REQ, "plan", by="human", codebase_id=CB_ORDER,
                                 allow_without_run=True)
    except Exception as e:                      # UpstreamPendingError
        pending = getattr(e, "pending", {})
    else:
        raise AssertionError("未定稿时 plan 不该被允许确认")
    assert LEDGER_PROVISIONAL_KEY in pending
    assert pending[LEDGER_PROVISIONAL_KEY]["systems"][0]["id"] == CB_PAY
    # 主因由优先级决定：provisional 压过 interaction_ledger
    from forge.api.confirm import _dominant_blocked_by
    assert _dominant_blocked_by(pending) == "ledger_provisional"


async def test_run_gate_blocks_with_same_reason():
    """运行门禁（不只是确认门禁）也走同一个判定：未定稿 → 拦住运行，文案指向未调研系统。

    `run_stage` 是长生成器，这里直接断言门禁返回值（运行流就是拿它产出
    `interaction_ledger_blocked` 事件的），避免为测一句话拉起整条 LLM 链路。
    """
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    gate = await orch.check_ledger_gate(REQ, "design", CB_ORDER)
    assert gate["ok"] is False and gate["provisional"] is True
    assert "支付系统" in gate["reason"]


# ---------------------------------------------------------------------------
# 3/4. 定稿：末个系统确认时全量对账 + 幂等
# ---------------------------------------------------------------------------
async def test_last_confirm_triggers_full_reconcile():
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    await orch._ingest_ledger_if_source(REQ, "research", CB_ORDER)
    st = await orch.get_ledger_state(REQ)
    assert st["phase"] == PHASE_PROVISIONAL
    assert not st.get("frozen_at")
    assert all(e["status"] == STATUS_DRAFT
               for e in await orch.get_ledger_entries(REQ))

    # 支付系统调研完成 → 触发一次全量对账，台账定稿
    orch.state.put("research", CB_PAY, RESEARCH_PAY, status="confirmed")
    await orch._ingest_ledger_if_source(REQ, "research", CB_PAY)

    st = await orch.get_ledger_state(REQ)
    assert st["phase"] == PHASE_FROZEN
    assert st["frozen_at"]
    assert st["pending_systems"] == []
    # 双侧齐备后，能自动闭环的条目（方向齐 + 双方代码佐证）随即变成已确认
    confirmed = [e for e in await orch.get_ledger_entries(REQ)
                 if e["status"] == STATUS_CONFIRMED]
    assert confirmed, "定稿后至少应有条目可自动闭环（否则台账永远无法交付下游）"


async def test_finalize_is_idempotent():
    orch = make_orchestrator()
    _seed(orch)
    await orch.ingest_interaction_ledger(REQ)
    first = await orch.finalize_ledger_if_frozen(REQ)
    assert first["frozen"] is True
    second = await orch.finalize_ledger_if_frozen(REQ)
    assert second.get("skipped") == "already_frozen"
    st = await orch.get_ledger_state(REQ)
    assert st["frozen_at"] == first["frozen_at"]


async def test_finalize_skips_while_provisional():
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    res = await orch.finalize_ledger_if_frozen(REQ)
    assert res.get("skipped") == PHASE_PROVISIONAL
    assert res["pending_systems"][0]["id"] == CB_PAY


async def test_rejudge_refused_before_freeze():
    """定稿前重判只会把所有单侧条目压成待确认，属于制造噪声，必须拒绝。"""
    orch = make_orchestrator()
    _seed(orch, order="confirmed", pay="draft")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    res = await orch.rejudge_interaction_ledger(REQ, dry_run=False)
    assert res.get("skipped") == PHASE_PROVISIONAL
    assert res["changed"] == []
    assert "尚未定稿" in res["note"]


async def test_recovered_freeze_clears_previous_frozen_at():
    """某系统重跑 research（回到 draft）→ 台账回退为未定稿，旧定稿时间必须清掉。"""
    orch = make_orchestrator()
    _seed(orch)
    await orch.ingest_interaction_ledger(REQ)
    await orch.finalize_ledger_if_frozen(REQ)
    assert (await orch.get_ledger_state(REQ))["frozen_at"]

    orch.state.put("research", CB_PAY, RESEARCH_PAY + "\n（复跑）", status="draft")
    await orch.sync_ledger_from_research(REQ, CB_ORDER, force=True)
    st = await orch.get_ledger_state(REQ)
    assert st["phase"] == PHASE_PROVISIONAL
    assert not st.get("frozen_at")
