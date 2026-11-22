"""相关性以**需求链路**为准（`ledger/chain.py`）。

真实案例（2026-11-17，用户原话「用系统交互台账来支撑跨系统契约」「需求一般是新功能，
在代码中不可能匹配到」）：`f50f55f4` 冶商购物卡支付，标题特征词（冶商 / 购物卡）
匹配不上支付侧那份写「订单系统 → 支付系统 /api/pay/sync」的契约——最核心的交互被判
「说不清」，而碰巧提了冶商的 POS 提单排在最前。判据只能是结构：research 声明的
`flow 冶商购物卡支付 = 线下POS → 订单系统 → 支付系统 → 冶商平台` 就是实现路径。
"""

from forge.ledger.chain import (
    chain_topo,
    entry_chain,
    merge_chains,
    parse_chains,
    summarize_chains,
)
from forge.ledger.scope import SCOPE_IN, SCOPE_OUT, SCOPE_UNKNOWN, apply_scope

BINDINGS = [
    {"id": "cb:order", "name": "订单系统", "local_path": "/w/jy-oms-pos"},
    {"id": "cb:pay", "name": "支付系统", "local_path": "/w/t_payment"},
]

ORDER_SIDE = "```\nflow 冶商购物卡支付 = POS终端 → 订单系统 → 冶商平台\n```\n"
PAY_SIDE = "```\nflow 冶商购物卡支付 = 线下POS → 订单系统 → 支付系统 → 冶商平台\n```\n"


def _entry(caller, caller_id, callee, callee_id, iface="POST /x", detail=""):
    return {"id": "C-1", "iface": iface, "detail": detail, "caller": caller,
            "caller_id": caller_id, "callee": callee, "callee_id": callee_id}


def _chains(*texts):
    out = []
    for text, src in zip(texts, (BINDINGS[0], BINDINGS[1])):
        out = merge_chains(out, parse_chains(text, BINDINGS, src))
    return out


def test_parse_chains_only_reads_declared_flows():
    """散文里的「A → B」不进链路：那是逐行措辞的副产物，当链路用等于把整章都当链路。"""
    text = ("余额查询链路为 POS终端 → 订单系统 → 冶商平台，详见下表。\n"
            + ORDER_SIDE)
    chains = parse_chains(text, BINDINGS, BINDINGS[0])
    assert len(chains) == 1
    assert chains[0]["nodes"] == ["POS终端", "订单系统", "冶商平台"]
    assert chains[0]["systems"] == ["cb:order"]


def test_merge_keeps_real_topologies_and_does_not_splice_them():
    """两侧写法合并成同一业务流，但拓扑取主变体——不能拼出「冶商平台 → 线下POS」这条假边。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    assert len(chains) == 1
    assert chain_topo(chains[0]) == "线下POS → 订单系统 → 支付系统 → 冶商平台"
    assert ["订单系统", "支付系统"] in chains[0]["edges"]
    assert ["冶商平台", "线下POS"] not in chains[0]["edges"]
    summary = summarize_chains(chains)[0]
    assert len(summary["variants"]) == 2 and summary["hops"] == 3


def test_contract_on_chain_is_in_scope_by_hop():
    """支付侧契约：文本里一个标题词都没有，但它在链路的第 2 跳上——这就是判据换成结构的意义。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    e = _entry("订单系统", "cb:order", "支付系统", "cb:pay",
               "POST /api/pay/sync（TradeSyncController.tradeInfoSync）")
    v = entry_chain(e, chains, BINDINGS)
    assert v["scope"] == SCOPE_IN
    assert v["hop"] == "2/3"
    assert "第 2/3 跳" in v["reason"]


def test_reverse_direction_still_on_chain():
    """通知类交互（支付系统 → 订单系统）与链路方向相反，仍在同一条边上。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    v = entry_chain(_entry("支付系统", "cb:pay", "订单系统", "cb:order",
                           "topic: PAY_RESULT_TOPIC / payment_notify"), chains, BINDINGS)
    assert v["scope"] == SCOPE_IN
    assert "方向与之相反" in v["reason"]


def test_external_end_of_chain_is_in_scope():
    """链路末端通向外部平台（冶商平台无代码库）：不能因为「对端未绑定」就折叠。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    v = entry_chain(_entry("订单系统", "cb:order", "外部", "ext:96b0a7"), chains, BINDINGS)
    assert v["scope"] == SCOPE_IN
    assert "外部系统" in v["reason"]


def test_same_edge_other_action_counts_as_in_scope():
    """同一条边上的其它业务动作（POS端 → 订单系统 的离线补同步）按用户口径「算相关」，
    不按业务动作做机器分辨——机器分不准，误杀代价更大。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    v = entry_chain(_entry("POS端", "ext:8233a0", "订单系统", "cb:order"), chains, BINDINGS)
    assert v["scope"] == SCOPE_IN


def test_bound_system_missing_from_chain_is_not_folded():
    """链路没声明到的一侧：可能是链路漏声明 → unknown（不折叠、只提示）。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    v = entry_chain(_entry("订单系统", "cb:order", "库存系统", "cb:stock"), chains, BINDINGS)
    assert v["scope"] == SCOPE_UNKNOWN
    assert "漏声明" in v["reason"]


def test_bound_but_off_chain_peer_is_unknown_not_out():
    """链路外延：一端在链路上、另一端是绑定系统但链路没写 → 保守判 unknown（不折叠）。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    v = entry_chain(_entry("订单系统", "cb:order", "会员系统", "cb:crm"), chains, BINDINGS)
    assert v["scope"] == SCOPE_UNKNOWN


def test_both_ends_off_chain_is_out():
    """两端都是绑定系统、都不在链路上 —— 这才是「与本次需求无关」的既有能力。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    v2 = entry_chain(_entry("会员系统", "cb:crm", "库存系统", "cb:stock"), chains, BINDINGS)
    assert v2["scope"] == SCOPE_OUT
    assert "不在需求链路上" in v2["reason"]


def test_no_declared_chain_falls_back_to_title_terms():
    """research 没声明业务流（老文档）→ 退回标题特征词兜底，而不是把全部条目判无关。"""
    e = _entry("订单系统", "cb:order", "支付系统", "cb:pay", "离线 POS 订单同步")
    terms = {"name": "冶商购物卡支付", "core": ["冶商", "购物"], "weak": [], "usable": True}
    apply_scope(e, terms, [], BINDINGS)
    assert e["scope"] == SCOPE_OUT and e["scope_basis"] == "title"


def test_manual_scope_is_not_overwritten_by_reingest():
    """人工折叠过的条目重新归并不再翻回去（旧实现每次入账无条件重算，人工改判形同没做）。"""
    chains = _chains(ORDER_SIDE, PAY_SIDE)
    e = _entry("订单系统", "cb:order", "支付系统", "cb:pay")
    apply_scope(e, None, chains, BINDINGS)
    assert e["scope"] == SCOPE_IN
    e.update({"scope": SCOPE_OUT, "scope_locked": True, "scope_reason": "人工排除：与本次需求无关"})
    apply_scope(e, None, chains, BINDINGS)
    assert e["scope"] == SCOPE_OUT
