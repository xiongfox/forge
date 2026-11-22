"""跨系统契约台账：悬空条目过滤（Issue 1）+ 清空/删已确认后联动清理系统文档（Issue 2）。

Issue 1：对端系统未绑定代码库的「悬空」契约，不投影进任何系统报告、不拦门禁，
         仍作为事实源展示给人工（dangling=true）。
Issue 2：清空台账 / 删除已确认条目后，各绑定系统下游文档里已渲染的投影块与 `[C-xx]`
         待确认项一并摘除，保持文档与台账联动。
"""

import copy

from forge.stage_ledger import (
    LEDGER_STAGE_ID, STATUS_CONFIRMED, STATUS_DRAFT,
    render_ledger_projection, purge_ledger_from_document, parse_interaction_entries,
    _LIST_ITEM_RE,
)
from forge.stage_config import RESEARCH_STAGE_ID
from conftest import seed_downstream

REQ = "requirements:utreq"
CB_ORDER = "requirement_codebases:aa"     # 订单系统（已绑定）
CB_PAY = "requirement_codebases:bb"       # 支付系统（已绑定）
CB_BALANCE = "requirement_codebases:zzz"  # 余额系统（未绑定 —— 制造悬空）


def _entry(eid, iface, peer_id, peer_name, systems, status):
    return {
        "id": eid, "iface": iface, "detail": f"{iface} 契约要点",
        "source": "支付系统", "source_id": CB_PAY,
        "peer": peer_name, "peer_id": peer_id, "systems": systems,
        "status": status, "version": 1,
    }


def test_render_projection_excludes_dangling():
    """悬空条目（对端未绑定）不应出现在投影里；不传 bound_ids 时退化为不过滤。"""
    bound = {CB_ORDER, CB_PAY}
    e_bound = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_CONFIRMED)
    e_dangling = _entry("C-2", "POST /api/order/balance", CB_BALANCE, "余额系统", [CB_PAY, CB_BALANCE], STATUS_CONFIRMED)

    proj = render_ledger_projection([e_bound, e_dangling], codebase_id=CB_PAY, stage_id="plan", bound_ids=bound)
    assert "C-1" in proj and "C-2" not in proj

    # 不传 bound_ids（纯函数测试 / 不感知绑定）应保留全部
    proj2 = render_ledger_projection([e_bound, e_dangling], codebase_id=CB_PAY, stage_id="plan")
    assert "C-2" in proj2


async def test_get_entries_marks_dangling(orch):
    """get_ledger_entries 应标注 dangling：对端不在绑定集合内即悬空。"""
    e_bound = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_CONFIRMED)
    e_dangling = _entry("C-2", "POST /api/order/balance", CB_BALANCE, "余额系统", [CB_PAY, CB_BALANCE], STATUS_CONFIRMED)
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e_bound, e_dangling])

    entries = {e["id"]: e for e in await orch.get_ledger_entries(REQ)}
    assert entries["C-1"]["dangling"] is False
    assert entries["C-2"]["dangling"] is True


async def test_gate_excludes_dangling(orch):
    """门禁（未闭环项）应排除悬空条目，避免需求被永远无法确认的契约卡住。"""
    # C-2 未确认（draft）且对端未绑定 —— 不应拦门禁
    e_bound = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_CONFIRMED)
    e_dangling = _entry("C-2", "POST /api/order/balance", CB_BALANCE, "余额系统", [CB_PAY, CB_BALANCE], STATUS_DRAFT)
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e_bound, e_dangling])

    items = await orch.ledger_unclosed_items(REQ, CB_PAY)
    ids = {i["entry_id"] for i in items}
    assert "C-2" not in ids      # 悬空条目不拦门禁
    # 但同系统的真实未闭环条目（若有）仍应拦；此处只有悬空项 → 列表为空
    assert ids == set()


