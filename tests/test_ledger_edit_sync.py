"""跨系统契约台账：条目编辑 / 删除后的动态联动。

用户诉求原文：「对跨系统契约进行编辑修改后（内容修改，删除不正确的契约）之后，
需要动态更新，以免影响阶段确认环节」。

覆盖三块：
 1) 编辑单条契约（接口名 / 契约要点 / 方向）：版本 +1、下游 stale、文档重渲染、幂等；
 2) 删除 / 编辑后**精确**清理下游文档里的 `[C-x]` 引用（含缩进子行），不动其它条目；
 3) 已删除的契约不能「重新归并」时原样回归（墓碑），且重建台账仍是恢复逃生口；
 4) 确认环节不被作废契约卡住：待确认清单动态过滤 + 点确认时摘除僵尸项。
"""

import pytest

from forge.stage_ledger import (
    purge_ledger_entry_refs,
    strip_ledger_projection,
)

from conftest import (
    CB_ORDER,
    CB_PAY,
    REQ,
    RESEARCH_ORDER,
    RESEARCH_PAY,
    make_orchestrator,
    seed_downstream,
    stale_of,
)

DEDUCT = "POST /api/pay/deduct"
REFUND = "POST /api/pay/refund"

PLAN_WITH_REFS = """# 规划（支付）

## 待确认事项

- [ ] 契约修订：[{eid}] 该接口签名与代码不符
  - 建议：以代码为准
- [ ] 发布节奏：先灰度两批

## 已确认事项

- [x] 采用 [{eid}] 契约（旧结论）
"""


