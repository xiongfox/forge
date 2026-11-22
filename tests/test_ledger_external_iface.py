"""接口存在性校验的**适用范围**：实现方落在绑定代码库之外时不做强制校验。

现场（2026-11-20）：条目 C-1
`POST /openplatform/finance/verifyBill/unVerify/page（JpyOpenPlatformClient.invoke）`
在「契约裁决」时被判「在绑定代码库中找不到（疑似杜撰）」并拦下。鲸品云是三方平台
（`ext:9d66a6`，永远不会有代码库），本侧只有 `JpyOpenPlatformClient.invoke` 这个泛化
调用——端点由**对方**提供，本侧核不到不是杜撰。

要锁的不变量：
  1. 判据只看「实现方在不在绑定库」（被调方 id + 准入 `external`），不看接口文本；
  2. 外部对端的条目 `iface_verified` 是 None（不判），不是 False（判了「没有」）；
  3. 绑定对端的虚构端点仍被拦——放宽不能变成「谁写错系统名谁免责」；
  4. 「不强制」不等于「放行」：缺口仍写「外部系统（无代码可核，需人工确认）」。
"""

import pytest

from conftest import BINDINGS, CB_ORDER, CB_PAY, REQ, make_orchestrator

from forge.ledger import (
    contract_missing,
    iface_check_required,
    iface_check_required_of,
    render_ledger_doc,
)
from forge.ledger.verdict import STATE_PROBLEM, evaluate

EXT = "ext:9d66a6"
EXT_IFACE = ("POST /openplatform/finance/verifyBill/unVerify/page"
             "（JpyOpenPlatformClient.invoke）")
EXT_EVIDENCE = ("jy-oms-open-platform/jy-oms-cloudt-adapter/src/main/java/com/jy/oms/"
                "openplatform/jpy/JpyOpenPlatformClient.java")
EXT_DETAIL = ("方向：订单系统 → 鲸品云；字段：page_no/page_size（JpyBillQueryReqDto）；"
              "时机：定时任务拉取未核销账单；幂等：全量重扫 + 长回看窗；"
              f"证据：{EXT_EVIDENCE}")


def _entry(**kw):
    e = {
        "id": "C-1", "iface": EXT_IFACE, "detail": EXT_DETAIL,
        "details": {"*": EXT_DETAIL},
        "source": "订单系统", "source_id": CB_ORDER,
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "鲸品云", "callee_id": EXT,
        "peer": "鲸品云", "peer_id": EXT,
        "pair": [CB_ORDER, EXT], "systems": [CB_ORDER, EXT],
        "direction": "outbound", "status": "draft", "version": 1,
        "admission": "external",
        "admission_reason": "对端为外部系统（无代码可核，需人工确认）",
        "evidence": [EXT_EVIDENCE],
        "evidence_sides": {CB_ORDER: [EXT_EVIDENCE]},
        # 旧口径写进去的 False —— 本次修复正是要把这种「拿本侧代码给对端端点定罪」清掉
        "iface_verified": False,
    }
    e.update(kw)
    return e


# ---------------------------------------------------------------------------
# 1) 判据本身
# ---------------------------------------------------------------------------
def test_external_callee_is_not_required():
    assert iface_check_required(EXT) is False
    assert iface_check_required(EXT, {CB_ORDER, CB_PAY}) is False


def test_unbound_callee_is_not_required():
    """被调方不在本次绑定清单（解绑 / 未 clone）→ 没有可核的那一侧，不强制。"""
    assert iface_check_required("requirement_codebases:zz", {CB_ORDER, CB_PAY}) is False


def test_bound_callee_is_required():
    assert iface_check_required(CB_PAY, {CB_ORDER, CB_PAY}) is True
    assert iface_check_required(CB_PAY) is True


def test_external_admission_does_not_exempt_reverse_contract():
    """反向契约（外部系统调本系统）的准入同样是 external，但接口由本系统实现 → 必须核。

    这是判据只能看**被调方**、不能看准入通道的原因：拿 `admission=external` 一刀切，
    `POST /notify/yeshang` 那类虚构端点会被整批放过。
    """
    assert iface_check_required(CB_ORDER, {CB_ORDER, CB_PAY}) is True


def test_blank_callee_is_still_required():
    """方向不全（callee 空）不构成豁免：没有依据证明它在核验范围之外，按原口径判。"""
    assert iface_check_required("") is True
    assert iface_check_required("", {CB_ORDER}) is True


def test_of_reads_entry_fields():
    assert iface_check_required_of(_entry()) is False
    assert iface_check_required_of(_entry()) is False
    assert iface_check_required_of(_entry(callee_id=CB_PAY), {CB_ORDER, CB_PAY}) is True


