"""接口声明必须能在代码里核到——「证据真」不等于「接口真」。

真实事故（2026-11-16）：跨系统契约声明 `POST /notify/yeshang
(AbstractNotifyHandler.handleNotify)`，证据 `t_payment_f/.../AbstractNotifyHandler.java`
真实存在，但支付系统里**没有** `/notify/yeshang` 这个映射——那个类是渠道回调的内部处理器
（`NotifyProcess` 用 `notifyHandles.get(channelId)` 分发），全仓唯一的 `/notify` 路由是
`/web/tPay/notify/tool`；订单系统里也没有。同批条目还有两处：
  - `POST /pay/pos` —— 真路径是 `/pos/pay`（类级 `/pos` + 方法级 `/pay`，段序被写反）；
  - `PosPayController.posPay` —— 真方法叫 `singlePay`（`posPay` 只是 `posTradeService.posPay(…)`
    这个**调用**）。
只核「证据文件存在」时，这些条目都能顺利闭环，下游照不存在的端点写客户端。

本文件锁住：路径按「类级前缀 + 方法级路径」拼接、调用不算方法声明、扫不到同类形态时不判。
"""

from forge.stage_ledger import (
    contract_missing,
    ledger_entry_auto_closable,
    verify_iface,
)

PAY_CONTROLLER = """package com.jy.payment.api;

@RestController
@RequestMapping("/pos")
public class PosPayController {

    @RequestMapping(value = "/pay")
    public TPosPaymentResponse singlePay(@RequestBody PosPayBizContent body) {
        return posTradeService.posPay(changeAndValidate(body));
    }

    @RequestMapping(value = "/query", method = RequestMethod.POST)
    public TPosPaymentQueryResponse query(@RequestBody OrderQueryBizContent body) {
        return tradeQueryService.query(body);
    }
}
"""

NOTIFY_HANDLER = """package com.jy.payment.f.service;

public abstract class AbstractNotifyHandler implements INotifyHandler {

    public Boolean handleNotify(HttpServletRequest request, HttpServletResponse response,
                                NotifyURLInfo urlInfo) {
        return doNotify(urlInfo);
    }
}
"""


def _repo(tmp_path, name, files):
    root = tmp_path / name
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return {"id": f"codebase:{name}", "name": name, "local_path": str(root)}


def _pay(tmp_path):
    return _repo(tmp_path, "t-payment", {
        "t_payment_api/src/main/java/com/jy/payment/api/PosPayController.java": PAY_CONTROLLER,
        "t_payment_f/src/main/java/com/jy/payment/f/service/AbstractNotifyHandler.java": NOTIFY_HANDLER,
    })


# ---------------------------------------------------------------------------
# 路径：类级前缀 + 方法级路径拼接，段序不能反
# ---------------------------------------------------------------------------
def test_class_prefix_and_method_path_are_joined(tmp_path):
    pay = _pay(tmp_path)
    assert verify_iface("POST /pos/pay (PosPayController.singlePay)", [pay])["verdict"] is True
    assert verify_iface("POST /pos/query (PosPayController.query)", [pay])["verdict"] is True


def test_reversed_path_segments_is_not_found(tmp_path):
    """`/pay/pos` 不是 `/pos/pay`：段序颠倒必须判不存在。"""
    rec = verify_iface("POST /pay/pos (PosPayController.singlePay)", [_pay(tmp_path)])
    assert rec["checked"] is True and rec["verdict"] is False
    assert "请求路径" in rec["reason"]


def test_fabricated_url_is_not_found_while_evidence_exists(tmp_path):
    """`/notify/yeshang`：证据类真实存在，但没有任何映射指向该路径。"""
    rec = verify_iface("POST /notify/yeshang (AbstractNotifyHandler.handleNotify)", [_pay(tmp_path)])
    assert rec["verdict"] is False
    assert "notify/yeshang" in rec["reason"]


def test_class_level_mapping_alone_is_not_an_endpoint(tmp_path):
    """类级 `@RequestMapping("/pos")` 只是前缀，不能单独当成端点（否则任意 `/x/pos` 都算命中）。"""
    rec = verify_iface("POST /pos", [_pay(tmp_path)])
    assert rec["verdict"] is False


