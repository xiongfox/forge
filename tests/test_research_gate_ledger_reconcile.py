"""research 格式门禁 × 台账 对账回归测试。

背景（bug）：research 门禁 `check_research_interaction_format` 只检查 research 产出 markdown
里每条交互是否显式写了 `方向：调用方 → 被调方`。但「方向」实际是在「跨系统契约台账」确认环节
才补齐的（条目确认时填入 caller→callee，写进台账，而非写回 research markdown）。于是「余额查询
（POS直调订单系统）」这类在 research 没写方向、但已在台账确认补齐的交互，会被门禁按 research
原文重判而误拦截，尽管台账已确认完毕。

修复：`inspect_research_interaction` 在判定方向 / 证据缺失时，与台账条目对账——若对应台账条目已
确认并解析出方向 / 证据（caller_id+callee_id / evidence），则视为已满足，不再拦截。

覆盖：
1) research 缺方向 + 无匹配台账 → 仍拦截（不弱化门禁原意）；
2) research 缺方向 + 对应台账条目已带方向 → 对账放行（修复点）；
3) 端到端 `check_research_interaction_format`（真实编排器 + 内存桩）对账放行；
4) 端到端：台账条目也未解析方向 → 仍拦截。
"""

import asyncio

import pytest

from forge.stage_ledger import (
    LEDGER_STAGE_ID,
    inspect_research_interaction,
)

from conftest import (
    BINDINGS,
    CB_ORDER,
    CB_PAY,
    REQ,
)

# research 产出：余额查询条目，契约要点**未写方向**（其余字段齐备、含证据）。
RESEARCH_NO_DIRECTION = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| balanceQuery | 订单系统 | 字段：cardNo/cardSecret（余额查询请求）；证据：pay-core/src/main/java/com/x/pay/controller/BalanceQueryController.java:1、order-core/src/main/java/com/x/order/dto/BalanceQueryReq.java:1 |

## 三、业务影响范围

