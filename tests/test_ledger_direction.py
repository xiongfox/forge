"""跨系统契约：调用方向与代码依据（两个线上问题回归）。

问题 1（方向反了）：条目原先把「谁产出的这份调研」当调用方，渲染成 `产出方 → 对端`。
  支付系统调研「订单系统调用我的 /api/pay/deduct」时被写成 `支付系统 → 订单系统`，
  下游 Plan / Design 照着施工就会把调用方实现成服务端。
  现在方向只认契约里声明的 `方向：调用方 → 被调方`，判不出就标「待标注」，绝不猜。

问题 2（建议无据）：台账条目的「建议」是系统模板生成的，契约字段可能是模型凭需求文档推测的。
  现在契约要点必须带 `证据：<相对路径>:<类名/方法>`（或 DTO / 接口类名），
  缺依据的条目在 research 确认与条目确认两处都会被拦。
"""

import pytest

from forge.stage_ledger import (
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
    direction_complete,
    has_code_evidence,
    inspect_research_interaction,
    merge_entries,
    parse_code_evidence,
    parse_declared_direction,
    render_ledger_projection,
    render_ledger_table,
)

from conftest import CB_ORDER, CB_PAY, REQ

BINDINGS = [
    {"id": CB_ORDER, "name": "订单系统"},
    {"id": CB_PAY, "name": "支付系统"},
]


# ---------------------------------------------------------------------------
# 方向解析
# ---------------------------------------------------------------------------
def test_direction_forward_arrow():
    d = parse_declared_direction("字段：orderNo；方向：订单系统 → 支付系统；时机：下单后",
                                 BINDINGS[1], BINDINGS)
    assert (d["caller"], d["caller_id"]) == ("订单系统", CB_ORDER)
    assert (d["callee"], d["callee_id"]) == ("支付系统", CB_PAY)


def test_direction_backward_arrow_means_reverse():
    """`A ← B` 等价于 `B → A`（B 调 A），不能按书写顺序取调用方。"""
    d = parse_declared_direction("方向：支付系统 ← 订单系统", BINDINGS[1], BINDINGS)
    assert d["caller"] == "订单系统" and d["callee"] == "支付系统"


def test_direction_caller_callee_labels():
    d = parse_declared_direction("调用方：订单系统；被调方：支付系统", BINDINGS[0], BINDINGS)
    assert d["caller_id"] == CB_ORDER and d["callee_id"] == CB_PAY


def test_direction_self_alias_resolves_to_source():
    """`本系统` / `我方` 指该条目的产出系统，不能当未知名字丢掉。"""
    d = parse_declared_direction("方向：本系统 → 订单系统", BINDINGS[1], BINDINGS)
    assert d["caller_id"] == CB_PAY and d["callee_id"] == CB_ORDER


def test_direction_missing_is_unknown_not_guessed():
    """没有 `方向：` 时不猜（此前用产出方兜底，正是方向反了的根源）。"""
    d = parse_declared_direction("字段：orderNo/amount，超时 3s", BINDINGS[1], BINDINGS)
    assert d == {"caller": "", "caller_id": "", "callee": "", "callee_id": ""}
    assert not direction_complete(d)


# ---------------------------------------------------------------------------
# 入账：被调方视角不得写成「本系统 → 对端」
# ---------------------------------------------------------------------------
PAY_INBOUND = """
# 需求调研报告

## 一、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 订单系统 | 字段：orderNo/amount（PayDeductReq）；方向：订单系统 → 支付系统；时机：下单后扣款；证据：pay-core/src/main/java/com/x/pay/controller/PayDeductController.java |
"""


