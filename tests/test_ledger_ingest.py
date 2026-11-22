"""跨系统交互契约台账（虚拟阶段 `interaction_ledger`）单元测试。

覆盖任务一（存储 / 入账 / 跨侧传导）与任务二（投影 / 门禁）的验收点：

  A. 一致归并 / 差异 conflict / 各自新增 —— 账本无丢条目
  B. A、B 并行确认 research（asyncio.gather）—— 账本无重复、无丢失
  C. confirm_interaction_entry 后 —— 对端系统 plan/build 标 stale，发起系统不受影响
  D. 台账修订后 —— review-scope 签名变化，对端已确认评审范围被重置
  E. 单代码库需求 —— 不产生台账记录，投影为空、门禁跳过
  F. 「契约修订：[C-xx]」待确认项 —— 确认时路由到台账条目
"""

import asyncio

import pytest

from forge.stage_gate import UpstreamPendingError
from forge.stage_ledger import (
    LEDGER_TABLE_HEADER,
    contract_missing,
    parse_ledger_rows,
    render_ledger_doc,
    render_ledger_projection,
)

from conftest import (
    CB_ORDER,
    CB_PAY,
    REQ,
    RESEARCH_ORDER,
    RESEARCH_PAY,
    SECTION_CONTRACT_TAIL,
    make_orchestrator,
    seed_downstream,
    stale_of,
)


def _ifaces(entries):
    return {e["iface"] for e in entries}


# ---------------------------------------------------------------------------
# A. 归并：一致 / 冲突 / 各自新增
# ---------------------------------------------------------------------------
async def test_ingest_merges_consistent_flags_conflict_and_adds(seeded):
    orch = seeded
    first = await orch.sync_ledger_from_research(REQ, CB_ORDER)
    # 订单系统的 4 行里 3 行是它的出向调用（deduct / cancel / refund）；order.paid 的方向
    # 是支付系统 → 订单系统，属于「对端调我」——P1 起由支付侧申报，本侧只留候选线索。
    assert first["added"] == 3 and first["conflict"] == 0

    second = await orch.sync_ledger_from_research(REQ, CB_PAY)
    entries = await orch.get_ledger_entries(REQ)
    by_iface = {e["iface"]: e for e in entries}

    # 四条正式契约：各自申报的出向调用（订单 3 条 + 支付 1 条）。
    # 两侧都写同一交互时按方向归并成一条，不会变成「A→B、B→A」两份。
    assert _ifaces(entries) == {
        "POST /api/pay/deduct", "topic: order.paid",
        "POST /api/pay/cancel", "POST /api/pay/refund",
    }
    # 一致归并：两侧描述相同，且两侧代码都能佐证（order-core / pay-core 各在其仓库存在）
    # → 自动确认，不误判争议
    assert by_iface["POST /api/pay/deduct"]["status"] == "confirmed"
    assert by_iface["POST /api/pay/deduct"]["version"] == 1
    assert (by_iface["POST /api/pay/deduct"]["evidence_sides"].keys()
            == {CB_ORDER, CB_PAY})
    # 差异 → 争议：detail 保留双方描述，版本 +1
    conflict = by_iface["topic: order.paid"]
    assert conflict["status"] == "conflict"
    assert conflict["version"] == 2
    assert "|||" in conflict["detail"]
    assert "未携带 tradeNo" in conflict["detail"]
    # cancel 这一行在「契约要点」里同时给了订单侧（PayClient）与支付侧（PayCancelController）
    # 的真实路径，两侧仓库都命中 → 满足「双方代码佐证」，自动确认（与“谁做的调研”无关）
    assert by_iface["POST /api/pay/cancel"]["status"] == "confirmed"
    assert (by_iface["POST /api/pay/cancel"]["evidence_sides"].keys()
            == {CB_ORDER, CB_PAY})
    # refund 只给了订单侧路径、支付侧没申报 → 单侧证据，停在待确认（不承认单侧自证），
    # 缺口写得出来：缺的是「支付系统侧代码依据」。
    assert by_iface["POST /api/pay/refund"]["status"] == "draft"
    missing = contract_missing(by_iface["POST /api/pay/refund"])
    assert any("支付系统" in m and "代码依据" in m for m in missing)
    assert second["added"] == 1 and second["conflict"] == 1

    # ID 规则：自增唯一键 C-N（依赖/链路关系由 flow + caller/callee 表达，不编码进 ID）
    ids = [e["id"] for e in entries]
    assert len(ids) == len(set(ids)) == 4
    assert all(eid.startswith("C-") and eid[2:].isdigit() for eid in ids)