# ---------------------------------------------------------------------------
# 符号：`类.方法` 必须是声明，不能是调用
# ---------------------------------------------------------------------------
def test_method_call_does_not_count_as_declaration(tmp_path):
    """`posTradeService.posPay(...)` 是调用；`PosPayController.posPay` 这个方法并不存在。"""
    rec = verify_iface("POST /pos/pay (PosPayController.posPay)", [_pay(tmp_path)])
    assert rec["verdict"] is False
    assert "PosPayController.posPay" in rec["reason"]


def test_symbol_may_live_in_another_repo(tmp_path):
    """接口定义在支付、Feign Client 在订单：符号在任一绑定库里核到即可。"""
    pay = _pay(tmp_path)
    order = _repo(tmp_path, "jy-base-oms", {
        "order-core/src/main/java/com/x/order/client/PayClient.java": (
            "package com.x.order.client;\n"
            "@FeignClient(name = \"t-payment\")\n"
            "public interface PayClient {\n"
            "    TPosPaymentResponse posPay(@RequestBody PosPayBizContent body);\n"
            "}\n"),
    })
    rec = verify_iface("POST /pos/pay (PayClient.posPay)", [pay, order])
    assert rec["verdict"] is True and rec["found_in"] == "t-payment"


# ---------------------------------------------------------------------------
# MQ：topic 名取自代码 / 配置的字面量
# ---------------------------------------------------------------------------
def test_mq_topic_verified_from_listener_literal(tmp_path):
    pay = _repo(tmp_path, "t-payment", {
        "src/NotifyListener.java": (
            'public class NotifyListener {\n'
            '    @KafkaListener(topics = "tpay_payment_syn_oms")\n'
            '    public void onMessage(String msg) {}\n'
            '}\n'),
    })
    assert verify_iface("Kafka topic: tpay_payment_syn_oms", [pay])["verdict"] is True
    assert verify_iface("Kafka topic: tpay_payment_syn_ord", [pay])["verdict"] is False


def test_stray_literal_does_not_make_repo_topic_judgeable(tmp_path):
    """仓库里有一个「不像 topic 名」的字面量，不等于「这个库能判 topic」。

    实测事故（2026-12-06 售后系统 research）：POS 侧一个 `<?xml version="1.0"?>` 的
    属性值进了字面量索引 → `_ready("mq")` 为真 → `topic: order.paid` 被判「代码里不存在」
    → 整条契约当杜撰剔除。真实仓库满是 URL / SQL / 提示语，判据不收紧会把所有 MQ 契约打死。
    """
    pos = _repo(tmp_path, "pos-core", {
        "src/Mapper.xml": '<?xml version="1.0"?>\n<mapper namespace="x.Y"/>\n',
        "src/PosClient.java": 'public class PosClient { String m = "order not found"; }',
    })
    rec = verify_iface("topic: order.paid", [pos])
    assert rec["checked"] is False and rec["verdict"] is None


# ---------------------------------------------------------------------------
# 不判的情形：库不可查 / 识别不出接口形态 —— 必须与「查了没有」区分
# ---------------------------------------------------------------------------
def test_repo_without_recognizable_endpoints_is_not_judged(tmp_path):
    """纯 DTO 仓扫不到任何映射 → 不判（否则会把整批合规契约打成杜撰）。"""
    dto = _repo(tmp_path, "dto-only", {
        "src/PayResultRequestDto.java": "public class PayResultRequestDto { private String orderId; }",
    })
    rec = verify_iface("POST /pay/notify", [dto])
    assert rec["checked"] is False and rec["verdict"] is None


def test_binding_without_local_path_is_not_judged():
    rec = verify_iface("POST /pay/notify", [{"id": "codebase:x", "name": "支付系统", "local_path": ""}])
    assert rec["verdict"] is None


def test_iface_without_identity_is_not_judged():
    assert verify_iface("PayResultRequestDto（支付结果回调）", [])["verdict"] is None