async def test_inbound_is_not_a_contract_but_keeps_real_direction(orch):
    """支付系统调研「订单调我」→ 不再由被调方单独申报成契约（出向契约方案 P1）。

    同一条交互只由调用方申报：对端（订单系统）没申报前，这条只作候选线索留痕；
    但方向必须仍记成 订单系统 → 支付系统——反方向在任何展示面都不得出现。
    """
    orch.state.put("research", CB_PAY, PAY_INBOUND, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    entries = await orch.get_ledger_entries(REQ)
    assert entries == []                        # 被调方不替调用方申报契约

    cands = (await orch.get_ledger_state(REQ))["candidates"]
    assert len(cands) == 1
    c = cands[0]
    assert (c["caller"], c["callee"]) == ("订单系统", "支付系统")
    assert c["direction"] == "inbound"          # 相对产出方（支付系统）是入向
    assert c["awaiting_peer"] is True           # 等对端（订单系统）申报
    assert "支付系统 → 订单系统" not in render_ledger_table(cands)


def test_table_marks_unknown_direction_explicitly():
    """方向缺失时表格标「待标注」，不能悄悄用产出方补上。"""
    entries = [{"id": "C-1", "iface": "POST /x", "peer": "订单系统", "source": "支付系统",
                "detail": "字段：orderNo", "status": STATUS_DRAFT, "version": 1}]
    assert "方向待标注" in render_ledger_table(entries)


# ---------------------------------------------------------------------------
# 投影：按本系统视角标注角色
# ---------------------------------------------------------------------------
def _entry(caller, caller_id, callee, callee_id, detail="字段：orderNo"):
    return {"id": "C-1", "iface": "POST /api/pay/deduct", "peer": "订单系统",
            "detail": detail, "status": STATUS_CONFIRMED, "version": 1,
            "systems": [CB_ORDER, CB_PAY],
            "caller": caller, "caller_id": caller_id,
            "callee": callee, "callee_id": callee_id}


def test_projection_labels_role_by_system():
    e = _entry("订单系统", CB_ORDER, "支付系统", CB_PAY)
    caller_txt = render_ledger_projection([e], CB_ORDER, "design")
    callee_txt = render_ledger_projection([e], CB_PAY, "design")
    assert "方向：订单系统 → 支付系统" in caller_txt
    assert "本系统为调用方" in caller_txt
    assert "本系统为被调方" in callee_txt
    assert "本系统为调用方" not in callee_txt


# ---------------------------------------------------------------------------
# 归并：方向矛盾 → 争议（比措辞差异更危险）
# ---------------------------------------------------------------------------
def test_direction_conflict_marks_dispute():
    prev = [{
        "id": "C-1", "iface": "POST /api/pay/deduct", "pair": [CB_ORDER, CB_PAY],
        "systems": [CB_ORDER, CB_PAY], "peer": "订单系统", "peer_id": CB_ORDER,
        "source": "支付系统", "source_id": CB_PAY,
        "detail": "字段：orderNo", "details": {"支付系统": "字段：orderNo"},
        "caller": "支付系统", "caller_id": CB_PAY,
        "callee": "订单系统", "callee_id": CB_ORDER,
        "status": STATUS_DRAFT, "version": 1,
    }]
    parsed = [{
        "id": "", "iface": "POST /api/pay/deduct", "pair": [CB_ORDER, CB_PAY],
        "systems": [CB_ORDER, CB_PAY], "peer": "支付系统", "peer_id": CB_PAY,
        "source": "订单系统", "source_id": CB_ORDER,
        "detail": "字段：orderNo", "details": {"订单系统": "字段：orderNo"},
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
        "status": STATUS_DRAFT, "version": 1,
    }]
    entries, changes, _ = merge_entries(prev, {}, parsed, 2)
    e = entries[0]
    assert e["status"] == STATUS_CONFLICT
    assert e["version"] == 2
    assert "方向相反" in (e.get("note") or "")
    assert changes["conflict"] == ["C-1"]


def test_direction_filled_when_one_side_unknown():
    """一侧没写方向、另一侧写了 → 补全，不算修订。"""
    prev = [{
        "id": "C-1", "iface": "POST /api/pay/deduct", "pair": [CB_ORDER, CB_PAY],
        "systems": [CB_ORDER, CB_PAY], "peer": "订单系统", "peer_id": CB_ORDER,
        "source": "支付系统", "source_id": CB_PAY,
        "detail": "字段：orderNo", "details": {"支付系统": "字段：orderNo"},
        "status": STATUS_DRAFT, "version": 1,
    }]
    parsed = [{
        "id": "", "iface": "POST /api/pay/deduct", "pair": [CB_ORDER, CB_PAY],
        "systems": [CB_ORDER, CB_PAY], "peer": "支付系统", "peer_id": CB_PAY,
        "source": "订单系统", "source_id": CB_ORDER,
        "detail": "字段：orderNo", "details": {"订单系统": "字段：orderNo"},
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
        "status": STATUS_DRAFT, "version": 1,
    }]
    entries, changes, _ = merge_entries(prev, {}, parsed, 2)
    e = entries[0]
    assert e["caller_id"] == CB_ORDER and e["callee_id"] == CB_PAY
    assert e["version"] == 1 and not changes["conflict"]


# ---------------------------------------------------------------------------
# 代码依据
# ---------------------------------------------------------------------------
def test_evidence_from_explicit_segment():
    ev = parse_code_evidence(
        "字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/src/main/java/com/x/order/"
        "client/PayClient.java、pay-api/src/main/java/com/x/pay/dto/PayDeductReq.java")
    assert any("PayClient.java" in x for x in ev)
    assert any("PayDeductReq.java" in x for x in ev)
    # 路径已覆盖的类名不重复记
    assert len([x for x in ev if "PayClient" in x]) == 1


def test_evidence_from_dto_symbol_only():
    assert has_code_evidence("字段：orderNo（PayDeductReq）；方向：订单系统 → 支付系统")
    assert not has_code_evidence("字段：orderNo/amount，超时 3s，失败需冲正")


# ---------------------------------------------------------------------------
# 体检：缺方向 / 缺依据 → 打回
# ---------------------------------------------------------------------------
NO_DIRECTION = """
## 一、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 订单系统 | 字段：orderNo/amount |
"""


def test_inspect_requires_direction_and_evidence():
    res = inspect_research_interaction(NO_DIRECTION, BINDINGS[1], BINDINGS,
                                       require_direction=True, require_evidence=True)
    assert res["ok"] is False
    assert res["entries"] == 1
    assert any("调用方向" in s for s in res["issues"])
    assert any("代码依据" in s for s in res["issues"])


def test_inspect_switches_off_by_default():
    """默认不额外校验（保持既有调用方行为），由 check_research_interaction_format 按配置开。"""
    res = inspect_research_interaction(NO_DIRECTION, BINDINGS[1], BINDINGS)
    assert res["ok"] is True


def test_inspect_passes_when_direction_and_evidence_present():
    res = inspect_research_interaction(PAY_INBOUND, BINDINGS[1], BINDINGS,
                                       require_direction=True, require_evidence=True)
    assert res["ok"] is True, res["issues"]
    assert res["direction_ok"] and res["evidence_ok"]


# ---------------------------------------------------------------------------
# 条目确认：缺依据 / 缺方向 → 拒绝（避免推测契约流到下游）
# ---------------------------------------------------------------------------
NO_EVIDENCE = """
## 一、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 订单系统 | 字段：orderNo/amount；方向：订单系统 → 支付系统 |
"""


def _order_view(text: str) -> str:
    """把「支付系统调研订单调我」的行改成「订单系统自己申报出向调用」的视角。

    P1 起，被调方不再替调用方申报契约（`view=inbound` 只进候选池），
    因此凡是要拿正式条目做断言的用例，都必须由调用方申报。
    """
    return text.replace("| 订单系统 |", "| 支付系统 |")


async def test_confirm_entry_rejects_missing_evidence(orch):
    orch.state.put("research", CB_ORDER, _order_view(NO_EVIDENCE), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    eid = (await orch.get_ledger_entries(REQ))[0]["id"]
    with pytest.raises(ValueError) as ei:
        await orch.confirm_interaction_entry(REQ, eid, codebase_id=CB_PAY)
    assert "代码依据" in str(ei.value)


async def test_confirm_entry_rejects_missing_direction(orch):
    text = NO_EVIDENCE.replace("；方向：订单系统 → 支付系统", "")
    orch.state.put("research", CB_ORDER, _order_view(text), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    eid = (await orch.get_ledger_entries(REQ))[0]["id"]
    with pytest.raises(ValueError) as ei:
        await orch.confirm_interaction_entry(
            REQ, eid, resolution="字段：orderNo/amount（PayDeductReq）；证据：pay-api/.../PayDeductReq.java",
            codebase_id=CB_PAY)
    assert "方向" in str(ei.value)


async def test_confirm_entry_accepts_fully_evidenced(orch):
    orch.state.put("research", CB_ORDER, _order_view(PAY_INBOUND), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    eid = (await orch.get_ledger_entries(REQ))[0]["id"]
    res = await orch.confirm_interaction_entry(REQ, eid, codebase_id=CB_PAY)
    assert res["status"] == STATUS_CONFIRMED


# ---------------------------------------------------------------------------
# 重建：历史僵尸条目（旧提示词产物）一次清掉，按当前 research 重新发号
# ---------------------------------------------------------------------------
async def test_rebuild_resets_entries_and_rederives_ids(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    old_ids = [e["id"] for e in await orch.get_ledger_entries(REQ)]
    # 订单系统 4 行里 3 行是它自己的出向调用（deduct / cancel / refund），order.paid 是入向
    # （支付系统 → 订单系统），P1 起由支付侧申报，故这里是 3 条。
    assert len(old_ids) == 3 and all(eid.startswith("C-") for eid in old_ids)

    # 人为制造「历史遗留」：把旧条目改成缺方向 / 缺依据、iface 解析错，并污染序号水位
    state = await orch.get_ledger_state(REQ)
    entries = state["entries"]
    entries[0]["iface"] = "OldService` → `OldDto`"
    entries[0].pop("caller", None)
    entries[0].pop("caller_id", None)
    entries[0].pop("evidence", None)
    state["next_serial"] = 100
    await orch._save_ledger_state(REQ, state)

    res = await orch.rebuild_interaction_ledger(REQ)
    new_entries = await orch.get_ledger_entries(REQ)
    # 两系统 research 全部重新入账，ID 由内容确定性重派生（旧垃圾条目不再残留）
    new_ids = [e["id"] for e in new_entries]
    # 两系统出向申报合计 4 条（deduct / cancel / refund / order.paid）：
    # 支付侧那两条 refry 入向行只作佐证，不再各算一份契约。
    assert len(new_ids) == 4 and len(set(new_ids)) == 4
    assert all(e["iface"] != "OldService` → `OldDto`" for e in new_entries)
    assert res["archived_len"] > 0                     # 旧文档归档，可追溯
    st = await orch.get_ledger_state(REQ)
    assert st["archived_content"]
