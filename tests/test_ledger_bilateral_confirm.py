"""跨系统契约的确认口径：只认「双方系统代码佐证」。

背景（真实事故）：旧口径「方向齐 + 有代码依据」——两项都来自产出方一侧，于是
C-3/C-4/C-5 三条条目状态是「已确认」，正文却写着「支付系统侧 ⚠️未验证」。
本文件锁住三条不变量：
  1. 单侧证据不自动确认（停在待确认，且缺口写得出来）；
  2. 双方代码都能佐证才自动确认；
  3. 已确认条目的正文不得出现「未验证」这类调研过程措辞。
"""

import asyncio

from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

from forge.ledger.sanitize import sanitize_contract_detail, sanitize_iface
from forge.stage_ledger import (
    LEDGER_STAGE_ID,
    contract_code_complete,
    ledger_entry_auto_closable,
    render_ledger_doc,
    suspect_duplicates,
    system_pair_coverage,
)

ORDER_CLIENT = "order-core/src/main/java/com/x/order/client/PayClient.java"
PAY_CONTROLLER = "pay-core/src/main/java/com/x/pay/controller/PayDeductController.java"


def _doc(rows: str) -> str:
    return f"""# 需求调研报告

## 二、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
{rows}

## 三、业务影响范围

订单域与支付域联调。
"""


# ---------------------------------------------------------------------------
# 正文清洗
# ---------------------------------------------------------------------------
def test_sanitize_drops_scope_marker_and_keeps_field_level_doubt():
    detail = ("字段：orderId/amount（PayDeductReq）；方向：订单系统 → 支付系统；"
              "幂等：orderId 唯一（订单侧去重键待对端调研确认）；补偿：超时 3s 重试；"
              "支付系统侧⚠️未验证（本次未调研该系统的代码）；证据：a/B.java:doIt")
    clean, unverified = sanitize_contract_detail(detail)
    assert "未验证" not in clean and "本次未调研" not in clean
    assert "待对端调研确认" not in clean
    # 事实部分一个字不丢
    assert "幂等：orderId 唯一" in clean and "补偿：超时 3s 重试" in clean
    assert "证据：a/B.java:doIt" in clean
    # 字段级不确定转成结构化维度，由门禁把条目留在待确认
    assert unverified == ["幂等"]
    # 正文幂等：重复清洗不改变文本（读回 / 入库 / 编辑三处都会调用）。
    # 维度列表只来自「本次输入里真实出现的标注」，第二次自然为空——已记下的维度由
    # `sanitize_entry` 与既有 `unverified` 取并集保留，不会丢。
    assert sanitize_contract_detail(clean)[0] == clean


def test_sanitize_never_eats_balanced_parens():
    clean, unverified = sanitize_contract_detail("字段：orderId（PayDeductReq）；方向：A → B")
    assert clean == "字段：orderId（PayDeductReq）；方向：A → B"
    assert unverified == []


def test_sanitize_iface_repairs_unpaired_backtick():
    assert sanitize_iface("TPosPayRequest`") == "TPosPayRequest"
    assert sanitize_iface("POST /api/pay/deduct") == "POST /api/pay/deduct"


# ---------------------------------------------------------------------------
# 自动确认口径
# ---------------------------------------------------------------------------
def test_single_side_evidence_is_not_auto_closable():
    entry = {
        "caller_id": CB_ORDER, "callee_id": CB_PAY,
        "evidence_sides": {CB_ORDER: [ORDER_CLIENT]},
    }
    assert contract_code_complete(entry) is False
    assert ledger_entry_auto_closable(entry) is False


def test_both_sides_code_evidence_auto_closable():
    entry = {
        "caller_id": CB_ORDER, "callee_id": CB_PAY,
        "evidence_sides": {CB_ORDER: [ORDER_CLIENT], CB_PAY: [PAY_CONTROLLER]},
    }
    assert contract_code_complete(entry) is True
    assert ledger_entry_auto_closable(entry) is True


def test_leftover_unverified_dimension_blocks_auto_close():
    entry = {
        "caller_id": CB_ORDER, "callee_id": CB_PAY,
        "evidence_sides": {CB_ORDER: [ORDER_CLIENT], CB_PAY: [PAY_CONTROLLER]},
        "unverified": ["幂等"],
    }
    assert ledger_entry_auto_closable(entry) is False