async def test_gate_blocks_real_unclosed_not_dangling(orch):
    """对照组：真实（对端已绑定）的未闭环条目仍要拦门禁。"""
    e_bound_draft = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_DRAFT)
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e_bound_draft])
    items = await orch.ledger_unclosed_items(REQ, CB_PAY)
    assert any(i["entry_id"] == "C-1" for i in items)


async def test_render_interaction_ledger_method_skips_dangling(orch):
    """render_interaction_ledger（带 bound_ids 获取）应跳过悬空条目。"""
    e_bound = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_CONFIRMED)
    e_dangling = _entry("C-2", "POST /api/order/balance", CB_BALANCE, "余额系统", [CB_PAY, CB_BALANCE], STATUS_CONFIRMED)
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e_bound, e_dangling])

    proj = await orch.render_interaction_ledger(REQ, CB_PAY, "plan")
    assert "C-1" in proj and "C-2" not in proj


# ---------------------------------------------------------------------------
# Issue 2：文档联动清理
# ---------------------------------------------------------------------------
SAMPLE_DOC = """# 规划（支付系统）

# 跨系统交互契约台账（已确认，跨系统唯一事实源，直接采用）

- **[C-1]** POST /api/pay/deduct — 方向：订单系统 → 支付系统 — 字段：orderNo/amount
- **[C-2]** POST /api/order/balance — 方向：支付系统 → 余额系统 — 查询余额

以上契约已与对端系统对齐，直接采用，不得自行偏离。每条方向均按「调用方 → 被调方」声明。

## 待确认事项

- [ ] 确认：[C-2] 余额查询契约待补充字段
- [ ] 订单创建幂等校验

## 已确认事项

- [x] 确认：[C-1] 扣款契约
"""


def test_purge_removes_projection_block_and_c_items():
    out = purge_ledger_from_document(SAMPLE_DOC)
    # 投影块标题被摘除
    assert "跨系统交互契约台账（已确认" not in out
    # 投影块里的条目行被摘除
    assert "POST /api/pay/deduct" not in out
    assert "POST /api/order/balance" not in out
    # 待确认事项里 ledger 衍生的 [C-2] 行被摘除，但业务项保留
    assert "余额查询契约待补充字段" not in out
    assert "订单创建幂等校验" in out
    # 已确认事项里 ledger 衍生的 [C-1] 行被摘除
    assert "扣款契约" not in out
    # 阶段标题保留
    assert "# 规划（支付系统）" in out
    assert "## 待确认事项" in out
    assert "## 已确认事项" in out


def test_purge_idempotent_on_clean_doc():
    out = purge_ledger_from_document("# 纯业务文档\n\n## 待确认事项\n\n- [ ] 普通项\n")
    assert "普通项" in out
    # 再跑一次应不变
    assert purge_ledger_from_document(out) == out


def test_purge_handles_missing_tail_anchor():
    """文档被手工改动、尾注缺失时，删到下一个标题为止，不误删后续章节。"""
    doc = ("# 跨系统交互契约台账（已确认，跨系统唯一事实源，直接采用）\n\n"
           "- **[C-1]** 某契约\n\n"
           "## 后续真实章节\n\n正文内容\n")
    out = purge_ledger_from_document(doc)
    assert "某契约" not in out
    assert "## 后续真实章节" in out
    assert "正文内容" in out


