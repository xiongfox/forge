"""回归测试：台账条目确认后，「已确认事项」抽取不应把一条实体条目拆成多条。

背景（bug）：台账条目块含缩进子行 `- 代码依据：` / `- 方向：`，而 `extract_confirmed_items`
只识别 建议/影响/需输入/确认/决策意见 子键；其余缩进子行掉进通用兜底，被当成新的独立已确认事项
—— 一条实体条目会被拆成多张已确认卡片（主项 + 代码依据 + 方向 = 3 条）。
修复后兜底只匹配顶层（无缩进）列表项。
"""

from forge.stage_ledger import (
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
    render_ledger_doc,
)
from forge.stage_pending import StagePendingMixin


def _entries(ids, status=STATUS_DRAFT):
    return [
        {
            "id": i,
            "iface": "PayDeduct",
            "detail": "orderNo/amount",
            "evidence": ["a/B.java:PayDeductReq"],
            "status": status,
            "caller": "订单系统",
            "callee": "支付系统",
            "source_id": "cb-order",
            "peer_id": "cb-pay",
        }
        for i in ids
    ]


def test_single_confirmed_entry_not_split():
    """单条确认后 confirmed_items 必须等于 1（不能是 3）。"""
    entries = _entries(["C-1"])
    entries[0]["status"] = STATUS_CONFIRMED
    entries[0]["confirmation"] = "按 C-1 契约实现"
    doc = render_ledger_doc(entries, requirement_name="R", revision=1)
    items = StagePendingMixin.extract_confirmed_items(doc)
    assert len(items) == 1, f"确认单条却抽出 {len(items)} 条：{[it['text'] for it in items]}"


def test_mixed_entries_counts():
    """2 待确认 + 1 已确认 + 1 争议：confirmed=1，pending=3。"""
    entries = _entries(["C-1", "C-2", "C-3", "C-4"])
    entries[2]["status"] = STATUS_CONFIRMED
    entries[3]["status"] = STATUS_CONFLICT
    doc = render_ledger_doc(entries, requirement_name="R", revision=2)
    confirmed = StagePendingMixin.extract_confirmed_items(doc)
    pending = StagePendingMixin.extract_pending_items(doc)
    assert len(confirmed) == 1, confirmed
    # 待确认章节：C-1 / C-2 / C-4(争议) = 3 条
    assert len(pending) == 3, pending


def test_all_confirmed_counts():
    """全部确认后 confirmed_items 必须等于条目数（每条 1 张卡，不拆分）。"""
    entries = _entries(["C-1", "C-2", "C-3"])
    for e in entries:
        e["status"] = STATUS_CONFIRMED
    doc = render_ledger_doc(entries, requirement_name="R", revision=3)
    items = StagePendingMixin.extract_confirmed_items(doc)
    assert len(items) == 3, items


def test_confirmed_item_text_is_entry_not_subline():
    """已确认卡片的 text 必须是条目主项，不能是「代码依据 / 方向」子行。"""
    entries = _entries(["C-1"])
    entries[0]["status"] = STATUS_CONFIRMED
    entries[0]["confirmation"] = "按 C-1 契约实现"
    doc = render_ledger_doc(entries, requirement_name="R", revision=1)
    items = StagePendingMixin.extract_confirmed_items(doc)
    assert len(items) == 1
    assert "C-1 接口契约" in items[0]["text"]
    assert "代码依据" not in items[0]["text"]
    assert "方向" not in items[0]["text"]