async def test_single_side_contract_stays_draft_with_missing_reason():
    orch = make_orchestrator()
    # 只有订单系统一侧调研，且只给了订单侧路径
    orch.state.put("research", CB_ORDER,
                   _doc(f"| POST /api/pay/deduct | 支付系统 | 字段：orderNo；方向：订单系统 → 支付系统；"
                        f"证据：{ORDER_CLIENT} |"), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entry = (await orch.get_ledger_entries(REQ))[0]
    assert entry["status"] == "draft"
    assert set(entry["evidence_sides"].keys()) == {CB_ORDER}
    # 缺口必须是「支付系统侧代码依据」，而不是含糊的「未验证」
    from forge.stage_ledger import contract_missing
    assert any("支付系统" in m and "代码依据" in m for m in contract_missing(entry))


def _freeze(orch):
    """把台账推进到「已定稿」——所有绑定系统都确认过来源阶段（research）。

    定稿时序闸门（2026-11-16）：只要还有绑定系统没调研完，台账里全是单侧说法，
    禁止任何条目自动闭环（见 `ledger_entry_auto_closable(provisional=True)`）。
    本节要测的是「双方代码佐证 → 自动确认」这条**证据**判据，必须先满足时序前提。
    需要真实调研文档的用例，在调用本函数后再覆盖写入对应系统即可。
    """
    for cb in (CB_ORDER, CB_PAY):
        orch.state.put("research", cb,
                       "# 需求调研报告\n\n## 一、可行性结论\n\n结论：可实现。\n",
                       status="confirmed")


async def test_both_sides_code_confirms_without_manual_step():
    orch = make_orchestrator()
    _freeze(orch)
    detail = (f"字段：orderNo；方向：订单系统 → 支付系统；幂等：orderNo 唯一；"
              f"证据：{ORDER_CLIENT}、{PAY_CONTROLLER}")
    orch.state.put("research", CB_ORDER,
                   _doc(f"| POST /api/pay/deduct | 支付系统 | {detail} |"), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entry = (await orch.get_ledger_entries(REQ))[0]
    # 一行里同时给了两侧真实路径 → 双方代码佐证 → 自动确认（与「谁做的调研」无关）
    assert set(entry["evidence_sides"].keys()) == {CB_ORDER, CB_PAY}
    assert entry["status"] == "confirmed"


async def test_same_contract_stays_draft_before_freeze():
    """同一条「双方代码佐证」的契约，定稿前不许自动确认（时序闸门）。

    实测背景：C-1 `POST /pay/pos` 就是订单系统在支付系统**还没被调研**时"替对端编"的，
    证据路径在两侧代码里甚至都能找到（同一个仓库里恰好有同名路径），于是旧口径直接
    自动确认。时序闸门把这种情况挡在 draft：对端没调研过，就没有「双方共识」这回事。
    """
    orch = make_orchestrator()
    detail = (f"字段：orderNo；方向：订单系统 → 支付系统；幂等：orderNo 唯一；"
              f"证据：{ORDER_CLIENT}、{PAY_CONTROLLER}")
    orch.state.put("research", CB_ORDER,
                   _doc(f"| POST /api/pay/deduct | 支付系统 | {detail} |"), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    phase = await orch.ledger_phase(REQ)
    assert phase["phase"] == "provisional"
    assert [s["id"] for s in phase["pending_systems"]] == [CB_PAY]
    entry = (await orch.get_ledger_entries(REQ))[0]
    assert entry["status"] == "draft"
    # 置信度同样回落单侧：定稿前「双方代码佐证」不等于「双方认可」
    from forge.stage_ledger import decorate_entry
    dec = decorate_entry(entry, {CB_ORDER, CB_PAY}, orch.forge_db.bindings, provisional=True)
    assert dec["confidence"] == "single_side"
    assert dec["provisional"] is True
    assert dec["rejudge_needed"] is False


async def test_confirmed_contract_never_carries_unverified_wording():
    """回归 C-3：已确认条目的正文不得出现「未验证 / 本次未调研」。"""
    orch = make_orchestrator()
    _freeze(orch)
    detail = (f"字段：orderNo；方向：订单系统 → 支付系统；"
              f"支付系统侧⚠️未验证（本次未调研该系统的代码）；"
              f"证据：{ORDER_CLIENT}、{PAY_CONTROLLER}")
    orch.state.put("research", CB_ORDER,
                   _doc(f"| POST /api/pay/deduct | 支付系统 | {detail} |"), status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entry = (await orch.get_ledger_entries(REQ))[0]
    assert entry["status"] == "confirmed"
    assert "未验证" not in entry["detail"]
    assert "本次未调研" not in entry["detail"]
    # 台账文档同样干净（表格 + 清单都渲染自同一条目）
    state = await orch.get_ledger_state(REQ)
    assert "未验证" not in (state.get("draft_content") or "")


# ---------------------------------------------------------------------------
# 存量重判
# ---------------------------------------------------------------------------
def _legacy_entry(eid: str, **over) -> dict:
    base = {
        "id": eid, "iface": "POST /api/pay/deduct",
        "detail": f"字段：orderNo；方向：订单系统 → 支付系统；证据：{ORDER_CLIENT}",
        "status": "confirmed", "version": 1,
        "source": "订单系统", "source_id": CB_ORDER,
        "peer": "支付系统", "peer_id": CB_PAY,
        "pair": sorted([CB_ORDER, CB_PAY]), "systems": [CB_ORDER, CB_PAY],
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
        "evidence": [ORDER_CLIENT],
    }
    base.update(over)
    return base


async def test_rejudge_downgrades_legacy_single_side_confirmed():
    orch = make_orchestrator()
    _freeze(orch)     # 重判是终局判定：定稿前一律拒绝（见 finalize_ledger_if_frozen）
    entries = [_legacy_entry("C-1")]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="confirmed", entries=entries,
                   draft_content=render_ledger_doc(entries), revision=18)
    res = await orch.rejudge_interaction_ledger(REQ, dry_run=False, propagate=False)
    assert res["to_draft"] == 1
    after = (await orch.get_ledger_entries(REQ))[0]
    assert after["status"] == "draft"
    assert set(after["evidence_sides"].keys()) == {CB_ORDER}
    # 文档同步重渲染：表格与清单不能还写着「已确认」
    st = await orch.get_ledger_state(REQ)
    assert "| 已确认 |" not in st["draft_content"]


async def test_rejudge_keeps_human_adjudicated_confirmed():
    orch = make_orchestrator()
    _freeze(orch)
    entries = [_legacy_entry("C-1", confirmation="人工接受对端未验证")]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="confirmed", entries=entries,
                   draft_content=render_ledger_doc(entries), revision=3)
    res = await orch.rejudge_interaction_ledger(REQ, dry_run=False, propagate=False)
    assert res["changed"] == []
    assert (await orch.get_ledger_entries(REQ))[0]["status"] == "confirmed"


async def test_rejudge_dry_run_does_not_write():
    orch = make_orchestrator()
    _freeze(orch)
    entries = [_legacy_entry("C-1")]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="confirmed", entries=entries,
                   draft_content=render_ledger_doc(entries), revision=5)
    res = await orch.rejudge_interaction_ledger(REQ, dry_run=True)
    assert res["to_draft"] == 1
    assert (await orch.get_ledger_entries(REQ))[0]["status"] == "confirmed"


# ---------------------------------------------------------------------------
# 多库可见性：疑似重复 / 系统对覆盖
# ---------------------------------------------------------------------------
def _pair(a: str, b: str) -> list:
    return sorted([a, b])


def test_suspect_duplicates_flags_same_interaction_in_two_wording():
    """C-1（Kafka topic）与 C-4（DTO 回调）其实是同一条「支付结果通知」。"""
    entries = [
        {"id": "C-1", "iface": "Kafka topic: tpay_payment_syn_oms（INotifyService.synPaymentResult）",
         "detail": "字段：mchId/outTradeNo/payAmount/resultState；方向：支付系统 → 订单系统；时机：渠道支付成功后通知",
         "systems": _pair(CB_ORDER, CB_PAY), "caller_id": CB_PAY, "callee_id": CB_ORDER},
        {"id": "C-4", "iface": "PayResultRequestDto（支付结果回调）",
         "detail": "字段：orderId/tradeNo/payStatus/payAmount；方向：支付系统 → 订单系统；时机：支付结果回调",
         "systems": _pair(CB_ORDER, CB_PAY), "caller_id": CB_PAY, "callee_id": CB_ORDER},
        {"id": "C-5", "iface": "queryOrderPaymentResult（支付结果查询）",
         "detail": "字段：orderId/rrn；方向：订单系统 → 支付系统；时机：支付超时主动查询",
         "systems": _pair(CB_ORDER, CB_PAY), "caller_id": CB_ORDER, "callee_id": CB_PAY},
    ]
    suspects = suspect_duplicates(entries)
    pairs = {(s["a"], s["b"]) for s in suspects}
    assert pairs == {("C-1", "C-4")}
    assert suspects[0]["shared"]


def test_coverage_lists_zero_pairs_without_blocking():
    orch_entries = [
        {"caller_id": CB_ORDER, "callee_id": CB_PAY, "status": "confirmed"},
        {"caller_id": CB_ORDER, "callee_id": CB_PAY, "status": "draft"},
    ]
    binds = [{"id": CB_ORDER, "name": "订单系统"}, {"id": CB_PAY, "name": "支付系统"}]
    rows = system_pair_coverage(orch_entries, binds)
    by = {(r["caller_id"], r["callee_id"]): r for r in rows}
    assert by[(CB_ORDER, CB_PAY)]["total"] == 2
    assert by[(CB_ORDER, CB_PAY)]["confirmed"] == 1
    assert by[(CB_ORDER, CB_PAY)]["pending"] == 1
    # 反向零契约也要列出来（可能是漏调研，需要人看，但不拦门禁）
    assert by[(CB_PAY, CB_ORDER)]["total"] == 0


# ---------------------------------------------------------------------------
# 读回侧：存量条目没有 evidence_sides 时的补算与「旧口径确认」识别
# ---------------------------------------------------------------------------
def test_decorate_fills_sides_for_legacy_entry_with_both_paths():
    """旧口径入库的条目没有 evidence_sides，读回必须按当前代码事实补算。

    不补的话 `contract_confidence` 恒为 single_side，连「两条路径都真实存在」的条目
    也会被标成「单侧待确认」——徽标与正文事实相反，用户会以为台账在乱报。
    """
    from conftest import BINDINGS
    from forge.stage_ledger import decorate_entry

    legacy = _legacy_entry("C-1", evidence=[ORDER_CLIENT, PAY_CONTROLLER])
    legacy["detail"] = f"字段：orderNo；方向：订单系统 → 支付系统；证据：{ORDER_CLIENT}、{PAY_CONTROLLER}"
    assert "evidence_sides" not in legacy
    out = decorate_entry(legacy, {CB_ORDER, CB_PAY}, BINDINGS)
    assert set(out["evidence_sides"].keys()) == {CB_ORDER, CB_PAY}
    assert out["confidence"] == "both_sides_code"
    assert out["both_sides_code"] is True
    assert out["rejudge_needed"] is False
    assert out["missing"] == []
    # 不改原对象（读侧补算是展示层行为，不能污染缓存里的条目）
    assert "evidence_sides" not in legacy


def test_decorate_flags_legacy_auto_confirmed_for_rejudge():
    """状态=已确认、但无双方代码、也无人工背书 → 旧口径遗留，标 rejudge_needed。"""
    from conftest import BINDINGS
    from forge.stage_ledger import decorate_entry

    out = decorate_entry(_legacy_entry("C-1"), {CB_ORDER, CB_PAY}, BINDINGS)
    assert out["status"] == "confirmed"     # 不造第四状态：状态仍由重判去改
    assert out["confidence"] == "single_side"
    assert out["rejudge_needed"] is True


def test_confirmed_with_human_backing_is_adjudicated():
    """有人工背书（confirmation）才算「人工裁决」，且不再需要校准。"""
    from conftest import BINDINGS
    from forge.stage_ledger import decorate_entry

    entry = _legacy_entry("C-1", confirmation="已与支付团队当面确认")
    out = decorate_entry(entry, {CB_ORDER, CB_PAY}, BINDINGS)
    assert out["confidence"] == "adjudicated"
    assert out["rejudge_needed"] is False


def test_missing_phrases_external_system_as_human_confirm():
    """外部系统（ext:）不可能有代码，缺口措辞必须是「需人工确认」而不是「侧代码依据」。"""
    from forge.stage_ledger import contract_missing

    ext = "ext:ff906e"
    entry = _legacy_entry("C-2", callee="冶商平台", callee_id=ext,
                          systems=sorted([CB_ORDER, CB_PAY, ext]),
                          pair=sorted([CB_ORDER, ext]),
                          evidence_sides={CB_ORDER: [ORDER_CLIENT]})
    missing = contract_missing(entry)
    assert any("外部系统" in m and "人工确认" in m for m in missing)
    assert not any("「冶商平台」侧代码依据" in m for m in missing)


def test_suspect_duplicate_reason_has_no_path_noise():
    """疑似重复的理由不能是 com/java/main 这类目录名——那是仓库结构不是契约特征。

    真实事故：C-1/C-4 被标成疑似重复，理由写作「重叠：com、java、main、oms」，
    这种提示没人会信。目录名必须被剥掉（文件名主干保留）。
    """
    entries = [
        {"id": "C-1", "iface": "Kafka topic: tpay_payment_syn_oms",
         "detail": ("字段：mchId/payAmount；证据："
                    "a/src/main/java/com/jy/payment/service/notify/kafka/KafkaSynService.java"),
         "systems": _pair(CB_ORDER, CB_PAY), "caller_id": CB_PAY, "callee_id": CB_ORDER},
        {"id": "C-4", "iface": "PayResultRequestDto（支付结果回调）",
         "detail": ("字段：orderId/payAmount；证据："
                    "a/src/main/java/com/jy/payment/service/notify/PayResultService.java"),
         "systems": _pair(CB_ORDER, CB_PAY), "caller_id": CB_PAY, "callee_id": CB_ORDER},
    ]
    suspects = suspect_duplicates(entries)
    assert {(s["a"], s["b"]) for s in suspects} == {("C-1", "C-4")}
    shared = set(suspects[0]["shared"])
    assert not ({"com", "java", "main", "src", "jy", "payment"} & shared)
    # 真正该留的特征词（文件名主干派生）仍在
    assert "payamount" in shared


def test_rejudge_warns_when_binding_has_no_local_path():
    """绑定库没有本地目录时结果不可信——重判摘要必须显式说出来。"""
    from forge.stage_ledger import render_ledger_doc as _render

    binds = [{"id": CB_ORDER, "name": "订单系统", "local_path": ""},
             {"id": CB_PAY, "name": "支付系统", "local_path": "/tmp/definitely-not-exists-pay"}]
    orch = make_orchestrator(bindings=binds)
    _freeze(orch)
    entries = [_legacy_entry("C-1", evidence=[ORDER_CLIENT, PAY_CONTROLLER])]
    orch.state.put(LEDGER_STAGE_ID, "", "", status="confirmed", entries=entries,
                   draft_content=_render(entries), revision=1)
    res = asyncio.run(orch.rejudge_interaction_ledger(REQ, dry_run=True))
    assert set(res["cannot_verify"]) == {"订单系统", "支付系统"}
    assert "补齐代码库本地路径" in res["note"]


# ---------------------------------------------------------------------------
# 系统名一律取自绑定信息（仓库名作别名）
# ---------------------------------------------------------------------------
def test_binding_display_name_prefers_name_then_repo():
    from forge.stage_ledger import binding_display_name, binding_repo_name

    named = {"name": "支付系统", "git_url": "http://git.e.cn/pay/t-payment.git",
             "local_path": "/w/t-payment"}
    assert binding_repo_name(named) == "t-payment"
    assert binding_display_name(named) == "支付系统"     # 有 name 用 name（用户定）

    unnamed = {"name": "", "git_url": "git@e.cn:group-order/jy-base-oms.git"}
    assert binding_display_name(unnamed) == "jy-base-oms"   # name 空才回退仓库名

    path_only = {"local_path": "/Users/x/workspace/t-payment"}
    assert binding_display_name(path_only) == "t-payment"


def test_direction_accepts_repo_name_as_alias_and_uses_binding_name():
    """research 写仓库名（t-payment）也要落到绑定上，且落库名称用绑定的 name。"""
    from conftest import BINDINGS
    from forge.stage_ledger import parse_declared_direction

    detail = "字段：orderNo；方向：order → pay"
    d = parse_declared_direction(detail, {"id": CB_ORDER, "name": "订单系统"}, BINDINGS)
    assert d["caller_id"] == CB_ORDER and d["callee_id"] == CB_PAY
    # 名称不采原文（order / pay 是夹具绑定的仓库名），取绑定展示名
    assert d["caller"] == "订单系统" and d["callee"] == "支付系统"


def test_entry_names_come_from_binding_not_research_text():
    """入账时 source / peer 名称都取绑定信息，模型自造的叫法不进台账。"""
    from conftest import BINDINGS
    from forge.stage_ledger import parse_interaction_entries

    doc = """## 二、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 支付中心 | 字段：orderNo；方向：支付中心 → 订单中心；证据：order-core/src/main/java/com/x/order/client/PayClient.java |
"""
    entries = parse_interaction_entries(doc, {"id": CB_ORDER, "name": "订单系统"}, BINDINGS)
    assert entries, "该行应能入账"
    e = entries[0]
    assert e["source"] == "订单系统"          # 取绑定 name，不用「订单中心」
    assert {e["caller"], e["callee"]} <= {"订单系统", "支付系统"}


# ---------------------------------------------------------------------------
# 接口身份是否决性证据：请求连接 / topic / 类.方法 明确不同 → 不是同一条交互
# ---------------------------------------------------------------------------
def _iface_entry(eid: str, iface: str, detail: str) -> dict:
    return {"id": eid, "iface": iface, "detail": detail,
            "systems": _pair(CB_ORDER, CB_PAY),
            "caller_id": CB_ORDER, "callee_id": CB_PAY}


def test_different_endpoints_are_not_suspect_duplicates():
    """真实误报：`POST /pay/pos` 与 `POST /trade/sync` 字段高度重合，但请求连接不同。

    同一对系统的两个端点天然共用 mchId / outTradeNo / shopId 这些字段，光看词重叠必然
    误报。接口身份（路径）明确不同就是「不是同一条交互」的确证，必须先否决。
    """
    shared = "字段：mchId/outTradeNo/shopId/payAmount；方向：订单系统 → 支付系统"
    entries = [
        _iface_entry("C-1", "POST /pay/pos (PosPayController.posPay)", shared + "；时机：POS 刷卡下单"),
        _iface_entry("C-2", "POST /trade/sync (TradeSyncController.tradeInfoSync)", shared + "；时机：交易同步"),
    ]
    assert suspect_duplicates(entries) == []


def test_same_endpoint_different_wording_is_still_suspected():
    """归一化后同一条路径必须仍能给出提示（网关前缀 / 路径变量写法差异不算不同端点）。"""
    detail = "字段：orderId/payAmount；方向：订单系统 → 支付系统；时机：POS 提交订单"
    entries = [
        _iface_entry("C-1", "POST /api/v1/pay/pos", detail),
        _iface_entry("C-2", "POST /pay/pos/{orderId}", detail),
    ]
    suspects = suspect_duplicates(entries)
    assert [(s["a"], s["b"]) for s in suspects] == [("C-1", "C-2")]


def test_iface_identity_normalizes():
    from forge.stage_ledger import iface_identity, ifaces_compatible

    assert iface_identity("POST /pay/pos (PosPayController.posPay)") == ("rest", "pay/pos")
    assert iface_identity("POST /api/v1/pay/pos") == ("rest", "pay/pos")
    # MQ 键只做大小写归一，**保留分隔符**（行为变更 2026-12-06）：
    # `order.paid` / `order_paid` / `orderpaid` 是三个不同 topic，抹平会让代码里消费
    # 其中一个被台账的另一个「覆盖」，漏写清单静默少一条。宽松键只用于候选生成
    # （`flow.blocking_key`）。
    assert iface_identity("Kafka topic: tpay_payment_syn_oms") == ("mq", "tpay_payment_syn_oms")
    assert iface_identity("Kafka topic: TPAY_PAYMENT_SYN_OMS") == ("mq", "tpay_payment_syn_oms")
    assert not ifaces_compatible("Kafka topic: order.paid", "Kafka topic: order_paid")
    assert ifaces_compatible("Kafka topic: Order.Paid", "Kafka topic: order.paid")
    assert iface_identity("PosPayController.posPay") == ("rpc", "pospaycontroller.pospay")
    assert iface_identity("TPosPayRequest（支付请求）") == ("", "")

    # 不同端点 / 不同 topic / 同类不同方法 → 否
    assert not ifaces_compatible("POST /pay/pos", "POST /trade/sync")
    assert not ifaces_compatible("Kafka topic: a.b.paid", "Kafka topic: a.b.sync")
    assert not ifaces_compatible("PosPayController.posPay", "PosPayController.queryPos")
    # 同步调用 vs 消息 → 否（一次调用与一条消息不是一个对象）
    assert not ifaces_compatible("POST /pay/pos", "Kafka topic: a.b.paid")
    # 任一侧识别不出 → 不否决；REST ↔ RPC 是同一端点的两种写法 → 不否决
    assert ifaces_compatible("TPosPayRequest（支付请求）", "POST /pay/pos")
    assert ifaces_compatible("POST /pay/pos", "PosPayController.posPay")


def test_merge_never_merges_different_endpoints():
    """字面极像但确属不同端点的两条契约，不能被近邻匹配并成一条。

    `POST /pay/pos` 与 `POST /pay/posv2` 归一化后相似度 >0.9，旧逻辑会直接并进来——
    并错的后果是下游按 v1 的契约施工 v2 的接口。
    """
    from forge.stage_ledger import merge_entries

    detail = "字段：orderId；方向：订单系统 → 支付系统"
    prev = [{"id": "C-1", "iface": "POST /pay/pos", "detail": detail,
             "status": "draft", "version": 1,
             "source": "订单系统", "source_id": CB_ORDER,
             "peer": "支付系统", "peer_id": CB_PAY,
             "pair": _pair(CB_ORDER, CB_PAY), "systems": [CB_ORDER, CB_PAY],
             "caller": "订单系统", "caller_id": CB_ORDER,
             "callee": "支付系统", "callee_id": CB_PAY}]
    parsed = [{"iface": "POST /pay/posv2", "detail": detail,
               "source": "订单系统", "source_id": CB_ORDER,
               "peer": "支付系统", "peer_id": CB_PAY,
               "pair": _pair(CB_ORDER, CB_PAY), "systems": [CB_ORDER, CB_PAY],
               "caller": "订单系统", "caller_id": CB_ORDER,
               "callee": "支付系统", "callee_id": CB_PAY}]
    entries, changes, _serial = merge_entries(prev, {"C-1": "draft"}, parsed, 2)
    assert len(entries) == 2, "不同端点必须各成一条"
    assert changes["added"] == ["C-2"]
    assert entries[0]["version"] == 1, "既有条目不得被当作修订撞版本"


def test_iface_identity_does_not_swallow_fullwidth_bracket_note():
    """括号注不得被吃进路径键（真实误判：8 条候选全判「代码中查不到」）。

    research 正文常写成 `POST /api/trade/sync（TradeSyncController.tradeInfoSync）`——
    全角括号紧贴路径、中间没有空格。旧正则 `(/[^\\s]*)` 贪婪到下一个空白，于是归一化键
    变成 `trade/sync（tradesynccontroller.tradeinfosync`，拿去和代码里的 `@RequestMapping`
    比对必然不相等，真实存在的接口被整批判成杜撰。
    """
    from forge.stage_ledger import iface_identity

    assert iface_identity(
        "POST /api/trade/sync（TradeSyncController.tradeInfoSync）") == ("rest", "trade/sync")
    assert iface_identity("POST /api/pay/refund（RefundController）") == ("rest", "pay/refund")
    # 半角括号同样要剥（有些调研正文用英文括号）
    assert iface_identity("POST /api/pay/offline (PosPayController)") == ("rest", "pay/offline")
    # 路径变量仍归一成 *
    assert iface_identity("POST /pay/pos/{orderId}") == ("rest", "pay/pos/*")


def test_iface_identity_rejects_request_class_and_file_name():
    """`XxxRequest.pay()` / `XxxHandler.java` 不是接口身份，不能拿来判「不存在」。

    REST 契约的括号注常是「用哪个 SDK 请求类发起调用」，该请求类里只有 `getRequestPath`
    与字段，`pay` 方法在 SDK 的 client 上——按符号判决会把真实调用判成杜撰。
    """
    from forge.stage_ledger import iface_identity

    assert iface_identity("TPosPayRequest.pay()") == ("", "")
    assert iface_identity("TPosConfirmRequest.confirm()") == ("", "")
    assert iface_identity("OrderPosSubmitCompleteNoticeHandler.java") == ("", "")
    # Controller 仍是合法身份
    assert iface_identity("PosPayController.posPay") == ("rpc", "pospaycontroller.pospay")
