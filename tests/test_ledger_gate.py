"""跨系统交互契约台账：投影注入 / 门禁 / 文档往返 / 契约修订路由。

对应任务二验收：
  - A 确认 research 后账本有条目，B 的 plan 投影块可见（仅已确认条目）；
  - 条目为 draft/conflict 时，**接口提供方（被调方）** 的 plan 被门禁拦截并返回条目清单
    （{id, iface, status}；调用方不被对端接口的待确认项拦截，契约确认后经投影送达）；
  - 确认后放行；
  - 单库需求：无投影、门禁不生效；
  - 台账文档六列表头 / 争议 `|||` 的读写往返无损。
"""

import pytest

from forge.stage_gate import UpstreamPendingError
from forge.stage_ledger import (
    LEDGER_STAGE_ID,
    LEDGER_TABLE_HEADER,
    parse_ledger_rows,
    render_ledger_doc,
    render_ledger_projection,
    resync_ledger_table,
)

from conftest import (
    CB_ORDER,
    CB_PAY,
    REQ,
    RESEARCH_ORDER,
    make_orchestrator,
)


def _confirmed(entries):
    return [e for e in entries if e["status"] == "confirmed"]


# ---------------------------------------------------------------------------
# 投影
# ---------------------------------------------------------------------------
def test_projection_truncates_in_plan_but_not_design():
    long_detail = "入参 orderNo/amount，" + "字段映射" * 40
    entries = [{
        "id": "C-9", "iface": "POST /api/pay/deduct", "detail": long_detail,
        "status": "confirmed", "systems": [CB_PAY], "peer": "订单系统",
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
        "version": 1,
    }]
    plan_txt = render_ledger_projection(entries, CB_PAY, "plan")
    design_txt = render_ledger_projection(entries, CB_PAY, "design")
    build_txt = render_ledger_projection(entries, CB_PAY, "build")

    assert "- **[C-9]** POST /api/pay/deduct — 方向：订单系统 → 支付系统" in plan_txt
    assert "本系统为被调方" in plan_txt                      # 角色按本系统视角标注
    assert "…" in plan_txt and long_detail not in plan_txt     # research/plan 截断 120
    assert long_detail in design_txt                            # design 给全文
    assert long_detail in build_txt                             # build 给全文
    # 固定尾注：契约冲突不许静默绕开，须按「契约修订：[C-xx]」回流
    assert "契约修订：[C-xx]" in plan_txt
    assert "不得自行偏离" in design_txt


def test_projection_empty_when_no_entry():
    """无条目 / 无系统 → 空串（不输出残留标题），单库需求因此零感知。"""
    assert render_ledger_projection([], CB_PAY, "plan") == ""
    entries = [{"id": "C-1", "iface": "POST /x", "detail": "d", "status": "confirmed",
                "systems": [CB_PAY], "peer": "订单系统", "version": 1}]
    assert render_ledger_projection(entries, None, "plan") == ""
    # 只有未确认条目 → 同样为空（未拍板的契约不能当既成事实注入下游）
    draft = [dict(entries[0], status="draft")]
    assert render_ledger_projection(draft, CB_PAY, "plan") == ""


