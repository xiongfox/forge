"""出向契约方案 P1：视角判定 + 入向线索 + 方向优先归并。

要锁的四条不变量：
  1. 视角由**结构**判定（source 与方向两端的关系），方向不全 → 不判（旧行为）；
  2. 入向（对端调本系统）不单独成为契约，进候选池且永不自动转正；
     外部系统回调例外——外部没有产出者，只能本侧记录；
  3. 对端已申报同一方向时，入向描述并入该契约作佐证；说法不一致仍判争议
     （真实分歧不能因为「本侧是被调方」被吞掉）；
  4. 归并方向优先：同名接口两个方向并存时，不得把新条目并到反方向那条上。
"""

from conftest import CB_ORDER, CB_PAY, REQ, RESEARCH_ORDER, make_orchestrator

from forge.ledger import (
    VIEW_EXTERNAL_INBOUND,
    VIEW_INBOUND,
    VIEW_OUTBOUND,
    VIEW_UNKNOWN,
    awaiting_peer,
    entry_view,
    merge_entries,
)

EXTERNAL_INBOUND = """# 需求调研报告

## 一、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /notify/pay-result | 冶商平台 | 字段：orderNo/tradeNo；方向：冶商平台 → 订单系统；时机：支付结果回调；证据：order-core/src/main/java/com/x/order/controller/PayNotifyController.java |
"""

PAY_ECHO = """# 需求调研报告

## 一、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 订单系统 | 字段：orderNo/amount（PayDeductReq）；方向：订单系统 → 支付系统；时机：下单后扣款；证据：pay-core/src/main/java/com/x/pay/controller/PayDeductController.java |
"""

PAY_CONTRADICT = """# 需求调研报告

## 一、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 订单系统 | 字段：orderNo 即可（PayDeductReq），金额由支付侧按订单查询；方向：订单系统 → 支付系统；时机：下单后扣款；证据：pay-core/src/main/java/com/x/pay/controller/PayDeductController.java |
"""


# ---------------------------------------------------------------------------
# 1) 视角判定
# ---------------------------------------------------------------------------
def test_view_outbound_when_source_is_caller():
    e = {"source_id": CB_ORDER, "caller_id": CB_ORDER, "callee_id": CB_PAY}
    assert entry_view(e) == VIEW_OUTBOUND


def test_view_inbound_when_source_is_callee():
    e = {"source_id": CB_PAY, "caller_id": CB_ORDER, "callee_id": CB_PAY}
    assert entry_view(e) == VIEW_INBOUND


def test_view_external_inbound_when_caller_is_external():
    e = {"source_id": CB_ORDER, "caller_id": "ext:abc123", "callee_id": CB_ORDER}
    assert entry_view(e) == VIEW_EXTERNAL_INBOUND


def test_view_unknown_when_direction_incomplete():
    """方向不全（历史数据 / 链路中间跳）→ 不判视角，按旧行为处理。"""
    assert entry_view({"source_id": CB_ORDER, "callee_id": CB_PAY}) == VIEW_UNKNOWN
    assert entry_view({"source_id": "", "caller_id": CB_ORDER,
                       "callee_id": CB_PAY}) == VIEW_UNKNOWN