影响订单域与支付域。
"""


def _ledger_entry(iface: str, source_id: str, peer_id: str,
                  caller_id: str, callee_id: str, evidence=None) -> dict:
    return {
        "id": "C-1",
        "iface": iface,
        "source_id": source_id,
        "peer_id": peer_id,
        "systems": [s for s in (source_id, peer_id) if s],
        "caller": BINDINGS[0]["name"] if caller_id == BINDINGS[0]["id"] else BINDINGS[1]["name"],
        "caller_id": caller_id,
        "callee": BINDINGS[1]["name"] if callee_id == BINDINGS[1]["id"] else BINDINGS[0]["name"],
        "callee_id": callee_id,
        "evidence": evidence or ["pay-core/src/main/java/com/x/pay/controller/BalanceQueryController.java"],
        "status": "confirmed",
    }


def test_no_direction_without_ledger_still_blocks(orch):
    """research 缺方向，且**没有**对应台账条目 → 门禁仍拦截（不弱化原意）。"""
    src = next(b for b in BINDINGS if b["id"] == CB_PAY)
    res = inspect_research_interaction(RESEARCH_NO_DIRECTION, src, BINDINGS,
                                      require_direction=True, require_evidence=False,
                                      ledger_entries=[])
    assert res["ok"] is False
    assert res["entries"] == 1
    assert any("未写明可用的调用方向" in s for s in res["issues"])
    assert "余额查询" in res["issues"][0] or "balanceQuery" in res["issues"][0]


def test_no_direction_reconciled_by_ledger(orch):
    """research 缺方向，但对应台账条目已确认并解析出方向 → 对账放行（修复点）。"""
    src = next(b for b in BINDINGS if b["id"] == CB_PAY)
    ledger = [_ledger_entry("balanceQuery", CB_PAY, CB_ORDER, CB_PAY, CB_ORDER)]
    res = inspect_research_interaction(RESEARCH_NO_DIRECTION, src, BINDINGS,
                                      require_direction=True, require_evidence=False,
                                      ledger_entries=ledger)
    assert res["ok"] is True, res["issues"]
    assert res["entries"] == 1
    assert res["direction_ok"] is True
    assert res["issues"] == []


def test_no_direction_reconciled_reversed_orientation(orch):
    """research 缺方向，但台账条目取向与当前确认系统**相反**（订单系统先入账、存成
    订单→支付）仍应对账放行——对账按无序对匹配，不依赖 source/peer 取向。"""
    src = next(b for b in BINDINGS if b["id"] == CB_PAY)
    # 台账条目 source_id/peer_id 取向相反（CB_ORDER 在前），但 caller→callee 仍是支付→订单
    ledger = [_ledger_entry("balanceQuery", CB_ORDER, CB_PAY, CB_PAY, CB_ORDER)]
    res = inspect_research_interaction(RESEARCH_NO_DIRECTION, src, BINDINGS,
                                      require_direction=True, require_evidence=False,
                                      ledger_entries=ledger)
    assert res["ok"] is True, res["issues"]
    assert res["direction_ok"] is True
    assert res["issues"] == []


def test_no_direction_one_sided_inferred(orch):
    """research 缺方向，但台账条目仅缺一侧（callee 已解析、caller 因「POS终端」非绑定代码库
    而留空），且 systems 恰为两方对端对 → 由对端对唯一反推另一侧，对账放行（C-1 真实场景）。"""
    src = next(b for b in BINDINGS if b["id"] == CB_PAY)
    # caller_id=""（POS终端未解析），callee_id=CB_ORDER，systems=[CB_PAY, CB_ORDER]
    ledger = [_ledger_entry("balanceQuery", CB_PAY, CB_ORDER, "", CB_ORDER)]
    res = inspect_research_interaction(RESEARCH_NO_DIRECTION, src, BINDINGS,
                                      require_direction=True, require_evidence=False,
                                      ledger_entries=ledger)
    assert res["ok"] is True, res["issues"]
    assert res["direction_ok"] is True


def test_no_evidence_reconciled_by_ledger(orch):
    """research 缺证据，但对应台账条目已带证据 → 对账放行。"""
    src = next(b for b in BINDINGS if b["id"] == CB_PAY)
    content = RESEARCH_NO_DIRECTION.replace(
        "；证据：pay-core/src/main/java/com/x/pay/controller/BalanceQueryController.java、"
        "order-core/src/main/java/com/x/order/dto/BalanceQueryReq.java", "")
    ledger = [_ledger_entry("balanceQuery", CB_PAY, CB_ORDER, CB_PAY, CB_ORDER)]
    res = inspect_research_interaction(content, src, BINDINGS,
                                      require_direction=False, require_evidence=True,
                                      ledger_entries=ledger)
    assert res["ok"] is True, res["issues"]


def test_ledger_without_direction_does_not_forgive(orch):
    """research 缺方向，且对应台账条目也**未**解析方向 → 仍拦截（避免双向漏判）。"""
    src = next(b for b in BINDINGS if b["id"] == CB_PAY)
    # 台账条目 caller_id/callee_id 为空（未解析方向）
    ledger = [_ledger_entry("balanceQuery", CB_PAY, CB_ORDER, "", "")]
    res = inspect_research_interaction(RESEARCH_NO_DIRECTION, src, BINDINGS,
                                      require_direction=True, require_evidence=False,
                                      ledger_entries=ledger)
    assert res["ok"] is False
    assert any("未写明可用的调用方向" in s for s in res["issues"])


def test_gate_reconciles_via_ledger_state(orch):
    """端到端：research 缺方向，但台账状态里对应条目已带方向 → 门禁放行。"""
    orch.state.put("research", CB_PAY, RESEARCH_NO_DIRECTION, status="confirmed")
    # 台账状态：entries 含方向完整的 C-1（与 research 的 balanceQuery 对应）
    ledger_entries = [_ledger_entry("balanceQuery", CB_PAY, CB_ORDER, CB_PAY, CB_ORDER)]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="draft",
                   entries=ledger_entries,
                   draft_content="- [x] C-1 接口契约：支付系统 → 订单系统 · balanceQuery")
    res = asyncio.run(orch.check_research_interaction_format(REQ, CB_PAY))
    assert res["ok"] is True, res["issues"]


def test_gate_reconciles_reversed_orientation(orch):
    """端到端：research 缺方向，台账条目取向相反（订单系统先入账）→ 门禁仍放行。"""
    orch.state.put("research", CB_PAY, RESEARCH_NO_DIRECTION, status="confirmed")
    # 台账条目取向与确认系统相反：source_id=订单、peer_id=支付，但方向仍是支付→订单
    ledger_entries = [_ledger_entry("balanceQuery", CB_ORDER, CB_PAY, CB_PAY, CB_ORDER)]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="draft",
                   entries=ledger_entries,
                   draft_content="- [x] C-1 接口契约：支付系统 → 订单系统 · balanceQuery")
    res = asyncio.run(orch.check_research_interaction_format(REQ, CB_PAY))
    assert res["ok"] is True, res["issues"]


def test_gate_still_blocks_when_ledger_also_missing(orch):
    """端到端：research 缺方向，且台账条目也未解析方向 → 门禁仍拦截。"""
    orch.state.put("research", CB_PAY, RESEARCH_NO_DIRECTION, status="confirmed")
    ledger_entries = [_ledger_entry("balanceQuery", CB_PAY, CB_ORDER, "", "")]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="draft",
                   entries=ledger_entries,
                   draft_content="- [ ] C-1 接口契约：订单系统 → 待标注 · balanceQuery")
    res = asyncio.run(orch.check_research_interaction_format(REQ, CB_PAY))
    assert res["ok"] is False
    assert any("未写明可用的调用方向" in s for s in res["issues"])