# ---------------------------------------------------------------------------
# 判据传导：不能自动闭环，缺口要写出来
# ---------------------------------------------------------------------------
def _entry(iface_verified):
    return {
        "id": "C-3", "iface": "POST /notify/yeshang", "status": "draft",
        "detail": "字段：orderId；方向：订单系统 → 支付系统",
        "caller_id": "codebase:order", "callee_id": "codebase:pay",
        "caller": "订单系统", "callee": "支付系统",
        "systems": ["codebase:order", "codebase:pay"],
        "evidence_sides": {"codebase:order": ["a/B.java"], "codebase:pay": ["c/D.java"]},
        "iface_verified": iface_verified,
    }


def test_iface_not_found_blocks_auto_close():
    """双方代码都佐证，但接口本身不存在 → 仍不得自动确认。"""
    assert ledger_entry_auto_closable(_entry(None)) is True
    assert ledger_entry_auto_closable(_entry(False)) is False


def test_missing_names_the_fabricated_iface_first():
    missing = contract_missing(_entry(False))
    assert missing and "接口在代码中不存在" in missing[0]
    assert contract_missing(_entry(None)) == []


# ---------------------------------------------------------------------------
# research 门禁：研究产出里就拦下虚构 URL（别等到入账后再靠人发现）
# ---------------------------------------------------------------------------
def _research_doc(row_iface: str, extra: str = "") -> str:
    return f"""# 需求调研报告

## 二、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| {row_iface} | 支付系统 | 字段：orderId；方向：订单系统 → 支付系统；证据：order-core/src/main/java/com/x/order/client/PayClient.java{extra} |
"""


def _research_env(tmp_path):
    from forge.stage_ledger import inspect_research_interaction

    pay = _pay(tmp_path)
    order = _repo(tmp_path, "jy-base-oms", {
        "order-core/src/main/java/com/x/order/client/PayClient.java": (
            "package com.x.order.client;\n"
            "public interface PayClient {\n"
            "    TPosPaymentResponse posPay(@RequestBody PosPayBizContent body);\n"
            "}\n"),
    })
    source = {"id": order["id"], "name": "订单系统", "local_path": order["local_path"]}
    # 「对端系统」列写的是中文系统名（生产里绑定的 name 就是「支付系统」这种显示名）。
    # 夹具若只给仓库名 `t-payment`，方向解析不到任何绑定 → 两端退化成 `ext:` 外部节点，
    # 接口核验就失去对象（判据按「实现方在绑定库之外」放行）。这里补上显示名，
    # 让用例测的是它本来要测的事：**路径虚构**。
    pay = dict(pay, name="支付系统")
    order = dict(order, name="订单系统")
    return pay, order, source, inspect_research_interaction


def test_research_gate_drops_fabricated_url_before_evaluation(tmp_path):
    """前置关卡：类/方法核不到的假接口整条剔除，不进评估；全被剔除时给出准确提示。"""
    pay, order, source, inspect = _research_env(tmp_path)
    res = inspect(_research_doc("POST /notify/yeshang"), source, [order, pay],
                  require_evidence=True, require_direction=True)
    assert res["ok"] is False
    assert res["entries"] == 0                       # 假条目已被 parse 前置关卡剔除
    assert any("疑似杜撰" in i for i in res["issues"])
    assert any("/notify/yeshang" in i for i in res["issues"])  # 提示带出被剔除的接口名


def test_research_gate_accepts_real_endpoint(tmp_path):
    pay, order, source, inspect = _research_env(tmp_path)
    res = inspect(_research_doc("POST /pos/pay"), source, [order, pay],
                  require_evidence=True, require_direction=True)
    assert not any("疑似杜撰" in i for i in res["issues"])


def test_research_gate_allows_declared_new_endpoint(tmp_path):
    """需要新增的接口在代码里当然还没有——写明「新增」即不判杜撰。"""
    pay, order, source, inspect = _research_env(tmp_path)
    res = inspect(_research_doc("POST /notify/yeshang", "；新增（代码中尚无，待实现）"),
                  source, [order, pay], require_evidence=True, require_direction=True)
    assert not any("疑似杜撰" in i for i in res["issues"])


