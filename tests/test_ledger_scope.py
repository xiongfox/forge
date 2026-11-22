"""标题特征词兜底：research 没声明业务流时才用（`ledger/scope.py` 的弱判据路径）。

**这不是主判据**。2026-11-17 用户第二次纠偏：「需求一般是新功能，在代码中不可能匹配到」——
主判据已换成需求链路（`ledger/chain.py`，见 tests/test_ledger_chain.py）。这里守的是退路：
老文档 / 单系统简版没有 `flow` 声明时，总不能把全部条目都当相关（那样等于没过滤），
也不能都当无关（误杀）。所以只做到「明显不沾边」才折叠。

真实案例：`f50f55f4` 冶商购物卡支付里夹着两条「离线 POS 订单同步」——POS 确实是本需求的
对象（正文写了「线下人工POS、自助POS」），但**离线补同步**是订单系统的既有能力。
"""

from forge.ledger.render import _ledger_entry_actionable
from forge.ledger.scope import (
    SCOPE_IN,
    SCOPE_OUT,
    SCOPE_UNKNOWN,
    apply_scope,
    entry_scope,
    requirement_terms,
)

NAME = "冶商购物卡支付"


def _e(iface: str, detail: str = "") -> dict:
    return {"iface": iface, "detail": detail, "systems": ["cb:order", "cb:pay"]}


def test_title_terms_capture_the_requirement_object():
    t = requirement_terms(NAME, "线下人工POS、自助POS需要支持冶商购物卡刷卡支付")
    assert t["usable"] is True
    assert "冶商" in t["core"]
    # 「支付」是通用词：命中它说明不了「跟本需求有关」，只能算 unknown
    assert "支付" in t["weak"] and "支付" not in t["core"]


def test_related_contract_is_in_scope():
    t = requirement_terms(NAME)
    e = _e("POS 提交流单 → OrderYeshangCardSplitPayHandler.doPay()", "支付方式为冶商购物卡")
    assert entry_scope(e, t)["scope"] == SCOPE_IN


def test_fallback_folds_clearly_unrelated():
    """兜底路径：正文提到 POS、订单，但没提冶商 —— 明显不沾边，折叠。"""
    t = requirement_terms(NAME)
    v = entry_scope(_e("离线 POS 订单同步",
                       "POS 离线订单恢复网络后补同步；关键字段：orderId、storeId、paymentInfo"), t)
    assert v["scope"] == SCOPE_OUT
    assert "任何特征词" in v["reason"]


def test_generic_word_only_is_unknown_not_out():
    """只命中「支付」这类通用词 → 说不清，但绝不折叠（误杀风险最高的一档）。"""
    t = requirement_terms(NAME)
    v = entry_scope(_e("订单提交完成 → 订单状态同步", "支付成功后同步订单状态"), t)
    assert v["scope"] == SCOPE_UNKNOWN


def test_title_without_distinctive_terms_filters_nothing():
    """「订单查询优化」全是通用词 → 不做任何排除，全部照常显示。"""
    t = requirement_terms("订单查询优化")
    assert t["usable"] is False
    assert entry_scope(_e("离线 POS 订单同步"), t)["scope"] == SCOPE_UNKNOWN


def test_out_of_scope_entry_is_not_actionable():
    """out 的条目：不拦门禁、不投影（门禁与投影共用 `_ledger_entry_actionable`）。"""
    bound = {"cb:order", "cb:pay"}
    e = _e("离线 POS 订单同步")
    apply_scope(e, requirement_terms(NAME))
    assert e["scope"] == SCOPE_OUT
    assert _ledger_entry_actionable(e, bound) is False
    e2 = _e("冶商余额查询 POST /yas/balance", "冶商购物卡支付前置校验")
    apply_scope(e2, requirement_terms(NAME))
    assert e2["scope"] == SCOPE_IN
    assert _ledger_entry_actionable(e2, bound) is True


def test_apply_scope_is_idempotent_and_keeps_other_fields():
    e = _e("离线 POS 订单同步")
    e["status"] = "confirmed"
    apply_scope(e, requirement_terms(NAME))
    first = dict(e)
    apply_scope(e, requirement_terms(NAME))
    assert e == first
    assert e["status"] == "confirmed"