async def test_ingest_is_idempotent(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    state1 = await orch.get_ledger_state(REQ)
    again = await orch.sync_ledger_from_research(REQ, CB_ORDER)
    assert again["skipped"] == "unchanged"
    state2 = await orch.get_ledger_state(REQ)
    assert state1["revision"] == state2["revision"]
    # 水位线不变、条目数不变（3 条出向契约；order.paid 是入向候选，不计入 entries）
    assert len(state1["entries"]) == len(state2["entries"]) == 3


async def test_removed_entry_reingest_keeps_unique_ids():
    """自增唯一键 C-N：条目被删后重新入账会以**新序号**回来（自增不回收），
    但存活条目 ID 恒唯一、不撞；契约内容不变则重新出现（靠内容而非 ID 对齐）。"""
    orch = make_orchestrator()
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    state = await orch.get_ledger_state(REQ)
    removed = next(e for e in state["entries"] if e["iface"] == "POST /api/pay/cancel")
    # 人为删掉一条（模拟历史数据修正）
    state["entries"] = [e for e in state["entries"] if e["id"] != removed["id"]]
    await orch._save_ledger_state(REQ, state)
    # 内容微调触发重解析（水位线变了才会重新入账）
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER + "\n（复核无变化）", status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entries = await orch.get_ledger_entries(REQ)
    ids = [e["id"] for e in entries]
    # 存活条目 ID 唯一且均为合法 C-N
    assert len(ids) == len(set(ids))
    assert all(eid.startswith("C-") and eid[2:].isdigit() for eid in ids)
    # 被删条目重新入账 → 契约内容重新出现（自增不回收 → ID 变新）
    assert "POST /api/pay/cancel" in _ifaces(entries)
    assert next(e for e in entries
                if e["iface"] == "POST /api/pay/cancel")["id"] != removed["id"]
    # 对端入账不会把入向线索顶成契约：order.paid 由支付侧申报，本侧那条只作佐证。
    orch.state.put("research", CB_PAY, RESEARCH_PAY, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    paid = [e for e in await orch.get_ledger_entries(REQ)
            if e["iface"] == "topic: order.paid"]
    assert len(paid) == 1


async def test_reingest_fixes_stale_peer_when_direction_completes():
    """旧数据修复：方向残缺 + 对端错配的存量条目（如「三方直调」曾被兜底错配），
    重新归并时方向补全的同一批次里，peer/peer_id/systems 一并以新解析的被调方为准纠正——
    否则错误的「对端系统」会一直残留并污染影响文案（「对端系统「X」的 Plan 须按此契约实现」）。"""
    orch = make_orchestrator()
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    state = await orch.get_ledger_state(REQ)
    # 模拟旧数据：方向 id 双缺 + 对端被错配成「订单系统」（真方向是 订单系统 → 支付系统）
    ent = next(e for e in state["entries"] if e["iface"] == "POST /api/pay/deduct")
    ent.update({"caller_id": "", "callee_id": "",
                "peer": "订单系统", "peer_id": "requirement_codebases:order-x"})
    await orch._save_ledger_state(REQ, state)

    # research 内容微调触发重解析（方向声明本就完整）
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER + "\n（复核无变化）", status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    fixed = next(e for e in await orch.get_ledger_entries(REQ)
                 if e["iface"] == "POST /api/pay/deduct")
    # 方向补全
    assert fixed["caller_id"] and fixed["callee_id"]
    # 错配对端被纠正为被调方（支付系统），peer_id 与 callee_id 一致
    assert fixed["peer"] == "支付系统"
    assert fixed["peer_id"] == fixed["callee_id"]


# ---------------------------------------------------------------------------
# B. 并行确认：无重复、无丢失
# ---------------------------------------------------------------------------
async def test_parallel_ingest_no_duplicate_no_loss(orch):
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    orch.state.put("research", CB_PAY, RESEARCH_PAY, status="confirmed")
    await asyncio.gather(
        orch.sync_ledger_from_research(REQ, CB_ORDER),
        orch.sync_ledger_from_research(REQ, CB_PAY),
    )
    entries = await orch.get_ledger_entries(REQ)
    ids = [e["id"] for e in entries]
    assert len(ids) == len(set(ids)) == 4          # 无重复
    assert len(_ifaces(entries)) == 4              # 无丢失
    state = await orch.get_ledger_state(REQ)
    assert set(state["sources"]) == {CB_ORDER, CB_PAY}   # 两系统水位线都在
    # 两侧共有的 deduct 收敛为一条（不是 A→B、B→A 各一条）
    deduct = [e for e in entries if e["iface"] == "POST /api/pay/deduct"]
    assert len(deduct) == 1


# ---------------------------------------------------------------------------
# C. 跨侧 stale 传导：只打对端，不打发起系统，不打 research
# ---------------------------------------------------------------------------
async def test_confirm_entry_marks_peer_stale_only():
    orch = make_orchestrator()
    seed_downstream(orch)
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entry = (await orch.get_ledger_entries(REQ))[0]

    res = await orch.confirm_interaction_entry(
        REQ, entry["id"], resolution="入参 orderNo/amount，超时 5s，失败需冲正",
        codebase_id=CB_ORDER)

    assert res["status"] == "confirmed"
    assert res["version"] == 2 and res["version_changed"] is True
    # 对端（支付系统）自 plan 起被标 stale
    assert stale_of(orch, "plan", CB_PAY) is True
    assert stale_of(orch, "build", CB_PAY) is True
    # 发起系统（订单系统）不受影响
    assert stale_of(orch, "plan", CB_ORDER) is False
    assert stale_of(orch, "build", CB_ORDER) is False
    # research 是台账来源，不在传导范围内（stale_from_stage=plan）
    assert stale_of(orch, "research", CB_PAY) is False


async def test_confirm_entry_without_resolution_keeps_version():
    """纯确认（未改契约）不涨版本：不制造无意义的「修订」与对端 stale。"""
    orch = make_orchestrator()
    seed_downstream(orch)
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entry = (await orch.get_ledger_entries(REQ))[0]
    res = await orch.confirm_interaction_entry(REQ, entry["id"], codebase_id=CB_ORDER)
    assert res["version"] == 1 and res["version_changed"] is False
    assert stale_of(orch, "plan", CB_PAY) is False
    assert res["status"] == "confirmed"


# ---------------------------------------------------------------------------
# D. 台账修订 → 评审范围签名失效 → 对端评审范围被重置
# ---------------------------------------------------------------------------
COLLECTEDS = [{
    "ok": True, "repo": "/tmp/pay", "repo_name": "支付系统",
    "branch": "main", "since": "2026-01-01", "until": "2026-10-01",
    "keywords": ["支付", "扣款"], "total_commits": 5, "matched_commits": 3,
    "excluded_commits": 2, "commit_count": 3, "file_count": 2,
    "insertions": 30, "deletions": 4,
}]


async def test_ledger_revision_resets_peer_review_scope(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)

    # 1) 首次解析：全部未确认，并把确认状态持久化（模拟用户逐项确认）
    items, st = await orch.resolve_review_scope_items(REQ, COLLECTEDS, codebase_id=CB_PAY)
    assert items and all(not it["confirmed"] for it in items)
    st["items"] = {it["scope_key"]: {"confirmed_at": "2026-10-01T00:00:00",
                                     "confirmation": ""} for it in items}
    await orch.forge_db.save_review_scope_state(REQ, st, CB_PAY)

    # 2) 台账未修订时，已确认的评审范围保持不变
    items2, _ = await orch.resolve_review_scope_items(REQ, COLLECTEDS, codebase_id=CB_PAY)
    assert all(it["confirmed"] for it in items2)

    # 3) 对端系统修订契约（裁决）→ 签名变化
    entry = (await orch.get_ledger_entries(REQ))[0]
    sig_before = await orch.ledger_review_signature(REQ, CB_PAY)
    await orch.confirm_interaction_entry(
        REQ, entry["id"], resolution="改为 5s 超时并通过 MQ 异步回调",
        codebase_id=CB_ORDER)
    sig_after = await orch.ledger_review_signature(REQ, CB_PAY)
    assert sig_after and sig_after != sig_before

    # 4) 下次解析评审范围 → 签名不一致 → 旧确认全部作废
    items3, _ = await orch.resolve_review_scope_items(REQ, COLLECTEDS, codebase_id=CB_PAY)
    assert items3 and all(not it["confirmed"] for it in items3)


# ---------------------------------------------------------------------------
# E. 单库需求：全程零感知
# ---------------------------------------------------------------------------
async def test_single_codebase_is_noop(single_orch):
    orch = single_orch
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    res = await orch.sync_ledger_from_research(REQ, CB_ORDER)
    assert res["skipped"] == "single_system"
    assert await orch.get_ledger_state(REQ) == {}
    assert await orch.render_interaction_ledger(REQ, CB_ORDER, "plan") == ""
    assert (await orch.check_ledger_gate(REQ, "plan", CB_ORDER))["ok"] is True
    assert await orch.ledger_unclosed_items(REQ, CB_ORDER) == []


# ---------------------------------------------------------------------------
# F. 入账触发点：阶段确认
# ---------------------------------------------------------------------------
async def test_confirm_stage_triggers_ingest(orch):
    # 章节契约门禁现要求 research 含必备四章节，故样例补齐对照表 / 冲突识别
    compliant = RESEARCH_ORDER + SECTION_CONTRACT_TAIL
    orch.state.put("research", CB_ORDER, compliant, status="draft")
    await orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER)
    entries = await orch.get_ledger_entries(REQ)
    # 只有订单系统确认过：3 条出向契约（deduct / cancel / refund）；order.paid 是入向
    assert len(entries) == 3
    assert (await orch.get_ledger_state(REQ))["revision"] == 1


def test_entries_sorted_by_serial_number():
    """主表条目按 C-N **数字序**排列（C-1, C-2, …, C-10）——
    字典序会出现 C-1, C-10, C-2 的错序；无法解析序号的 ID 排最后。"""
    from forge.stage_ledger import _entry_serial_key

    entries = [{"id": "C-10"}, {"id": "C-2"}, {"id": "C-1"}, {"id": "C-LEGACY"}]
    ordered = sorted(entries, key=_entry_serial_key)
    assert [e["id"] for e in ordered] == ["C-1", "C-2", "C-10", "C-LEGACY"]


async def test_confirm_revision_can_repoint_callee_to_unbound_external():
    """修订契约时，若 resolution 写明指向未绑定的外部系统（如「冶商三方」），
    对端应改写为该外部伪节点（callee_id 落到 ext:，方向仍完整），而非卡死在旧绑定系统。
    同时 systems/pair/peer 一并刷新，悬空判定与对端传导随之正确。"""
    orch = make_orchestrator()
    seed_downstream(orch)
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entry = (await orch.get_ledger_entries(REQ))[0]  # 默认对端为已绑定系统
    old_callee = entry["callee"]

    res = await orch.confirm_interaction_entry(
        REQ, entry["id"],
        resolution="方向：订单系统 → 冶商三方；字段：storeId；证据：x/OrderPosYeshangCardFacade.java",
        codebase_id=CB_ORDER)

    assert res["version_changed"] is True
    entries = await orch.get_ledger_entries(REQ)
    e = next(x for x in entries if x["id"] == entry["id"])
    assert e["callee"] == "冶商三方"
    assert e["callee_id"].startswith("ext:")          # 未绑定 → 悬空伪节点
    assert e["caller_id"] == CB_ORDER
    assert e["dangling"] is True                       # 对端未绑定 → 悬空
    assert CB_PAY not in (e.get("systems") or [])      # 旧对端已从 systems 摘除
    assert "冶商三方" not in old_callee                  # 前置：原对端确实不是外部系统
