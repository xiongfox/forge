"""契约**准入**：不是所有解析出来的交互都能算契约。

用户口径（2026-11-17）：「契约双方同时查到了，才能进入契约」。

落地成三条通道（`admission`）：
  - 正式（进 entries，可投影 / 可拦门禁）：bilateral（双侧角色一致命中）、designed（新增）、
    external（外部三方）、unverifiable（形态识别不出，沿用人工确认）、accepted（人工转正）；
  - 候选（进 candidates，只留痕）：single（只一侧命中 / 两侧同一角色）、
    unreadable（有库不可查）、absent（可判库都查不到，疑似杜撰）。

关键点：**「两边都查到」不等于「两边各就各位」**。Feign Client 与 Controller 都用
`@PostMapping`，DTO 更会被两侧同时引用——只数命中数会把「双方引用了同一个类」当契约成立。
"""

import pytest

from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

from forge.stage_config import LEDGER_STAGE_ID
from forge.stage_ledger import (
    ADMISSION_ABSENT,
    ADMISSION_BILATERAL,
    ADMISSION_DESIGNED,
    ADMISSION_EXTERNAL,
    ADMISSION_SINGLE,
    ADMISSION_UNREADABLE,
    admit_iface,
    verify_bilateral,
)

PAY_CTRL = """package com.jy.payment.api;

@RestController
@RequestMapping("/pos")
public class PosPayController {

    @RequestMapping(value = "/pay", method = RequestMethod.POST)
    public TPosPaymentResponse singlePay(@RequestBody PosPayBizContent body) {
        return posTradeService.posPay(body);
    }
}
"""

ORDER_CLIENT = """package com.jy.order.client;

@FeignClient(name = "t-payment")
@RequestMapping("/pos")
public interface PayClient {

    @PostMapping("/pay")
    TPosPaymentResponse singlePay(@RequestBody PosPayBizContent body);
}
"""

ORDER_CTRL_ONLY = """package com.jy.order.api;

@RestController
@RequestMapping("/pos")
public class OrderPosController {

    @PostMapping("/pay")
    public Object pay() { return null; }
}
"""


def _repo(tmp_path, name, files, bid=None):
    root = tmp_path / name
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return {"id": bid or f"codebase:{name}", "name": name, "local_path": str(root)}


def _pair(tmp_path, *, order_files=None, pay_files=None, order_path=None):
    order = _repo(tmp_path, "jy-base-oms", order_files or {
        "order-core/src/main/java/com/jy/order/client/PayClient.java": ORDER_CLIENT,
    }, bid=CB_ORDER)
    pay = _repo(tmp_path, "t-payment", pay_files or {
        "pay-api/src/main/java/com/jy/payment/api/PosPayController.java": PAY_CTRL,
    }, bid=CB_PAY)
    if order_path is not None:
        order["local_path"] = order_path
    # 绑定名要对上 research 里的对端叫法，否则会被解析成「外部三方」伪节点（admission=external）
    order["name"] = "订单系统"
    pay["name"] = "支付系统"
    return [order, pay]


# ---------------------------------------------------------------------------
# 双侧角色判定
# ---------------------------------------------------------------------------
def test_bilateral_requires_caller_and_callee_roles(tmp_path):
    binds = _pair(tmp_path)
    v = verify_bilateral("POST /pos/pay (PayClient.singlePay)", binds)
    assert v["verdict"] == "bilateral"
    assert v["caller"]["id"] == CB_ORDER      # Feign Client 侧 = 调用方
    assert v["callee"]["id"] == CB_PAY        # Controller 侧 = 被调方


def test_same_role_on_both_sides_is_not_a_contract(tmp_path):
    """两侧都是 Controller：只证明「都有这个路径」，证明不了谁调谁——不算契约。"""
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/api/OrderPosController.java": ORDER_CTRL_ONLY,
    })
    v = verify_bilateral("POST /pos/pay", binds)
    assert v["verdict"] == "single"


def test_only_one_side_hit_is_single(tmp_path):
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/Dummy.java": "package x; public class Dummy {}",
    })
    v = verify_bilateral("POST /pos/pay (PosPayController.singlePay)", binds)
    assert v["verdict"] == "single"


def test_absent_when_every_judgeable_repo_misses(tmp_path):
    binds = _pair(tmp_path)
    v = verify_bilateral("POST /pay/pos (PosPayController.singlePay)", binds)
    assert v["verdict"] == "absent"


def test_unindexed_repo_blocks_judgement(tmp_path):
    """有库没 clone → 不判否（那个库里可能就有这个端点）。"""
    binds = _pair(tmp_path, order_path="")
    v = verify_bilateral("POST /notify/yeshang", binds)
    assert v["verdict"] == "unreadable"


# ---------------------------------------------------------------------------
# 准入通道
# ---------------------------------------------------------------------------
def test_admit_maps_verdicts_to_channels(tmp_path):
    binds = _pair(tmp_path)
    assert admit_iface("POST /pos/pay (PayClient.singlePay)", "字段：a", binds)["admission"] == ADMISSION_BILATERAL
    assert admit_iface("POST /pay/pos", "字段：a", binds)["admission"] == ADMISSION_ABSENT
    # 新增接口：代码里当然没有，属合规声明
    assert admit_iface("POST /pay/new", "新增（代码中尚无，待实现）", binds)["admission"] == ADMISSION_DESIGNED
    # 外部三方：没有绑定代码库，只能人工确认
    assert admit_iface("POST /pos/pay", "字段：a", binds, peer_id="ext:冶商平台")["admission"] == ADMISSION_EXTERNAL


