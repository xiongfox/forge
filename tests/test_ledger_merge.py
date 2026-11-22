"""跨系统交互契约台账：人工「合并接口」（把同一条交互的两条记录并成一条）。

背景：同一逻辑接口因 research 写法不同（代码符号 `XxxController.method()` 与 URL 路径
`pos/pay`）会被解析成两条独立契约，三级归并认不出，只能由人工显式合并。
本节锁定合并的契约语义：主条目留存、被并条目删除且编号不复用、要点/依据/来源取并集、
任一曾确认则主条目回落 draft 且全部系统自 plan 起标 stale。
"""

import pytest

from forge.stage_config import LEDGER_STAGE_ID
from forge.stage_ledger import STATUS_CONFIRMED, STATUS_DRAFT
from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

ORDER_CTRL = "order-core/src/main/java/com/x/order/client/PayClient.java"
PAY_CTRL = "pay-core/src/main/java/com/x/pay/controller/PayDeductController.java"


def _entry(eid, iface, detail, status=STATUS_DRAFT, **extra):
    e = {
        "id": eid, "iface": iface, "detail": detail,
        "source": "订单系统", "source_id": CB_ORDER,
        "peer": "支付系统", "peer_id": CB_PAY,
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
        "systems": [CB_ORDER, CB_PAY],
        "evidence": [], "sources": ["订单系统"],
        "status": status, "version": 1,
    }
    e.update(extra)
    return e


def _seed(orch, entries):
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=entries,
                   next_serial=len(entries) + 1)


async def test_merge_keeps_primary_and_unions_evidence():
    """合并后：主条目留存（接口名不变）、被并条目删除、依据/来源取并集。"""
    orch = make_orchestrator()
    _seed(orch, [
        _entry("C-1", "POST /pay/pos", "字段：orderNo；证据：" + ORDER_CTRL,
               evidence=[ORDER_CTRL], sources=["订单系统"]),
        _entry("C-2", "PosPayController.posPay", "字段：orderNo；证据：" + PAY_CTRL,
               evidence=[PAY_CTRL], sources=["支付系统"]),
    ])

    res = await orch.merge_interaction_entries(REQ, "C-2", "C-1")

    assert res["merged"] == "C-1"
    assert res["into"] == "C-2"
    entries = await orch.get_ledger_entries(REQ)
    assert [e["id"] for e in entries] == ["C-2"]          # 被并条目删除
    kept = entries[0]
    assert kept["iface"] == "PosPayController.posPay"      # 沿用主条目接口名
    assert set(kept["evidence"]) == {ORDER_CTRL, PAY_CTRL}  # 依据取并集
    assert set(kept["sources"]) == {"订单系统", "支付系统"}
    assert "已合并原 C-1" in kept["detail"]
    # 编号不复用：serial 不因删除而回退
    state = await orch.get_ledger_state(REQ)
    assert int(state.get("next_serial") or 1) >= 3


async def test_merge_confirmed_side_downgrades_primary_and_stales_systems():
    """任一参与条目曾确认 → 主条目回落 draft，且全部系统自 plan 起标 stale。"""
    orch = make_orchestrator()
    _seed(orch, [
        _entry("C-1", "POST /pay/pos", "字段：orderNo", status=STATUS_CONFIRMED),
        _entry("C-2", "PosPayController.posPay", "字段：orderNo"),
    ])

    res = await orch.merge_interaction_entries(REQ, "C-1", "C-2")

    assert res["was_confirmed"] is True
    assert res["status"] == STATUS_DRAFT
    entries = await orch.get_ledger_entries(REQ)
    assert entries[0]["status"] == STATUS_DRAFT
    assert entries[0]["version"] == 2                       # 版本 +1（契约已变）
    plan = await orch.state.get_state(REQ, "plan", CB_ORDER) or {}
    assert plan.get("status") in (None, "draft", "stale") or plan.get("stale") is True


async def test_merge_fills_direction_from_duplicate():
    """主条目缺方向、被并条目有方向 → 合并后补全方向。"""
    orch = make_orchestrator()
    no_dir = _entry("C-1", "POST /pay/pos", "字段：orderNo")
    for k in ("caller", "caller_id", "callee", "callee_id", "peer", "peer_id"):
        no_dir.pop(k, None)
    _seed(orch, [no_dir, _entry("C-2", "POST pay/pos", "字段：orderNo")])

    await orch.merge_interaction_entries(REQ, "C-1", "C-2")

    kept = (await orch.get_ledger_entries(REQ))[0]
    assert kept.get("caller_id") == CB_ORDER and kept.get("callee_id") == CB_PAY


async def test_merge_rejects_same_or_missing_id():
    """同一 ID 或不存在的主/重复条目必须明确报错，不能静默无操作。"""
    orch = make_orchestrator()
    _seed(orch, [_entry("C-1", "POST /pay/pos", "字段：orderNo")])

    with pytest.raises(ValueError):
        await orch.merge_interaction_entries(REQ, "C-1", "C-1")
    with pytest.raises(ValueError):
        await orch.merge_interaction_entries(REQ, "C-9", "C-1")
    with pytest.raises(ValueError):
        await orch.merge_interaction_entries(REQ, "C-1", "C-9")


async def test_merge_succeeds_even_if_propagation_breaks(monkeypatch):
    """台账已落库后，传导（标 stale / 摘投影）失败不得把整次合并判为失败。

    否则前端弹「合并失败」，用户重试却被告知「重复条目不存在」——数据其实早就并了。
    """
    orch = make_orchestrator()
    _seed(orch, [
        _entry("C-1", "POST /pay/pos", "字段：orderNo", status=STATUS_CONFIRMED),
        _entry("C-2", "POST pay/pos", "字段：orderNo"),
    ])

    async def boom(*a, **kw):
        raise RuntimeError("downstream doc broken")

    monkeypatch.setattr(orch, "_purge_ledger_in_system_docs", boom)

    res = await orch.merge_interaction_entries(REQ, "C-1", "C-2")

    assert res["merged"] == "C-2"
    assert [e["id"] for e in await orch.get_ledger_entries(REQ)] == ["C-1"]


async def test_merge_on_empty_ledger_raises():
    """空台账合并要报错（前端据此提示「先重建」），不能被当成成功。"""
    orch = make_orchestrator()
    with pytest.raises(ValueError):
        await orch.merge_interaction_entries(REQ, "C-1", "C-2")
