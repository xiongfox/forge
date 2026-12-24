"""接口身份黄金集：哪些写法指同一条交互、哪些是确证不同（离线、无网络、无模型）。

判据唯一来源：`flow.iface_key` / `same_iface` / `ifaces_compatible`。
新增样本请直接写进 `corpus/identity.json`——golden 集是「判定口径」的回归锁，
不是某一次实现的快照。
"""

import pytest

from forge.ledger.flow import blocking_key, iface_key, ifaces_compatible, same_iface

from mutants import load_corpus

CASES = load_corpus("identity")["cases"]


@pytest.mark.parametrize("case", CASES, ids=[f"{i}:{c['why']}" for i, c in enumerate(CASES)])
def test_identity_golden(case):
    a, b = case["a"], case["b"]
    assert same_iface(a, b) is case["same"], (
        f"{a!r} vs {b!r} 期望 same={case['same']}（{case['why']}）")
    # 宽松判据只在「确证不同」时给 False：反过来成立（same=True 必须 compatible=True）
    if case["same"]:
        assert ifaces_compatible(a, b) is True


def test_verb_tristate_is_explicit():
    """verb 三态：未写 = 通配，写了且不同 = 不同端点（不是「未知为 GET」）。"""
    assert iface_key("GET /pay/pos") == ("rest", "pay/pos", "GET")
    assert iface_key("/pay/pos") == ("rest", "pay/pos", "")
    assert same_iface("GET /pay/pos", "/pay/pos") is True
    assert same_iface("GET /pay/pos", "POST /pay/pos") is False


def test_blocking_key_is_loose_but_judgement_is_not():
    """宽松键只用于候选生成：`order.paid` 与 `order_paid` 的 blocking key 相同，
    但判定必须不同——把宽松键拿去判同一性，就是「覆盖」误判的由来。"""
    assert blocking_key("topic: order.paid") == blocking_key("topic: order_paid")
    assert same_iface("topic: order.paid", "topic: order_paid") is False


def test_iface_identity_keeps_mq_separators():
    from forge.ledger.flow import iface_identity

    assert iface_identity("Kafka topic: tpay_payment_syn_oms") == ("mq", "tpay_payment_syn_oms")
