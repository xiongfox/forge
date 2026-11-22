"""出向契约的双侧佐证（P2）：事实来自「代码角色」，不来自「谁写了产出」。

背景：P1 起每个系统只申报自己作为调用方的交互，正文里不会再出现对端路径。
`contract_code_complete` 原先只认 `evidence_sides`（证据路径落在哪个库），于是出向条目
永远只有一侧 → 恒 False → 每条都要人工确认。P2 把「对侧是否真实成立」改由
`endpoints.verify_bilateral` 的**代码角色**回答（一侧 Feign Client / producer、
另一侧 Controller / consumer），并把派生收口到 `entries.contract_sides` 一个函数。

本文件锁住四条不变量：
  1. 只有本侧路径 + 双侧角色命中 → 自动闭环（出向模型的正常形态）；
  2. 对端未绑定 / 未 clone → 判不了，但**绝不**判成杜撰；
  3. 代码里的方向与声明相反 → problem（比措辞差异更危险）；
  4. 同一接口双向存在（ack 回调）→ 不判方向写反。
"""

from pathlib import Path

import pytest

from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

from forge.ledger import (
    STATE_PENDING,
    STATE_PROBLEM,
    code_direction_conflict,
    contract_code_complete,
    contract_missing,
    contract_sides,
    ledger_entry_auto_closable,
    parse_interaction_entries,
    sides_from_bilateral,
)
from forge.ledger.endpoints import verify_bilateral
from forge.ledger.verdict import evaluate

CLIENT_PATH = "order-core/src/main/java/com/x/order/client/PayClient.java"
CONTROLLER_PATH = "pay-core/src/main/java/com/x/pay/controller/PayDeductController.java"
ORDER_CONTROLLER = "order-core/src/main/java/com/x/order/controller/OrderDetailController.java"
PAY_CLIENT = "pay-core/src/main/java/com/x/pay/client/OrderClient.java"

# 调用点：Feign Client 的映射写方法级，路径就是端点本身（不带类级前缀）
JAVA_CLIENT = """package com.x.order.client;

@FeignClient(name = "pay-service")
public interface PayClient {
    @PostMapping("/api/pay/deduct")
    Result deduct(@RequestBody PayDeductReq req);
}
"""

# 提供方：类级 @RequestMapping 只作前缀，与方法级拼接才是真端点（/api/pay/deduct）
JAVA_CONTROLLER = """package com.x.pay.controller;

@RestController
@RequestMapping("/api/pay")
public class PayDeductController {
    @PostMapping("/deduct")
    public Result deduct(@RequestBody PayDeductReq req) {
        return null;
    }
}
"""

# 反方向：支付系统调订单系统的详情接口
ORDER_SIDE_CONTROLLER = """package com.x.order.controller;

@RestController
@RequestMapping("/api/order")
public class OrderDetailController {
    @PostMapping("/detail")
    public Result detail(@RequestBody OrderDetailReq req) {
        return null;
    }
}
"""
PAY_SIDE_CLIENT = """package com.x.pay.client;

@FeignClient(name = "order-service")
public interface OrderClient {
    @PostMapping("/api/order/detail")
    Result detail(@RequestBody OrderDetailReq req);
}
"""


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def bindings(tmp_path) -> list:
    """两棵带真实 Spring 注解的最小仓库树（索引要能认出 client / controller 角色）。"""
    order, pay = tmp_path / "order", tmp_path / "pay"
    _write(order, CLIENT_PATH, JAVA_CLIENT)
    _write(pay, CONTROLLER_PATH, JAVA_CONTROLLER)
    _write(order, ORDER_CONTROLLER, ORDER_SIDE_CONTROLLER)
    _write(pay, PAY_CLIENT, PAY_SIDE_CLIENT)
    return [{"id": CB_ORDER, "name": "订单系统", "local_path": str(order)},
            {"id": CB_PAY, "name": "支付系统", "local_path": str(pay)}]


def _doc(rows: str) -> str:
    return f"""# 需求调研报告

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
{rows}
"""


def _parse(rows: str, bindings, source_id: str = CB_ORDER) -> dict:
    src = next(b for b in bindings if b["id"] == source_id)
    entries = parse_interaction_entries(_doc(rows), src, bindings)
    assert entries, "该行应能入账"
    return entries[0]


