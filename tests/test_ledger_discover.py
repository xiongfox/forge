"""代码事实反查漏写交互：只报「对端能落到另一个绑定系统」的确定事实。"""

import pytest

from forge.ledger import discover

FEIGN = """
package com.x.order;

@FeignClient(name = "t-payment", path = "/pay")
public interface PayClient {
    @PostMapping("/deduct")
    String deduct(@RequestBody DeductReq req);

    @GetMapping("/query/{tradeNo}")
    String query(@PathVariable String tradeNo);
}
"""

LISTENER = """
package com.x.pay;

@Component
public class OrderCreatedListener {
    @KafkaListener(topics = "order.created")
    public void onMessage(String msg) {
        // handle
    }
}
"""

PRODUCER = """
package com.x.order;

@Service
public class OrderService {
    private final KafkaTemplate<String, String> kafkaTemplate;

    public void create(String orderNo) {
        kafkaTemplate.send("order.created", orderNo);
    }
}
"""


@pytest.fixture(autouse=True)
def _fresh_cache():
    discover.clear_cache()
    yield
    discover.clear_cache()


def _write(root, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _bindings(tmp_path, with_pay=True):
    a = tmp_path / "t-order"
    a.mkdir(exist_ok=True)
    out = [{"id": "cb:a", "name": "订单系统",
            "git_url": "https://git.example.com/t-order.git", "local_path": str(a)}]
    if with_pay:
        b = tmp_path / "t-payment"
        b.mkdir(exist_ok=True)
        out.append({"id": "cb:b", "name": "支付系统",
                    "git_url": "https://git.example.com/t-payment.git", "local_path": str(b)})
    return out, a


def test_feign_call_missing_from_ledger_is_reported(tmp_path):
    bindings, a = _bindings(tmp_path)
    _write(a, "src/main/java/com/x/order/PayClient.java", FEIGN)

    out = discover.unregistered_interactions(bindings, [])
    assert out["total"] == 2          # 同一接口里的两个映射方法各算一条交互
    item = [i for i in out["items"] if i["iface"] == "POST /pay/deduct"][0]
    assert item["kind"] == "rest"
    assert item["caller_id"] == "cb:a" and item["callee_id"] == "cb:b"
    assert item["status"] == "missing"
    assert "t-payment" in item["evidence"]
    assert sorted(out["scanned"]) == ["支付系统", "订单系统"]   # 有本地目录的库都算扫过


def test_covered_interaction_is_not_reported(tmp_path):
    bindings, a = _bindings(tmp_path)
    _write(a, "src/main/java/com/x/order/PayClient.java", FEIGN)
    entries = [
        # 网关前缀 + 参数段写法差异，仍算同一条交互
        {"id": "C-1", "iface": "POST /jy-payment/pay/deduct/{orderNo}",
         "caller_id": "cb:a", "callee_id": "cb:b"},
        {"id": "C-2", "iface": "GET /pay/query/{tradeNo}",
         "caller_id": "cb:a", "callee_id": "cb:b"},
    ]
    assert discover.unregistered_interactions(bindings, entries)["items"] == []


def test_entry_with_flipped_direction_is_reported_as_reversed(tmp_path):
    bindings, a = _bindings(tmp_path)
    _write(a, "src/main/java/com/x/order/PayClient.java", FEIGN)
    entries = [{"id": "C-9", "iface": "POST /pay/deduct",
                "caller_id": "cb:b", "callee_id": "cb:a"}]
    items = discover.unregistered_interactions(bindings, entries)["items"]
    assert len(items) == 2          # deduct 记反了方向；query 压根没记
    reversed_item = [i for i in items if i["status"] == "reversed"]
    assert [i["reverse_entry"] for i in reversed_item] == ["C-9"]


def test_mq_cross_system_topic_pair_is_reported(tmp_path):
    bindings, a = _bindings(tmp_path)
    b = tmp_path / "t-payment"
    _write(a, "src/main/java/com/x/order/OrderService.java", PRODUCER)
    _write(b, "src/main/java/com/x/pay/OrderCreatedListener.java", LISTENER)

    items = discover.unregistered_interactions(bindings, [])["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "mq"
    assert items[0]["iface"] == "topic: order.created"
    assert (items[0]["caller_id"], items[0]["callee_id"]) == ("cb:a", "cb:b")


def test_mq_without_peer_or_within_same_system_is_not_reported(tmp_path):
    bindings, a = _bindings(tmp_path)
    _write(a, "src/main/java/com/x/order/OrderService.java", PRODUCER)   # 只有生产者
    assert discover.unregistered_interactions(bindings, [])["items"] == []

    # 同系统自产自消：不是跨系统契约
    _write(a, "src/main/java/com/x/order/OrderCreatedListener.java", LISTENER)
    assert discover.unregistered_interactions(bindings, [])["items"] == []


def test_unresolvable_feign_name_is_counted_not_reported(tmp_path):
    bindings, a = _bindings(tmp_path)
    _write(a, "src/main/java/com/x/order/MysteryClient.java",
           FEIGN.replace("t-payment", "mystery-service"))
    out = discover.unregistered_interactions(bindings, [])
    assert out["items"] == []
    assert out["unresolved_peer"] >= 1


def test_binding_without_local_dir_is_listed_as_skipped(tmp_path):
    bindings, a = _bindings(tmp_path)
    bindings[1]["local_path"] = ""
    _write(a, "src/main/java/com/x/order/PayClient.java", FEIGN)
    out = discover.unregistered_interactions(bindings, [])
    assert out["skipped"] == ["支付系统"]
    # 对端没有本地目录 → 仍然按绑定名解析对端（不依赖对端代码），照常报
    assert out["total"] == 2


CLASS_LEVEL = """
package com.x.order;

@FeignClient(name = "t-payment")
@RequestMapping("/pay")
public interface PayClient2 {
    @PostMapping("/deduct")
    String deduct(@RequestBody DeductReq req);
}
"""


def test_class_level_request_mapping_is_prefix_not_an_endpoint(tmp_path):
    """接口上的类级 @RequestMapping 只是前缀：当成端点会凭空多一条「/pay」漏写。"""
    bindings, a = _bindings(tmp_path)
    _write(a, "src/main/java/com/x/order/PayClient2.java", CLASS_LEVEL)
    out = discover.unregistered_interactions(bindings, [])
    assert [i["iface"] for i in out["items"]] == ["POST /pay/deduct"]
