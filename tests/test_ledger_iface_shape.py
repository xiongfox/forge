"""接口形态一致性规约判据的回归锁（2026-11-20）。

原则：阶段产出写的接口，形态必须与写法自洽——
  - REST（HTTP）= 请求路径 + 提供该路径的被调方 Controller 类；
  - RPC（Feign/Dubbo）= 接口类.方法（不套 HTTP 路径）；
  - MQ = topic: TOPIC（Producer/Consumer 类）。

判据 endpoints.iface_shape_issue 是纯文本判据，刻意保守：只判一种铁定错误——
REST 路径却括号注了 RPC **服务**类后缀（`I*Service` / `*RpcService` / `*Facade`…），
因为 REST 路径的宿主应是被调方 Controller。MQ 与纯 RPC 形态一律不判（其类与 RPC
后缀重叠，套用会误伤 `topic: X（PayResultListener）`）。

2026-11-20 收窄（方案 §6.1）：`*Client` / `*Api` 是**本侧调用点**，不是被调方宿主。
出向契约记录「本系统在哪个调用点发起这次 HTTP 调用」，被调方 Controller 未必可写
（外部三方平台无代码可核）。事故：鲸品云 C-1
`POST /openplatform/finance/verifyBill/unVerify/page（JpyOpenPlatformClient.invoke）`。

事故原型（雅斯生活需求）：`GET /api/order/query（IAfterSaleBackendRpcService.queryOrder）`
——REST 路径配 RPC 服务类，且类与方法都是按命名惯例臆造的。
"""

from forge.ledger.endpoints import iface_shape_issue


# 事故原型：REST 路径 + RPC 服务类 → 混搭
BAD_REST_RPC = "GET /api/order/query（IAfterSaleBackendRpcService.queryOrder）"
BAD_REST_RPC2 = "GET /api/order/info（IAfterSaleBackendRpcService.queryOrderInfo）"
BAD_REST_FACADE = "POST /api/order/cancel（OrderCancelFacade.cancel）"

# 本侧调用点：REST 路径 + Client / Api 类 → 合法出向写法
OK_REST_CALL_SITE = "POST /api/trade/sync（OrderClient.sync）"
OK_REST_CALL_SITE_EXT = (
    "POST /openplatform/finance/verifyBill/unVerify/page（JpyOpenPlatformClient.invoke）")

# 三种合规形态
OK_REST = "POST /api/order/detail（OrderDetailController）"
OK_REST_METHOD = "POST /api/pay/deduct（PayDeductController.deduct）"
OK_RPC = "IOrderBackendRpcService.queryOrderDetails()"
OK_MQ = "topic: PAY_RESULT_TOPIC（PayResultProducer）"
OK_MQ_LISTENER = "topic: X（PayResultListener）"


# ----------------------- iface_shape_issue -----------------------

def test_rest_path_with_rpc_service_detected():
    """事故原型：REST 路径配 RPC 服务类，命中。"""
    for bad in (BAD_REST_RPC, BAD_REST_RPC2, BAD_REST_FACADE):
        reason = iface_shape_issue(bad)
        assert reason, f"应判形态混搭：{bad}"
        assert "混搭" in reason


def test_rest_with_call_site_allowed():
    """REST 路径 + 本侧调用点（Client / Api）—— 合法出向写法，放行。

    被调方 Controller 在外部系统里可能根本不可写（无代码可核），只要求它反而是不可能的。
    """
    assert iface_shape_issue(OK_REST_CALL_SITE) is None
    assert iface_shape_issue(OK_REST_CALL_SITE_EXT) is None


def test_rest_with_controller_allowed():
    """REST 路径 + 被调方 Controller 类（含/不含方法）—— 合规放行。"""
    assert iface_shape_issue(OK_REST) is None
    assert iface_shape_issue(OK_REST_METHOD) is None


def test_pure_rpc_allowed():
    """纯 RPC 接口类.方法（无 HTTP 路径）—— 合规放行。"""
    assert iface_shape_issue(OK_RPC) is None


def test_mq_allowed_not_mistaken_as_rpc():
    """MQ 的 Producer / Listener 类不与 RPC 后缀混淆——合规放行，不误伤。"""
    assert iface_shape_issue(OK_MQ) is None
    assert iface_shape_issue(OK_MQ_LISTENER) is None


def test_unrecognizable_allowed():
    """识别不出形态（中文描述）—— 无从判，放行。"""
    assert iface_shape_issue("订单查询接口") is None
    assert iface_shape_issue("") is None


def test_transfer_object_not_mistaken():
    """括号里是传输对象（*Req/*DTO）不是端点宿主——形态判据不误判。"""
    assert iface_shape_issue("POST /api/order/query（OrderQueryReq.build）") is None


# ----------------------- research 门禁集成 -----------------------

def _doc(iface: str) -> str:
    return """# 跨代码库数据交互

flow 三方履约 = 订单系统 → 售后系统

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| """ + iface + " | 售后系统 | 字段：orderNo；方向：订单系统 → 售后系统；证据：待对端调研确认 |\n"


def _bindings():
    source = {"id": "cb_order", "name": "订单系统", "local_path": ""}
    peer = {"id": "cb_ass", "name": "售后系统", "local_path": ""}
    return source, [source, peer]


def test_research_gate_blocks_shape_mismatch():
    """集成后：形态混搭报「形态不一致」，且不重复报「疑似杜撰」。"""
    from forge.ledger.research import inspect_research_interaction

    source, binds = _bindings()
    res = inspect_research_interaction(_doc(BAD_REST_RPC), source, binds,
                                       require_evidence=True, require_direction=False)
    assert res["ok"] is False
    assert any("形态不一致" in i for i in res["issues"])
    assert not any("疑似杜撰" in i for i in res["issues"])


def test_research_gate_allows_canonical_ifaces():
    """集成后：三种合规形态都放行（证据用对端待确认，不触发臆造门禁）。"""
    from forge.ledger.research import inspect_research_interaction

    source, binds = _bindings()
    for iface in (OK_REST, OK_RPC, OK_MQ):
        res = inspect_research_interaction(_doc(iface), source, binds,
                                           require_evidence=True, require_direction=False)
        assert not any("形态不一致" in i for i in res["issues"]), iface


def test_research_gate_skips_shape_for_external_peer():
    """被调方是外部系统（不在绑定清单）：形态无从强制，不判混搭。

    鲸品云 C-1 实测：外部平台没有可写的 Controller 类，本侧只有泛化 invoke。若仍按
    「REST 必须配 Controller」判，这条契约永远过不了门禁——改产出也改不对。
    判据与存在性校验同源（`iface_check_required`：接口由被调方实现，被调方不可核就不核）。
    """
    from forge.ledger.research import inspect_research_interaction

    source, binds = _bindings()
    doc = """# 跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /openplatform/finance/verifyBill/unVerify/page（JpyOpenPlatformService.invoke） | 鲸品云 | 字段：page_no；方向：订单系统 → 鲸品云；证据：待对端调研确认 |
"""
    res = inspect_research_interaction(doc, source, binds,
                                       require_evidence=True, require_direction=False)
    assert not any("形态不一致" in i for i in res["issues"]), res["issues"]