# ---------------------------------------------------------------------------
# 1. 出向模型的正常形态：只有本侧路径，两侧角色各自命中
# ---------------------------------------------------------------------------
def test_bilateral_hit_makes_outbound_entry_complete(bindings):
    entry = _parse(
        f"| POST /api/pay/deduct | 支付系统 | 字段：orderNo/amount（PayDeductReq）；"
        f"方向：订单系统 → 支付系统；幂等：orderNo 唯一；证据：{CLIENT_PATH} |", bindings)

    # 正文只写了本工程路径（出向模型的纪律）→ 证据归属只有一侧
    assert set(entry["evidence_sides"]) == {CB_ORDER}
    # 但对端 Controller 真实存在 → 代码角色补上另一侧
    assert set(entry["code_sides"]) == {CB_ORDER, CB_PAY}
    assert contract_code_complete(entry) is True
    assert ledger_entry_auto_closable(entry) is True
    # 缺口文案必须同源：不能再挂着「支付系统侧代码依据」
    assert contract_missing(entry) == []
    assert entry["iface_verified"] is True


def test_contract_sides_keeps_paths_and_roles_together(bindings):
    entry = _parse(
        f"| POST /api/pay/deduct | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；"
        f"证据：{CLIENT_PATH} |", bindings)
    sides = contract_sides(entry)
    assert sides[CB_ORDER] == [f"role:client", CLIENT_PATH]
    assert sides[CB_PAY] == ["role:controller"]


# ---------------------------------------------------------------------------
# 2. 判不了 ≠ 不存在（宁可不判，不可误杀）
# ---------------------------------------------------------------------------
def test_unreadable_peer_is_not_judged_fabricated(bindings):
    """对端绑定没有本地目录（未 clone）→ 停待确认，但不判杜撰。"""
    binds = [bindings[0], {"id": CB_PAY, "name": "支付系统", "local_path": ""}]
    entry = _parse(
        f"| POST /api/pay/deduct | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；"
        f"证据：{CLIENT_PATH} |", binds)
    assert entry["iface_verified"] is None          # 核不了
    assert entry["code_sides"] == {}               # 判不出的结论不是「另一侧不存在」
    assert contract_code_complete(entry) is False  # 对侧无事实 → 停在待确认
    v = evaluate(entry, binds)
    assert v["state"] == STATE_PENDING
    assert "杜撰" not in v["reason"]


def test_external_peer_never_completes(bindings):
    """外部系统（ext:）永远不可能有代码 → 不进自动闭环，且缺口措辞是「需人工确认」。"""
    entry = _parse(
        f"| POST /notify/yeshang | 冶商平台 | 字段：orderNo；方向：订单系统 → 冶商平台；"
        f"证据：{CLIENT_PATH} |", bindings)
    assert entry["callee_id"].startswith("ext:")
    assert contract_code_complete(entry) is False
    assert any("外部系统" in m and "人工确认" in m for m in contract_missing(entry))


# ---------------------------------------------------------------------------
# 3. 代码里的方向与声明相反
# ---------------------------------------------------------------------------
def test_reversed_code_roles_are_flagged_as_problem(bindings):
    """正文写「订单 → 支付」，代码里却是支付侧 Client 调订单侧 Controller。"""
    entry = _parse(
        f"| POST /api/order/detail | 支付系统 | 字段：orderNo（OrderDetailReq）；"
        f"方向：订单系统 → 支付系统；证据：{ORDER_CONTROLLER} |", bindings)
    assert entry["code_direction"]["caller"]["id"] == CB_PAY
    conflict = code_direction_conflict(entry)
    assert conflict and "相反" in conflict
    # 方向写反 → 不能自动闭环（否则下游会把调用方实现成服务端）
    assert ledger_entry_auto_closable(entry) is False
    v = evaluate(entry, bindings)
    assert v["state"] == STATE_PROBLEM
    assert "相反" in v["reason"]