async def test_reset_purges_system_docs(orch):
    """清空台账应联动清理各绑定系统下游文档中的投影块，并返回清理计数。"""
    seed_downstream(orch)  # research/plan/build 各系统一份
    # 给支付系统 plan / build 注入投影块（模拟已渲染）
    for stage in ("plan", "build"):
        rec = orch.state.records[(stage, CB_PAY)]
        rec["draft_content"] = "# 支付系统" + stage + "\n\n" + SAMPLE_DOC
        rec["confirmed_content"] = rec["draft_content"]
    # 台账含一条已确认契约（C-1）+ 一条悬空（C-2）
    e_bound = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_CONFIRMED)
    e_dangling = _entry("C-2", "POST /api/order/balance", CB_BALANCE, "余额系统", [CB_PAY, CB_BALANCE], STATUS_CONFIRMED)
    orch.state.put(LEDGER_STAGE_ID, "", "ledger-doc", status=STATUS_CONFIRMED,
                   entries=[e_bound, e_dangling])

    res = await orch.reset_interaction_ledger(REQ, operator="human")
    assert res["cleared"] is True
    assert res["total"] == 0
    assert res["purged_docs"] >= 1   # 至少支付系统的 plan/build 被清

    # 被清理的文档不再含投影块标题
    for stage in ("plan", "build"):
        rec = orch.state.records[(stage, CB_PAY)]
        assert "跨系统交互契约台账（已确认" not in (rec.get("draft_content") or "")
        assert "跨系统交互契约台账（已确认" not in (rec.get("confirmed_content") or "")


async def test_delete_confirmed_entry_purges_system_docs(orch):
    """删除已确认条目 → 下游文档投影被摘除（删除是废弃一条已对齐的契约）。"""
    seed_downstream(orch)
    for stage in ("plan", "build"):
        rec = orch.state.records[(stage, CB_PAY)]
        rec["draft_content"] = "# 支付系统" + stage + "\n\n" + SAMPLE_DOC
        rec["confirmed_content"] = rec["draft_content"]
    e_bound = _entry("C-1", "POST /api/pay/deduct", CB_ORDER, "订单系统", [CB_PAY, CB_ORDER], STATUS_CONFIRMED)
    orch.state.put(LEDGER_STAGE_ID, "", "ledger-doc", status=STATUS_CONFIRMED, entries=[e_bound])

    res = await orch.remove_interaction_entry(REQ, "C-1", allow_confirmed=True)
    assert res["was_confirmed"] is True
    assert res["purged_docs"] >= 1
    for stage in ("plan", "build"):
        rec = orch.state.records[(stage, CB_PAY)]
        assert "跨系统交互契约台账（已确认" not in (rec.get("draft_content") or "")


# ---------------------------------------------------------------------------
# 回归保护：_LIST_ITEM_RE 被重名覆盖曾导致 list-path 解析崩溃
# （TypeError: object of type 'NoneType' has no len()，发生在 parse_interaction_entries
#  line 548 的 `len(m.group(1))` —— 覆盖后的正则只有 0/1 个捕获组，group(1)/group(2) 为 None）
# ---------------------------------------------------------------------------
def test_list_item_regex_has_two_groups():
    r"""直接锁住 _LIST_ITEM_RE 的捕获组数：parse 的列表通路依赖 (缩进, 内容) 两组。
    若被改成单可选组（如 `^\s*[-*]\s*(\[[ xX]\])?`），此断言会立刻失效告警。"""
    assert _LIST_ITEM_RE.groups == 2, (
        f"_LIST_ITEM_RE 应含两组捕获组(缩进+内容)，实际 {_LIST_ITEM_RE.groups}")
    # 顶层列表项：缩进 ""、内容 "POST /api/x"
    m = _LIST_ITEM_RE.match("- POST /api/pay/deduct")
    assert m and m.group(1) == "" and "POST /api/pay/deduct" in (m.group(2) or "")
    # 缩进两格的子项：缩进 "  "（len=2），用于判断缩进 > 2 时跳过
    m2 = _LIST_ITEM_RE.match("  - 字段 orderNo/amount")
    assert m2 and m2.group(1) == "  "