def test_unknown_shape_is_admitted_but_unverifiable(tmp_path):
    """只在正文写「支付结果回调」这类没有形态的，核不了也不拒收——沿用人工确认。"""
    binds = _pair(tmp_path)
    a = admit_iface("支付结果回调", "字段：orderNo", binds)
    assert a["admission"] == "unverifiable"


# ---------------------------------------------------------------------------
# 入账分流：正式进 entries，其余进 candidates
# ---------------------------------------------------------------------------
def _doc(rows: str) -> str:
    return f"""# 需求调研报告

## 二、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
{rows}

## 三、业务影响范围

订单域与支付域联调。
"""


async def test_ingest_routes_single_side_claim_to_candidates(tmp_path):
    """只有一侧命中 → 候选池，不进契约表、不拦门禁。"""
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/Dummy.java": "package x; public class Dummy {}",
    })
    orch = make_orchestrator(bindings=binds)
    orch.state.put("research", CB_ORDER, _doc(
        "| POST /pos/pay | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/Dummy.java |"),
        status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)

    st = await orch.get_ledger_state(REQ) or {}
    assert not (st.get("entries") or []), "单侧说法不得进契约表"
    cands = st.get("candidates") or []
    assert len(cands) == 1 and cands[0]["admission"] == ADMISSION_SINGLE
    assert cands[0]["id"].startswith("K-")


async def test_ingest_keeps_bilateral_contract(tmp_path):
    binds = _pair(tmp_path)
    orch = make_orchestrator(bindings=binds)
    orch.state.put("research", CB_ORDER, _doc(
        "| POST /pos/pay | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；"
        "证据：order-core/src/main/java/com/jy/order/client/PayClient.java |"),
        status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)

    st = await orch.get_ledger_state(REQ) or {}
    entries = st.get("entries") or []
    assert len(entries) == 1
    assert entries[0]["admission"] == ADMISSION_BILATERAL
    assert (entries[0].get("code_direction") or {}).get("caller", {}).get("id") == CB_ORDER


async def test_candidate_pool_does_not_block_gate(tmp_path):
    """候选不拦门禁——这正是把它与契约分开的原因（单侧说法不该卡死 plan）。"""
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/Dummy.java": "package x; public class Dummy {}",
    })
    orch = make_orchestrator(bindings=binds)
    orch.state.put("research", CB_ORDER, _doc(
        "| POST /pos/pay | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/Dummy.java |"),
        status="confirmed")
    # 两个系统都调研完 → 台账可定稿；定稿后仍不该因候选条目拦门禁
    orch.state.put("research", CB_PAY, "# 需求调研报告\n\n## 二、跨代码库数据交互\n\n无。\n",
                   status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.finalize_ledger_if_frozen(REQ)
    gate = await orch.check_ledger_gate(REQ, "plan", CB_PAY)
    assert gate["ok"] is True


async def test_promote_candidate_moves_it_into_entries(tmp_path):
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/Dummy.java": "package x; public class Dummy {}",
    })
    orch = make_orchestrator(bindings=binds)
    orch.state.put("research", CB_ORDER, _doc(
        "| POST /pos/pay | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/Dummy.java |"),
        status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    cid = (await orch.get_ledger_state(REQ))["candidates"][0]["id"]

    res = await orch.promote_interaction_candidate(REQ, cid)
    assert res["promoted"] == cid

    st = await orch.get_ledger_state(REQ) or {}
    assert not (st.get("candidates") or [])
    entries = st.get("entries") or []
    assert len(entries) == 1 and entries[0]["admission"] == "accepted"


async def test_dismiss_candidate(tmp_path):
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/Dummy.java": "package x; public class Dummy {}",
    })
    orch = make_orchestrator(bindings=binds)
    orch.state.put("research", CB_ORDER, _doc(
        "| POST /pos/pay | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/Dummy.java |"),
        status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    cid = (await orch.get_ledger_state(REQ))["candidates"][0]["id"]

    await orch.dismiss_interaction_candidate(REQ, cid)
    assert not ((await orch.get_ledger_state(REQ)) or {}).get("candidates")

    with pytest.raises(ValueError):
        await orch.dismiss_interaction_candidate(REQ, cid)


async def test_candidate_promotes_automatically_once_code_is_complete(tmp_path):
    """代码补齐（对端补了 Feign Client）→ 下次入账自动转正。"""
    binds = _pair(tmp_path, order_files={
        "order-core/src/main/java/com/jy/order/Dummy.java": "package x; public class Dummy {}",
    })
    orch = make_orchestrator(bindings=binds)
    doc = _doc("| POST /pos/pay | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；证据：order-core/Dummy.java |")
    orch.state.put("research", CB_ORDER, doc, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    assert (await orch.get_ledger_state(REQ))["candidates"]

    # 调用方补上 Feign Client，force 重算
    client = tmp_path / "jy-base-oms" / "order-core/src/main/java/com/jy/order/client/PayClient.java"
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text(ORDER_CLIENT, encoding="utf-8")
    from forge.stage_ledger import clear_iface_cache
    clear_iface_cache()
    await orch.sync_ledger_from_research(REQ, CB_ORDER, force=True)

    st = await orch.get_ledger_state(REQ) or {}
    assert not (st.get("candidates") or [])
    assert [e["admission"] for e in st.get("entries") or []] == [ADMISSION_BILATERAL]


async def test_empty_ledger_state_has_no_candidates_key(tmp_path):
    """未入过账时不制造空字段（读侧按缺省处理）。"""
    orch = make_orchestrator()
    st = await orch.get_ledger_state(REQ)
    assert not (st or {}).get("candidates")
