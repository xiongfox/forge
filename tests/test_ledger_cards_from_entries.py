"""回归测试：台账「已确认 / 待确认卡片」必须以结构化条目为事实源，一条实体条目 = 一张卡。

背景（bug）：早期 `confirmed_items` 由 `extract_confirmed_items(content)` 反解 markdown 得到，
一条实体条目块（主项 + 建议 / 代码依据 / 方向 / 影响 子行）会被拆成多张已确认卡片
——确认一条待确认事项后，「已确认」区冒出「决策意见 / 代码依据 / 方向」等多张卡。
修复后卡片数据直接由 `ledger_confirmed_cards` / `ledger_pending_cards` 从 `entries` 生成，
与 markdown 结构彻底解耦。
"""
import pytest


def _entries():
    return [
        {
            "id": "C-1", "iface": "balanceQuery",
            "detail": "字段：cardNo/cardSecret；方向：POS终端 → 订单系统；证据：docs/x.md",
            "evidence": ["docs/x.md"], "status": "confirmed",
            "caller": "POS终端", "callee": "订单系统",
            "source_id": "cb-pos", "peer_id": "cb-order", "peer": "订单系统",
            "confirmation": "",
        },
        {
            "id": "C-2", "iface": "deduct",
            "detail": "字段：orderNo/amount；方向：订单系统 → 支付系统；证据：pay/B.java",
            "evidence": ["pay/B.java"], "status": "draft",
            "caller": "订单系统", "callee": "支付系统",
            "source_id": "cb-order", "peer_id": "cb-pay", "peer": "支付系统",
        },
        {
            "id": "C-3", "iface": "refund",
            "detail": "字段：refundId；方向：支付系统 → 订单系统",
            "evidence": [], "status": "conflict",
            "caller": "支付系统", "callee": "订单系统",
            "source_id": "cb-pay", "peer_id": "cb-order", "peer": "订单系统",
        },
    ]


def test_confirmed_cards_one_per_entry():
    from forge.stage_ledger import ledger_confirmed_cards
    cards = ledger_confirmed_cards(_entries())
    assert len(cards) == 1, cards
    assert cards[0]["text"] == "C-1 接口契约：POS终端 → 订单系统 · balanceQuery"
    # 用户未填 confirmation → 决策意见沿用契约 detail
    assert cards[0]["decision"].startswith("字段：cardNo")


def test_pending_cards_one_per_entry():
    from forge.stage_ledger import ledger_pending_cards
    cards = ledger_pending_cards(_entries())
    # draft + conflict 都算未闭环，应各一张
    assert len(cards) == 2, cards
    texts = {c["text"] for c in cards}
    assert "C-2 接口契约：订单系统 → 支付系统 · deduct" in texts
    assert "C-3 接口契约【争议】：支付系统 → 订单系统 · refund" in texts


def test_confirmation_overrides_decision():
    from forge.stage_ledger import ledger_confirmed_cards
    entries = _entries()
    entries[0]["confirmation"] = "以订单侧余额接口为准"
    cards = ledger_confirmed_cards(entries)
    assert len(cards) == 1
    assert cards[0]["decision"] == "以订单侧余额接口为准"


def test_card_text_matches_markdown_main_line():
    """卡片 text 必须等于渲染出的 `- [x] <text>` 主项文案，否则前端回传 text 无法定位条目。"""
    from forge.stage_ledger import (
        ledger_confirmed_cards, render_ledger_doc, _pending_item_text, LEDGER_STAGE_ID,
    )
    entries = _entries()
    doc = render_ledger_doc(entries)
    for c in ledger_confirmed_cards(entries):
        # 文档里应存在一行 `- [x] <text>` 或 `- [ ] <text>` 与之精确对应
        assert any(line.strip() == f"- [x] {c['text']}" or line.strip() == f"- [ ] {c['text']}"
                   for line in doc.splitlines()), (c["text"], doc)