def test_parse_interaction_entries_list_path_no_crash():
    """解析「列表型」交互章节（非表格）必须正常入账、不抛 TypeError。
    这条路径直接走 line 547 的 `_LIST_ITEM_RE.match` + `len(m.group(1))`，
    正是当初正则被覆盖崩溃的位置。"""
    doc = (
        "## 跨系统接口契约\n\n"
        "- POST /api/pay/deduct：方向 订单系统 → 支付系统；字段 orderNo/amount\n"
        "- POST /api/order/balance：方向 支付系统 → 订单系统；查询余额\n"
    )
    source = {"id": CB_PAY, "name": "支付系统"}
    bindings = [
        {"id": CB_PAY, "name": "支付系统"},
        {"id": CB_ORDER, "name": "订单系统"},
    ]
    # 不应抛出异常（历史上会抛 TypeError: object of type 'NoneType' has no len()）
    entries = parse_interaction_entries(doc, source, bindings)
    assert isinstance(entries, list)
    assert len(entries) >= 2
    # 对端应解析为订单系统（两系统绑定时，唯一的另一个即对端）
    assert all(e.get("peer_id") == CB_ORDER for e in entries)
    assert all(e.get("iface") for e in entries)


# ---------------------------------------------------------------------------
# 待确认项归属规则：待确认只落「被调方」（接口提供方），调用方不背对端的接口
# ---------------------------------------------------------------------------
def _dir_entry(eid, caller_id, caller_name, callee_id, callee_name,
               status=STATUS_DRAFT, iface="POST /api/order/balance"):
    """带完整方向字段的条目（归属规则以 callee_id 为准）。"""
    return {
        "id": eid, "iface": iface, "detail": f"{iface} 契约要点",
        "source": caller_name, "source_id": caller_id,
        "peer": callee_name, "peer_id": callee_id,
        "systems": [caller_id, callee_id],
        "caller": caller_name, "caller_id": caller_id,
        "callee": callee_name, "callee_id": callee_id,
        "status": status, "version": 1,
    }


async def test_pending_item_owned_by_callee_not_caller(orch):
    """支付系统 → 订单系统 的余额查询契约（接口由订单系统提供）：
    待确认项只落在订单系统（被调方），不出现在调用方支付系统的待确认清单。"""
    e = _dir_entry("C-3", CB_PAY, "支付系统", CB_ORDER, "订单系统")
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e])

    # 调用方（支付系统）不背对端的接口契约
    assert await orch.ledger_unclosed_items(REQ, CB_PAY) == []
    # 接口提供方（订单系统）持有待确认项
    items = await orch.ledger_unclosed_items(REQ, CB_ORDER)
    assert [i["entry_id"] for i in items] == ["C-3"]
    # impact 面向提供方表述：确认后调用方按此实现
    assert "支付系统" in items[0]["impact"]


async def test_pending_item_undirected_attributed_to_both(orch):
    """方向未标注（无法判定接口提供方）→ 退回两端都归属（宁多勿漏）。"""
    e = _dir_entry("C-7", CB_PAY, "支付系统", CB_ORDER, "订单系统")
    for k in ("caller", "caller_id", "callee", "callee_id"):
        e.pop(k, None)
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e])

    assert len(await orch.ledger_unclosed_items(REQ, CB_PAY)) == 1
    assert len(await orch.ledger_unclosed_items(REQ, CB_ORDER)) == 1


async def test_gate_blocks_provider_not_caller(orch):
    """门禁全链路（plan）：调用方（支付系统）放行，接口提供方（订单系统）被拦。

    前提是台账已定稿（两个系统都调研过）——否则拦的理由是「还没定稿」，与「条目未闭环」
    无关（见 `check_ledger_gate` 的时序闸门）。这里显式铺上两侧 research 已确认。
    """
    for cb in (CB_ORDER, CB_PAY):
        orch.state.put("research", cb, "# 调研\n\n（本用例只关心门禁归属）", status="confirmed")
    e = _dir_entry("C-3", CB_PAY, "支付系统", CB_ORDER, "订单系统")
    orch.state.put(LEDGER_STAGE_ID, "", "doc", status=STATUS_DRAFT, entries=[e])

    gate_pay = await orch.check_ledger_gate(REQ, "plan", CB_PAY)
    gate_order = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate_pay.get("ok") is True
    assert gate_order.get("ok") is False
    assert any(x.get("id") == "C-3" for x in (gate_order.get("entries") or []))