# ---------------------------------------------------------------------------
# 2) 缺口与展示：不报「接口不存在」，但仍要人工确认
# ---------------------------------------------------------------------------
def test_contract_missing_skips_iface_gap_for_external():
    missing = contract_missing(_entry())
    assert not any("接口在代码中不存在" in m for m in missing)
    # 「不强制」不是放行：外部侧依旧写明只能人工确认
    assert any("外部系统" in m and "人工确认" in m for m in missing)


def test_contract_missing_still_reports_fake_iface_for_bound_peer():
    missing = contract_missing(_entry(
        callee="支付系统", callee_id=CB_PAY, peer="支付系统", peer_id=CB_PAY,
        pair=[CB_ORDER, CB_PAY], systems=[CB_ORDER, CB_PAY], admission="absent"))
    assert any("接口在代码中不存在" in m for m in missing)


def test_evaluate_external_peer_is_not_problem():
    v = evaluate(_entry(), BINDINGS, {CB_ORDER, CB_PAY})
    assert v["state"] != STATE_PROBLEM
    assert (v.get("iface") or {}).get("verified") is None
    note = (v.get("iface") or {}).get("note") or ""
    # 文案要说明真实原因（实现方在绑定库之外），不能糊成「库不可查」
    assert "不做存在性核验" in note


def test_projection_omits_iface_warning_for_external():
    doc = render_ledger_doc([_entry(iface_verified=False)], requirement_name="雅斯", revision=1)
    assert "接口未在代码中核实" not in doc


# ---------------------------------------------------------------------------
# 3) 确认门禁：外部对端放行、绑定对端照拦
# ---------------------------------------------------------------------------
async def _seed(orch, entry):
    await orch._save_ledger_state(REQ, {
        "requirement_id": REQ, "stage_id": "interaction_ledger",
        "entries": [entry], "candidates": [], "next_serial": 2, "revision": 1,
    })


async def test_confirm_external_peer_not_blocked_and_clears_stale_flag(orch):
    """现场用例：确认不再被拦，且旧口径留下的 False 被清成「未判定」。"""
    await _seed(orch, _entry())
    res = await orch.confirm_interaction_entry(REQ, "C-1", codebase_id=CB_ORDER)
    assert res["status"] == "confirmed"

    got = (await orch.get_ledger_entries(REQ))[0]
    assert got.get("iface_verified") is None
    assert not any("接口在代码中不存在" in m for m in contract_missing(got))


def _repo(root, name, files):
    for rel, text in files.items():
        p = root / name / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return {"id": f"codebase:{name}", "name": name, "local_path": str(root / name),
            "branch": "main"}


async def test_confirm_bound_peer_fake_iface_still_blocked(tmp_path):
    """回归保护：对端在绑定库里时，虚构端点照旧拦——否则写错系统名就能绕过门禁。"""
    order = _repo(tmp_path, "order", {
        "order-core/src/main/java/com/x/order/client/PayClient.java":
            "package com.x.order.client;\npublic interface PayClient {\n}\n",
    })
    pay = _repo(tmp_path, "pay", {
        "pay-core/src/main/java/com/x/pay/controller/PayRealController.java":
            "package com.x.pay.controller;\n"
            "@RestController\n@RequestMapping(\"/api/pay\")\n"
            "public class PayRealController {\n"
            "    @PostMapping(\"/real\")\n"
            "    public String real() { return \"ok\"; }\n"
            "}\n",
    })
    orch = make_orchestrator(bindings=[
        {"id": CB_ORDER, "name": "订单系统", "local_path": order["local_path"],
         "branch": "main"},
        {"id": CB_PAY, "name": "支付系统", "local_path": pay["local_path"],
         "branch": "main"},
    ])
    await _seed(orch, _entry(
        iface="POST /api/pay/nowhere", callee="支付系统", callee_id=CB_PAY,
        peer="支付系统", peer_id=CB_PAY, pair=[CB_ORDER, CB_PAY],
        systems=[CB_ORDER, CB_PAY], admission="absent"))

    with pytest.raises(ValueError) as ei:
        await orch.confirm_interaction_entry(REQ, "C-1", codebase_id=CB_ORDER)
    assert "疑似杜撰" in str(ei.value)


# ---------------------------------------------------------------------------
# 4) 入账：外部对端的条目从一开始就不落 False
# ---------------------------------------------------------------------------
EXTERNAL_RESEARCH = f"""# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| {EXT_IFACE} | 鲸品云 | {EXT_DETAIL} |
"""


async def test_ingest_external_peer_has_no_negative_iface_verdict(orch):
    orch.state.put("research", CB_ORDER, EXTERNAL_RESEARCH, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)

    e = next(x for x in await orch.get_ledger_entries(REQ) if x["iface"] == EXT_IFACE)
    assert e["callee_id"] == EXT and e["admission"] == "external"
    # 不是 False：本侧只有一个泛化 invoke，核不到对端的端点
    assert e.get("iface_verified") is None