async def test_projection_visible_to_peer_after_ingest_and_confirm(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    entries = await orch.get_ledger_entries(REQ)
    by_iface = {e["iface"]: e for e in entries}
    # 只有「双方代码都佐证」的契约能直接投影：deduct / cancel 两侧路径都在各自仓库命中
    assert by_iface["POST /api/pay/deduct"]["status"] == "confirmed"
    assert by_iface["POST /api/pay/cancel"]["status"] == "confirmed"
    text = await orch.render_interaction_ledger(REQ, CB_PAY, "plan")
    assert f"**[{by_iface['POST /api/pay/deduct']['id']}]**" in text
    assert f"**[{by_iface['POST /api/pay/cancel']['id']}]**" in text
    # 单侧证据（refund 只给支付侧路径）与争议条目未闭环 → 不投影
    for iface in ("POST /api/pay/refund", "topic: order.paid"):
        assert f"**[{by_iface[iface]['id']}]**" not in text

    # 人工确认（单侧契约由被调方「支付系统」确认；争议由订单系统裁决）后 → 对端可见
    await orch.confirm_interaction_entry(
        REQ, by_iface["POST /api/pay/refund"]["id"], codebase_id=CB_PAY)
    await orch.confirm_interaction_entry(
        REQ, by_iface["topic: order.paid"]["id"],
        resolution="支付侧补齐 tradeNo，按 tradeNo 去重，至少一次投递",
        codebase_id=CB_ORDER)
    text2 = await orch.render_interaction_ledger(REQ, CB_PAY, "plan")
    for iface in by_iface:
        assert f"**[{by_iface[iface]['id']}]**" in text2


# ---------------------------------------------------------------------------
# 门禁
# ---------------------------------------------------------------------------
async def test_gate_blocks_unclosed_then_allows_after_confirm(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)

    # 双方都报过且两侧代码都能佐证 → 自动闭环（deduct / cancel）；单侧证据的停在待确认，
    # 并按「契约归被调方」路由：refund 的被调方是支付系统。
    entries = await orch.get_ledger_entries(REQ)
    by_iface = {e["iface"]: e for e in entries}
    conflict = by_iface["topic: order.paid"]
    assert by_iface["POST /api/pay/deduct"]["status"] == "confirmed"
    assert by_iface["POST /api/pay/cancel"]["status"] == "confirmed"
    assert by_iface["POST /api/pay/refund"]["status"] == "draft"
    assert conflict["status"] == "conflict"

    gate_order = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate_order["ok"] is False
    # 结构化清单：{id, iface, status} + 方向 / 依据两项就绪标记（前端据此提示先补代码事实）
    assert {e["id"] for e in gate_order["entries"]} == {conflict["id"]}
    assert {"id", "iface", "status"} <= set(gate_order["entries"][0])
    assert all(e["direction_ok"] and e["evidence_ok"] for e in gate_order["entries"])
    assert all(e["status"] == "conflict" for e in gate_order["entries"])
    # 未闭环项同时以「待确认事项」形态给出，供前端复用同一套卡片
    assert all(it["stage"] == "interaction_ledger" for it in gate_order["items"])

    # 支付系统是被调方 → refund 由它确认；未确认前必须拦住它（旧口径会静默放行）
    gate_pay = await orch.check_ledger_gate(REQ, "plan", CB_PAY)
    assert gate_pay["ok"] is False
    assert {e["iface"] for e in gate_pay["entries"]} == {"POST /api/pay/refund"}

    # 确认后 → 两侧分别放行
    await orch.confirm_interaction_entry(
        REQ, by_iface["POST /api/pay/refund"]["id"], codebase_id=CB_PAY)
    assert (await orch.check_ledger_gate(REQ, "plan", CB_PAY))["ok"] is True

    await orch.confirm_interaction_entry(
        REQ, conflict["id"],
        resolution="支付侧补齐 tradeNo，按 tradeNo 去重，至少一次投递",
        codebase_id=CB_ORDER)
    assert (await orch.check_ledger_gate(REQ, "plan", CB_ORDER))["ok"] is True
    assert (await orch.check_ledger_gate(REQ, "design", CB_ORDER))["ok"] is True


async def test_gate_skips_stage_without_switch_and_research(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    # research 不检查（台账由 research 沉淀，鸡生蛋问题）；build 未开开关
    assert (await orch.check_ledger_gate(REQ, "research", CB_ORDER))["ok"] is True
    assert (await orch.check_ledger_gate(REQ, "build", CB_ORDER))["ok"] is True
    # review / test 同样未开
    assert (await orch.check_ledger_gate(REQ, "review", CB_ORDER))["ok"] is True


async def test_confirm_stage_returns_ledger_block_409_payload(seeded):
    """阶段确认侧的门禁：UpstreamPendingError 里带 interaction_ledger 条目清单，
    服务端据此返回 {code:409, blocked_by:"interaction_ledger", entries:[...]}。"""
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    orch.state.put("plan", CB_ORDER, "# 规划（订单系统）", status="draft")
    with pytest.raises(UpstreamPendingError) as ei:
        await orch.confirm_stage(REQ, "plan", codebase_id=CB_ORDER)
    ledger = ei.value.pending["interaction_ledger"]
    assert ledger["name"] == "跨系统交互契约"
    # 干净条目自动确认不拦门禁；仅未裁决的争议条目（topic: order.paid，归被调方订单系统）
    # 会出现在清单里
    conflict = next(e for e in await orch.get_ledger_entries(REQ)
                    if e["iface"] == "topic: order.paid")
    assert {e["id"] for e in ledger["entries"]} == {conflict["id"]}
    assert all("iface" in e and "status" in e for e in ledger["entries"])


# ---------------------------------------------------------------------------
# 文档往返
# ---------------------------------------------------------------------------
def test_ledger_doc_columns_and_roundtrip():
    entries = [{
        "id": "C-1", "iface": "topic: order.paid", "peer": "支付系统",
        "source": "订单系统", "systems": [CB_ORDER, CB_PAY],
        "caller": "支付系统", "caller_id": CB_PAY,
        "callee": "订单系统", "callee_id": CB_ORDER,
        "detail": "支付成功后发消息 ||| 改为轮询", "status": "conflict", "version": 2,
        "note": "两侧描述不一致",
    }]
    doc = render_ledger_doc(entries, requirement_name="跨系统支付改造", revision=1)
    header = "| " + " | ".join(LEDGER_TABLE_HEADER) + " |"
    assert LEDGER_TABLE_HEADER == ("ID", "对端系统", "接口/事件", "契约要点", "版本", "状态")
    assert header in doc

    rows = parse_ledger_rows(doc)
    assert rows["C-1"]["status"] == "conflict"
    assert rows["C-1"]["version"] == 2
    # 争议分隔符 `|||` 经转义往返后无损
    assert rows["C-1"]["detail"] == "支付成功后发消息 ||| 改为轮询"
    assert rows["C-1"]["direction"] == "支付系统 → 订单系统"


def test_resync_bumps_version_only_when_contract_changed():
    eid = "C-AA.BB.ORDE"
    doc = render_ledger_doc([{
        "id": eid, "iface": "POST /x", "peer": "支付系统", "source": "订单系统",
        "systems": [CB_ORDER, CB_PAY], "detail": "旧契约", "status": "draft", "version": 1,
    }], revision=1)
    # 用户勾选并在已确认章节填了自定义契约 → 版本 +1、状态已确认
    confirmed = doc.replace(f"- [ ] {eid}", f"- [x] {eid}").replace(
        "## 已确认事项", f"## 已确认事项\n\n- [x] {eid} 接口契约：订单系统 → 支付系统 · POST /x\n  - 确认：新契约")
    out = resync_ledger_table(confirmed)
    rows = parse_ledger_rows(out)
    assert rows[eid]["status"] == "confirmed"
    assert rows[eid]["version"] == 2
    assert rows[eid]["detail"] == "新契约"
    # 幂等：再跑一次不再涨版本
    assert resync_ledger_table(out) == out


# ---------------------------------------------------------------------------
# 「契约修订：[C-xx]」路由
# ---------------------------------------------------------------------------
async def test_contract_revision_item_routes_to_ledger_entry(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    deduct = next(e for e in await orch.get_ledger_entries(REQ)
                  if e["iface"] == "POST /api/pay/deduct")
    eid = deduct["id"]
    item_text = f"契约修订：[{eid}] 代码里扣款接口超时是 5s，与契约 3s 冲突"
    plan_md = (
        "# 规划（支付系统）\n\n## 待确认事项\n\n"
        f"- [ ] {item_text}\n"
        "  - 建议：以代码现状为准，把契约改为 5s\n"
    )
    orch.state.put("plan", CB_PAY, plan_md, status="draft")

    res = await orch.confirm_pending_item(
        REQ, "plan", item_text, confirmation_input="入参 orderNo/amount，超时 5s，失败需冲正",
        codebase_id=CB_PAY)

    assert res["ledger_entry"] == eid
    entry = next(e for e in await orch.get_ledger_entries(REQ) if e["id"] == eid)
    assert entry["status"] == "confirmed"
    assert entry["version"] == 2
    assert entry["detail"].startswith("入参 orderNo/amount，超时 5s，失败需冲正")
    assert "证据：" in entry["detail"]      # 裁决未重复粘贴依据时自动继承原契约的代码出处
    # 本阶段文档里的提议项同时闭环（否则 plan 会被自己的待确认项拦住）
    assert await orch.get_own_pending(REQ, "plan", CB_PAY) == []


async def test_single_codebase_confirm_pending_does_not_touch_ledger(single_orch):
    """单库需求：research 单条确认不产生台账、不改任何台账字段（零感知）。"""
    orch = single_orch
    research = RESEARCH_ORDER.replace(
        "## 三、业务影响范围",
        "## 待确认事项\n\n- [ ] 是否复用现有扣款接口\n  - 建议：复用\n\n## 三、业务影响范围")
    orch.state.put("research", CB_ORDER, research, status="draft")
    await orch.confirm_pending_item(REQ, "research", "是否复用现有扣款接口",
                                    codebase_id=CB_ORDER)
    assert await orch.get_ledger_state(REQ) == {}