def test_rpc_method_verified_to_method_level(tmp_path):
    """RPC「接口类.方法」核到方法级：真方法过、按语义编的假方法打回。

    真实事故（2026-11-23）：接口 IAfterSaleRpcService 真实存在，但产出按语义编出
    `commitAfterSale` / `lackCommit`（真方法是 createAfterSale / saveAfterSaleLack）。
    读不到方法签名时的合法退路是只写接口类名，判据不得误伤。
    """
    from forge.ledger import inspect_research_interaction

    ass = _repo(tmp_path, "jy-ass-client", {
        "src/main/java/com/jy/ass/client/aftersale/service/IAfterSaleRpcService.java": (
            "package com.jy.ass.client.aftersale.service;\n"
            "public interface IAfterSaleRpcService {\n"
            "    ResponseModel saveAfterSaleLack(AfterSaleLackCommitRpcDto dto);\n"
            "    ResponseModel createAfterSale(AfterSaleCloudRpcDto dto);\n"
            "}\n"),
    })
    order = _repo(tmp_path, "jy-base-oms", {
        "order-core/src/main/java/com/x/order/client/PayClient.java":
            "package com.x.order.client;\npublic interface PayClient {}\n",
    })
    ass["name"] = "售后服务"
    order["name"] = "订单系统"

    def doc(iface):
        return ("# 需求调研报告\n\n## 二、跨代码库数据交互\n\n"
                "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n"
                f"| {iface} | 售后服务 | 字段：afterSaleCode；方向：订单系统 → 售后服务；"
                "时机：缺发售后提交；证据：src/main/java/com/jy/ass/client/aftersale/"
                "service/IAfterSaleRpcService.java |\n")

    def gate(iface):
        return inspect_research_interaction(doc(iface), order, [order, ass],
                                            require_evidence=True, require_direction=True)

    # 真方法：放过
    assert not any("疑似杜撰" in i for i in gate("IAfterSaleRpcService.saveAfterSaleLack")["issues"])
    # 假方法（本次事故）单独一份报告：整条剔除 → entries=0，给出带接口名的准确提示
    fake = gate("IAfterSaleRpcService.lackCommit")
    assert fake["ok"] is False
    assert fake["entries"] == 0
    hit = next(i for i in fake["issues"] if "lackCommit" in i and "疑似杜撰" in i)
    assert "示例里的占位名" in hit
    assert "真实 Producer/Consumer 类" in hit
    # 真 + 假混合：假条目剔除、真条目保留，但报告整体不予通过（2026-11-23 第二轮）——
    # 剔除必须上浮打回，否则用户看到的正文里假引用原样保留（截图事故根因）
    mixed_doc = ("# 需求调研报告\n\n## 二、跨代码库数据交互\n\n"
                 "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n"
                 "| IAfterSaleRpcService.saveAfterSaleLack | 售后服务 | 字段：afterSaleCode；"
                 "方向：订单系统 → 售后服务；时机：缺发售后提交；证据：src/main/java/com/jy/ass/"
                 "client/aftersale/service/IAfterSaleRpcService.java |\n"
                 "| IAfterSaleRpcService.lackCommit | 售后服务 | 字段：afterSaleCode；"
                 "方向：订单系统 → 售后服务；时机：编造；证据：src/main/java/com/jy/ass/"
                 "client/aftersale/service/IAfterSaleRpcService.java |\n")
    mixed = inspect_research_interaction(mixed_doc, order, [order, ass],
                                         require_evidence=True, require_direction=True)
    assert mixed["ok"] is False
    assert mixed["entries"] == 1, mixed["issues"]       # 台账解析只剩真方法那条
    assert any("lackCommit" in i and "疑似杜撰" in i for i in mixed["issues"])
    # 读不到签名时的退路：只写类名（带不带标注）都不得误伤
    assert not any("疑似杜撰" in i for i in gate("IAfterSaleRpcService")["issues"])
    assert not any("疑似杜撰" in i
                   for i in gate("IAfterSaleRpcService（方法签名待代码核对）")["issues"])


