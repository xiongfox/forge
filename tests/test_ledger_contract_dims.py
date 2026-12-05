"""契约维度结构化：只解析显式「维度：值」，并只把**两侧说法不一致**的维度报出来。"""

from forge.ledger.contract import entry_contract, parse_contract_detail
from forge.ledger.flow import same_iface
from forge.ledger.sanitize import sanitize_contract_detail


def test_parse_dimension_aliases_normalize_to_canonical():
    dims = parse_contract_detail(
        "入参：orderNo、amount；出参：tradeNo；时机：支付成功后异步回调；"
        "幂等性：orderNo 唯一；重试：失败 3 次；topic：order.created")
    assert dims["字段"] == ["orderNo、amount", "tradeNo"]
    assert dims["时机"] == ["支付成功后异步回调"]
    assert dims["幂等"] == ["orderNo 唯一"]
    assert dims["补偿"] == ["失败 3 次"]
    assert dims["接口"] == ["order.created"]


def test_prose_without_dimension_prefix_is_not_guessed():
    """散文不入维度：猜出来的维度会变成施工依据，比「没解析出来」危险。"""
    dims = parse_contract_detail("订单系统调用支付系统完成扣款，失败时由订单侧重试")
    assert dims == {}
    out = entry_contract({"detail": "订单系统调用支付系统完成扣款", "source": "订单系统"})
    assert out["structured"] is False
    # 没按维度写 ≠ 缺所有维度：不能拿它给存量条目挂「缺补偿」的警告
    assert out["missing"] == []


def test_divergent_dimension_is_reported_even_when_wording_differs_slightly():
    entry = {
        "source": "订单系统",
        "details": {
            "订单系统": "字段：orderNo；时机：支付成功后异步回调；幂等：orderNo 唯一键",
            "支付系统": "字段：orderNo；时机：同步返回扣款结果；幂等：以 orderNo 去重",
        },
    }
    out = entry_contract(entry)
    assert [d["dim"] for d in out["divergent"]] == ["时机"]
    # 幂等两种写法归一后是同一件事（唯一键 / 以 X 去重），不该报分歧
    assert "幂等" not in [d["dim"] for d in out["divergent"]]


def test_missing_dimensions_only_when_structured():
    out = entry_contract({
        "source": "订单系统",
        "details": {"订单系统": "字段：orderNo；时机：异步"},
    })
    assert out["structured"] is True
    assert out["missing"] == ["幂等", "补偿"]


def test_sanitize_unverified_uses_same_aliases():
    """清洗与结构化认同一组别名：`入参待对端确认` 记为 `字段`，不是原样 `入参`。"""
    clean, unverified = sanitize_contract_detail("入参：orderNo（待对端确认）")
    assert clean == "入参：orderNo"
    assert unverified == ["字段"]


def test_same_iface_is_strict_where_compatible_is_loose():
    # 网关前缀差异仍算同一条
    assert same_iface("POST /pay/pos", "POST /jy-oms/pay/pos") is True
    # 识别不出身份 → 不能声称「已覆盖」
    assert same_iface("支付结果回调", "POST /pay/pos") is False
    assert same_iface("", "POST /pay/pos") is False
    # 不同类型 / 不同路径 → 不同交互
    assert same_iface("topic: order.created", "POST /order/create") is False
    assert same_iface("POST /pay/pos", "POST /trade/sync") is False