def test_two_sided_roles_are_not_judged_reversed():
    """同一接口双向存在（ack 回调）：两侧都含 client / controller → 不下结论。"""
    entry = {"caller_id": CB_ORDER, "callee_id": CB_PAY,
             "code_sides": {CB_ORDER: ["role:client", "role:controller"],
                            CB_PAY: ["role:client", "role:controller"]}}
    assert code_direction_conflict(entry) is None
    # 只有一侧判得出角色（另一侧为空角色）→ 同样不判
    half = {"caller_id": CB_ORDER, "callee_id": CB_PAY,
            "code_sides": {CB_ORDER: ["role:client"], CB_PAY: ["role:?"]}}
    assert code_direction_conflict(half) is None


# ---------------------------------------------------------------------------
# 4. 派生点的边界：读侧覆盖落库值 / absent 不冒充「核不了」/ 存量条目回落证据
# ---------------------------------------------------------------------------
def test_fresh_bilateral_overrides_stored_sides():
    """传了本次算出的 bilateral，就以它为准（落库值只是审计痕迹）。"""
    entry = {"caller_id": CB_ORDER, "callee_id": CB_PAY,
             "code_sides": {CB_ORDER: ["role:client"], CB_PAY: ["role:controller"]}}
    fresh = {"verdict": "single", "sides": {CB_ORDER: {"name": "订单系统", "roles": ["client"]}}}
    assert contract_sides(entry, fresh) == {CB_ORDER: ["role:client"]}
    assert contract_code_complete(entry, fresh) is False


def test_absent_iface_never_completes_even_with_both_paths():
    """接口在所有可判库里都不存在 = 伪造，不因两侧证据齐全而闭环。"""
    entry = {"caller_id": CB_ORDER, "callee_id": CB_PAY,
             "evidence_sides": {CB_ORDER: ["a.java"], CB_PAY: ["b.java"]}}
    assert contract_code_complete(entry) is True
    assert contract_code_complete(entry, {"verdict": "absent"}) is False


def test_legacy_entry_without_code_sides_falls_back_to_paths():
    """存量条目没有 `code_sides`（旧口径入库）→ 仍按证据路径判，不因改造反而失守。"""
    entry = {"caller_id": CB_ORDER, "callee_id": CB_PAY,
             "evidence_sides": {CB_ORDER: ["a.java"], CB_PAY: ["b.java"]}}
    assert contract_sides(entry) == {CB_ORDER: ["a.java"], CB_PAY: ["b.java"]}
    assert ledger_entry_auto_closable(entry) is True


def test_sides_from_bilateral_maps_verdicts():
    assert sides_from_bilateral(None) == {}
    assert sides_from_bilateral({"verdict": "absent", "sides": {CB_ORDER: {"roles": ["client"]}}}) == {}
    assert sides_from_bilateral({"verdict": "unreadable", "sides": {}}) == {}
    assert sides_from_bilateral({
        "verdict": "bilateral",
        "sides": {CB_ORDER: {"roles": ["client"]}, CB_PAY: {"roles": ["controller"]}},
    }) == {CB_ORDER: ["role:client"], CB_PAY: ["role:controller"]}


# ---------------------------------------------------------------------------
# 5. 端到端：出向条目在定稿后自动闭环（无需人工点确认）
# ---------------------------------------------------------------------------
async def test_outbound_entry_auto_confirms_after_freeze(bindings):
    orch = make_orchestrator(bindings=bindings)
    # 两个系统都调研完 → 台账定稿，自动闭环的时序闸门打开
    for cb in (CB_ORDER, CB_PAY):
        orch.state.put("research", cb,
                       "# 需求调研报告\n\n## 一、可行性结论\n\n结论：可实现。\n",
                       status="confirmed")
    orch.state.put("research", CB_ORDER, _doc(
        f"| POST /api/pay/deduct | 支付系统 | 字段：orderNo/amount（PayDeductReq）；"
        f"方向：订单系统 → 支付系统；幂等：orderNo 唯一；证据：{CLIENT_PATH} |"),
        status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)

    entries = await orch.get_ledger_entries(REQ)
    assert len(entries) == 1
    e = entries[0]
    assert e["status"] == "confirmed"
    assert set(e["code_sides"]) == {CB_ORDER, CB_PAY}
    # 两侧角色是代码判出来的，不是正文自述的
    bila = verify_bilateral(e["iface"], bindings)
    assert bila["verdict"] == "bilateral"
    assert (bila["caller"]["id"], bila["callee"]["id"]) == (CB_ORDER, CB_PAY)