# ---------------------------------------------------------------------------
# 确认环节：接口不存在时不能人工背书成既成事实
# ---------------------------------------------------------------------------
def test_confirm_rejects_fabricated_iface(tmp_path):
    """确认即「可以照此施工」——虚构接口不能靠人工点一下就成事实。"""
    import asyncio

    import pytest
    from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

    from forge.stage_ledger import LEDGER_STAGE_ID

    pay = _repo(tmp_path, "t-payment", {
        "api/PosPayController.java": PAY_CONTROLLER,
    })
    pay["id"] = CB_PAY
    pay["name"] = "支付系统"
    order = _repo(tmp_path, "jy-base-oms", {
        "order-core/src/main/java/com/x/order/client/PayClient.java": (
            "package com.x.order.client;\npublic interface PayClient { String posPay(); }\n"),
    })
    order["id"] = CB_ORDER
    order["name"] = "订单系统"

    orch = make_orchestrator(bindings=[order, pay])
    entry = {
        "id": "C-3", "iface": "POST /notify/yeshang",
        "detail": ("字段：orderId；方向：订单系统 → 支付系统；证据："
                   "order-core/src/main/java/com/x/order/client/PayClient.java"),
        "status": "draft", "version": 1,
        "source": "订单系统", "source_id": CB_ORDER,
        "peer": "支付系统", "peer_id": CB_PAY,
        "pair": sorted([CB_ORDER, CB_PAY]), "systems": [CB_ORDER, CB_PAY],
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
    }
    orch.state.put(LEDGER_STAGE_ID, "", "", status="draft", entries=[entry],
                   draft_content="| ID | 对端系统 | 接口/事件 | 契约要点 | 版本 | 状态 |\n| --- | --- | --- | --- | --- | --- |\n",
                   revision=1)
    with pytest.raises(ValueError) as err:
        asyncio.run(orch.confirm_interaction_entry(REQ, "C-3"))
    assert "疑似杜撰" in str(err.value)
    assert "/pos/pay" in str(err.value)      # 提示里给出拼接规则，便于直接改对


def test_confirm_allows_declared_new_iface(tmp_path):
    import asyncio

    from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

    from forge.stage_ledger import LEDGER_STAGE_ID

    pay = _repo(tmp_path, "t-payment", {"api/PosPayController.java": PAY_CONTROLLER})
    pay["id"] = CB_PAY
    pay["name"] = "支付系统"
    order = _repo(tmp_path, "jy-base-oms", {
        "order-core/src/main/java/com/x/order/client/PayClient.java": (
            "package com.x.order.client;\npublic interface PayClient { String posPay(); }\n"),
    })
    order["id"] = CB_ORDER
    order["name"] = "订单系统"

    orch = make_orchestrator(bindings=[order, pay])
    entry = {
        "id": "C-3", "iface": "POST /notify/new-channel",
        "detail": ("新增（代码中尚无，待实现）；字段：orderId；方向：订单系统 → 支付系统；"
                   "证据：order-core/src/main/java/com/x/order/client/PayClient.java"),
        "status": "draft", "version": 1,
        "source": "订单系统", "source_id": CB_ORDER,
        "peer": "支付系统", "peer_id": CB_PAY,
        "pair": sorted([CB_ORDER, CB_PAY]), "systems": [CB_ORDER, CB_PAY],
        "caller": "订单系统", "caller_id": CB_ORDER,
        "callee": "支付系统", "callee_id": CB_PAY,
    }
    orch.state.put(LEDGER_STAGE_ID, "", "", status="draft", entries=[entry],
                   draft_content="| ID | 对端系统 | 接口/事件 | 契约要点 | 版本 | 状态 |\n| --- | --- | --- | --- | --- | --- |\n",
                   revision=1)
    res = asyncio.run(orch.confirm_interaction_entry(REQ, "C-3"))
    assert res  # 不抛异常即可（确认为新增接口的合法路径）