# ---------------------------------------------------------------------------
# 2) 入向线索：不进契约表，但可见、不会被自动转正
# ---------------------------------------------------------------------------
async def test_inbound_goes_to_candidates_and_never_promotes(orch):
    orch.state.put("research", CB_PAY, PAY_ECHO, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    assert await orch.get_ledger_entries(REQ) == []

    cands = (await orch.get_ledger_state(REQ))["candidates"]
    assert len(cands) == 1
    assert awaiting_peer(cands[0]) and cands[0]["view"] == VIEW_INBOUND

    # 再入账一次（触发候选池重算准入）：awaiting_peer 的线索不许被自动转正
    await orch.sync_ledger_from_research(REQ, CB_PAY, force=True)
    assert await orch.get_ledger_entries(REQ) == []
    assert awaiting_peer((await orch.get_ledger_state(REQ))["candidates"][0])


async def test_external_callback_still_enters_ledger(orch):
    """外部系统回调本系统：外部没有产出者，必须由本侧记录（不能按入向降级）。"""
    orch.state.put("research", CB_ORDER, EXTERNAL_INBOUND, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entries = await orch.get_ledger_entries(REQ)
    assert [e["iface"] for e in entries] == ["POST /notify/pay-result"]
    assert entry_view(entries[0]) == VIEW_EXTERNAL_INBOUND


# ---------------------------------------------------------------------------
# 3) 对端已申报：并入作佐证；说法不一致仍判争议
# ---------------------------------------------------------------------------
async def test_inbound_merges_into_peer_contract_as_corroboration(orch):
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    orch.state.put("research", CB_PAY, PAY_ECHO, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_PAY)

    entries = await orch.get_ledger_entries(REQ)
    deduct = [e for e in entries if e["iface"] == "POST /api/pay/deduct"]
    assert len(deduct) == 1                       # 同一交互只有一条契约
    assert set(deduct[0]["sources"]) == {"订单系统", "支付系统"}
    # 支付侧的入向描述作为佐证留在 details，不另立契约
    assert "支付系统" in (deduct[0]["details"] or {})
    # 候选池只剩「订单侧写了、支付侧还没申报」的 order.paid 线索
    cands = (await orch.get_ledger_state(REQ))["candidates"]
    assert [c["iface"] for c in cands] == ["topic: order.paid"]
    assert all(awaiting_peer(c) for c in cands)


async def test_inbound_disagreement_is_still_a_conflict(orch):
    """两侧对同一交互说法不同 → 仍是争议（人工裁决），不因「本侧是被调方」被吞。"""
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    orch.state.put("research", CB_PAY, PAY_CONTRADICT, status="confirmed")
    res = await orch.sync_ledger_from_research(REQ, CB_PAY)

    deduct = next(e for e in await orch.get_ledger_entries(REQ)
                  if e["iface"] == "POST /api/pay/deduct")
    assert deduct["status"] == "conflict"
    assert "|||" in deduct["detail"]
    assert deduct["version"] == 2
    # 争议要计入本次入账计数，不许「台账里有争议、同步结果说 0」
    assert res["conflict"] == 1

    # 重复入账（force）不重复记争议：版本不再涨，避免制造无意义的修订与对端 stale
    await orch.sync_ledger_from_research(REQ, CB_PAY, force=True)
    again = next(e for e in await orch.get_ledger_entries(REQ)
                 if e["iface"] == "POST /api/pay/deduct")
    assert again["status"] == "conflict" and again["version"] == 2


# ---------------------------------------------------------------------------
# 4) 归并：方向优先，不同方向的同名接口不互相吞掉
# ---------------------------------------------------------------------------
def test_merge_prefers_same_direction_over_reverse():
    """同名接口两个方向并存（ack / 回调）时，新条目必须并到同向那条。"""
    forward = {
        "id": "C-1", "iface": "topic: order.ack", "pair": [CB_ORDER, CB_PAY],
        "source": "订单系统", "source_id": CB_ORDER,
        "detail": "字段：orderNo", "details": {"订单系统": "字段：orderNo"},
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
        "status": "draft", "version": 1,
    }
    backward = {
        "id": "C-2", "iface": "topic: order.ack", "pair": [CB_ORDER, CB_PAY],
        "source": "支付系统", "source_id": CB_PAY,
        "detail": "字段：orderNo", "details": {"支付系统": "字段：orderNo"},
        "caller": "支付系统", "caller_id": CB_PAY,
        "callee": "订单系统", "callee_id": CB_ORDER,
        "status": "draft", "version": 1,
    }
    parsed = {
        "id": "", "iface": "topic: order.ack", "pair": [CB_ORDER, CB_PAY],
        "source": "支付系统", "source_id": CB_PAY,
        "detail": "字段：orderNo", "details": {"支付系统": "字段：orderNo"},
        "caller": "支付系统", "caller_id": CB_PAY,
        "callee": "订单系统", "callee_id": CB_ORDER,
        "status": "draft", "version": 1,
    }
    entries, _, _ = merge_entries([forward, backward], {}, [parsed], 3)
    assert len(entries) == 2                       # 没有新增第三条
    merged = next(e for e in entries if e["caller_id"] == CB_PAY)
    assert merged["id"] == "C-2" and merged["version"] == 1