async def _seeded():
    """两套 research 已入账的台账（干净条目会自动确认）。"""
    orch = make_orchestrator()
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    orch.state.put("research", CB_PAY, RESEARCH_PAY, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    return orch


async def _entry(orch, iface):
    entries = await orch.get_ledger_entries(REQ)
    return next(e for e in entries if e.get("iface") == iface)


def _plan(orch, cb=CB_PAY):
    return orch.state.records[("plan", cb)]["draft_content"]


# ---------------------------------------------------------------------------
# 编辑：内容 / 版本 / 状态 / 传导
# ---------------------------------------------------------------------------
async def test_edit_entry_bumps_version_and_propagates_stale():
    orch = await _seeded()
    seed_downstream(orch)
    e = await _entry(orch, DEDUCT)
    assert e["status"] == "confirmed" and e["version"] == 1

    res = await orch.update_interaction_entry(
        REQ, e["id"],
        detail="字段：orderNo/amount（PayDeductReq）；时机：支付回调前扣款；"
               "证据：pay-api/src/main/java/com/x/pay/dto/PayDeductReq.java",
        codebase_id=CB_ORDER)

    assert res["changed"] is True
    assert res["version"] == 2                       # 契约变了 → 版本 +1
    assert res["status"] == "confirmed"              # 改完仍完整 → 沿用「完整即闭环」
    assert CB_PAY in res["stale_systems"]            # 对端要按新契约重跑
    assert stale_of(orch, "plan", CB_PAY)
    after = await _entry(orch, DEDUCT)
    assert "支付回调前扣款" in after["detail"]
    assert after["version"] == 2


async def test_edit_identical_content_is_idempotent():
    orch = await _seeded()
    e = await _entry(orch, DEDUCT)
    res = await orch.update_interaction_entry(REQ, e["id"], detail=e["detail"])
    assert res["changed"] is False
    assert res["version"] == 1
    assert (await _entry(orch, DEDUCT))["version"] == 1


async def test_edit_direction_moves_peer_and_stales_old_peer():
    """方向改错后再修正：旧对端也按旧契约做过事，同样要重跑。"""
    orch = await _seeded()
    seed_downstream(orch)
    e = await _entry(orch, "POST /api/pay/cancel")
    assert e["caller_id"] == CB_ORDER

    res = await orch.update_interaction_entry(
        REQ, e["id"], direction="支付系统 → 订单系统", codebase_id=CB_ORDER)

    assert res["changed"] is True and res["direction_changed"] is True
    assert res["version"] == 2
    after = await _entry(orch, "POST /api/pay/cancel")
    assert after["caller_id"] == CB_PAY and after["callee_id"] == CB_ORDER
    # 新对端（订单系统）与旧对端都属于 pair，二者都应被标脏过
    assert CB_ORDER in res["stale_systems"] or CB_PAY in res["stale_systems"]
    assert stale_of(orch, "plan", CB_ORDER) or stale_of(orch, "plan", CB_PAY)


async def test_edit_rejects_illegal_direction_and_inherits_evidence():
    orch = await _seeded()
    e = await _entry(orch, DEDUCT)
    with pytest.raises(ValueError, match="方向无法解析"):
        await orch.update_interaction_entry(REQ, e["id"], direction="没有箭头")
    with pytest.raises(ValueError, match="不存在条目"):
        await orch.update_interaction_entry(REQ, "C-404", detail="x；证据：a.java:B.c")
    assert (await _entry(orch, DEDUCT))["version"] == 1     # 失败不改数据

    # 改措辞不必重贴代码依据：自动继承原契约的证据锚点（改文字不改变字段出处）
    res = await orch.update_interaction_entry(
        REQ, e["id"], detail="字段：orderNo/amount；时机：支付回调前扣款")
    assert res["changed"] is True
    after = await _entry(orch, DEDUCT)
    assert "支付回调前扣款" in after["detail"]
    assert "pay-api/src/main/java/com/x/pay/dto/PayDeductReq.java" in after["detail"]


# ---------------------------------------------------------------------------
# 编辑 / 删除 → 下游文档精确清理
# ---------------------------------------------------------------------------
async def test_edit_removes_stale_projection_and_refs_but_keeps_others():
    orch = await _seeded()
    e = await _entry(orch, DEDUCT)
    other = await _entry(orch, "POST /api/pay/cancel")
    doc = ("# 规划（支付）\n\n"
           "# 跨系统交互契约台账（已确认，跨系统唯一事实源，直接采用）\n\n"
           f"- **[{e['id']}]** {e['iface']} — 方向：订单系统 → 支付系统 — 旧内容\n\n"
           "以上契约已与对端系统对齐，直接采用，不得自行偏离。\n\n"
           + PLAN_WITH_REFS.format(eid=e["id"])
           + f"- [ ] 契约修订：[{other['id']}] 另一条待核对\n  - 建议：核对\n")
    orch.state.put("plan", CB_PAY, doc, status="draft")

    res = await orch.update_interaction_entry(
        REQ, e["id"], detail="字段：orderNo/amount；证据：pay-api/src/main/java/com/x/pay/dto/PayDeductReq.java")
    assert res["purged_docs"] == 1

    out = _plan(orch)
    assert "跨系统交互契约台账（已确认" not in out        # 旧投影整块摘除（内容已不可信）
    assert f"[{e['id']}]" not in out                      # 该条目的引用/结论一并失效
    assert "发布节奏：先灰度两批" in out                    # 无关待确认项保留
    assert f"[{other['id']}]" in out                      # 其它条目的提议项保留


async def test_delete_draft_entry_clears_downstream_refs():
    """未确认条目也会被下游写成「契约修订：[C-x]」——删掉它必须清掉这个僵尸项。"""
    orch = await _seeded()
    # 造一条未确认（缺证据）的条目
    await orch.update_interaction_entry(
        REQ, (await _entry(orch, DEDUCT))["id"],
        detail="字段：orderNo（无依据描述）")
    draft = next(e for e in await orch.get_ledger_entries(REQ) if e["status"] != "confirmed")
    orch.state.put("plan", CB_PAY, PLAN_WITH_REFS.format(eid=draft["id"]), status="draft")

    res = await orch.remove_interaction_entry(REQ, draft["id"])
    assert res["was_confirmed"] is False
    assert res["purged_docs"] == 1
    out = _plan(orch)
    assert f"[{draft['id']}]" not in out
    assert "发布节奏：先灰度两批" in out


def test_purge_entry_refs_drops_whole_block_only_for_target():
    doc = ("## 待确认事项\n\n"
           "- [ ] 契约修订：[C-1] 甲\n  - 建议：改甲\n  - 代码依据：a.java\n"
           "- [ ] 契约修订：[C-2] 乙\n  - 建议：改乙\n"
           "- [ ] 无关决策\n\n"
           "## 已确认事项\n\n- [x] 采用 [C-1] 的结论\n")
    out = purge_ledger_entry_refs(doc, ["C-1"])
    assert "C-1" not in out
    assert "改甲" not in out and "a.java" not in out     # 子行不残留
    assert "C-2" in out and "改乙" in out
    assert "无关决策" in out


def test_strip_projection_stops_at_next_heading():
    doc = ("# 前言\n\n正文\n\n"
           "# 跨系统交互契约台账（已确认，跨系统唯一事实源，直接采用）\n\n"
           "- **[C-1]** x\n\n"                                  # 尾注被手工删掉
           "## 三、影响范围\n\n内容\n")
    out = strip_ledger_projection(doc)
    assert "跨系统交互契约台账" not in out
    assert "## 三、影响范围" in out and "内容" in out


# ---------------------------------------------------------------------------
# 墓碑：删掉的错误契约不该在重新归并时原样回归
# ---------------------------------------------------------------------------
async def test_deleted_entry_does_not_return_on_reingest():
    orch = await _seeded()
    e = await _entry(orch, REFUND)
    await orch.remove_interaction_entry(REQ, e["id"], allow_confirmed=True)

    res = await orch.ingest_interaction_ledger(REQ, force=True)
    assert res.get("suppressed") == 1
    assert not any(x["iface"] == REFUND for x in await orch.get_ledger_entries(REQ))


async def test_rebuild_clears_tombstones_as_escape_hatch():
    orch = await _seeded()
    e = await _entry(orch, REFUND)
    await orch.remove_interaction_entry(REQ, e["id"], allow_confirmed=True)
    await orch.rebuild_interaction_ledger(REQ)
    assert any(x["iface"] == REFUND for x in await orch.get_ledger_entries(REQ))


async def test_research_fix_after_delete_is_accepted():
    """research 修正过内容 → 指纹变了 → 照常入账（墓碑只挡「同一份被否定的内容」）。"""
    orch = await _seeded()
    e = await _entry(orch, REFUND)
    await orch.remove_interaction_entry(REQ, e["id"], allow_confirmed=True)
    # 修正必须落在申报方（订单系统）的 research 上：被调方不再替调用方申报契约。
    fixed = RESEARCH_ORDER.replace(
        "字段：tradeNo/amount（PayRefundReq）",
        "字段：tradeNo/amount/currency（PayRefundReq）")
    orch.state.put("research", CB_ORDER, fixed, status="confirmed")

    res = await orch.ingest_interaction_ledger(REQ, force=True)
    assert res.get("suppressed") == 0
    assert any(x["iface"] == REFUND for x in await orch.get_ledger_entries(REQ))


# ---------------------------------------------------------------------------
# 确认环节：作废契约不再卡住阶段
# ---------------------------------------------------------------------------
async def test_own_pending_filters_items_pointing_to_removed_entry():
    orch = await _seeded()
    orch.state.put("plan", CB_PAY, PLAN_WITH_REFS.format(eid="C-99"), status="draft")
    own = await orch.get_own_pending(REQ, "plan", CB_PAY)
    texts = [it["text"] for it in own]
    assert len(texts) == 1 and "发布节奏" in texts[0]


async def test_confirming_stale_ref_drops_it_instead_of_marking_done():
    orch = await _seeded()
    orch.state.put("plan", CB_PAY, PLAN_WITH_REFS.format(eid="C-99"), status="draft")
    res = await orch.confirm_pending_item(
        REQ, "plan", "契约修订：[C-99] 该接口签名与代码不符", codebase_id=CB_PAY)
    assert res["dropped"] is True
    assert res["dropped_stale_entry"] == "C-99"
    out = _plan(orch)
    assert "C-99" not in out
    assert "该接口签名与代码不符" not in out       # 作废提议不能落到「已确认事项」
    assert "发布节奏" in out


async def test_upstream_stale_ref_does_not_block_downstream_confirm():
    """上游（plan）文档里的僵尸提议项不该把下游（design）确认堵死——两处清单同口径。"""
    orch = await _seeded()
    orch.state.put("plan", CB_PAY, PLAN_WITH_REFS.format(eid="C-99"), status="draft")
    orch.state.put("design", CB_PAY, "# 设计（支付）\n\n内容\n", status="draft")
    pending = await orch.get_upstream_pending(REQ, "design", CB_PAY)
    assert "plan" not in pending
    assert all("C-99" not in it["text"] for it in pending.get("plan", {}).get("items", []))
