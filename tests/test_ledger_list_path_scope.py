"""列表通路只收「在声明契约」的条目（2026-11-20）。

背景（bug）：research 在交互章里用列表写业务流说明，顺带提到某个类名，例如
`- **鲸品云 → 订单系统（现状）**：…订单系统通过 `JpyOrderNoticeService` 接收并落库`。
旧判据只看「能不能从这行抽出一个像接口的标识」，于是把这段叙述当契约条目入账，
research 门禁随即报「以下交互未写明可用的调用方向：JpyOrderNoticeService」——要求人
给一句背景说明补方向，而它根本不是契约（也补不出方向）。

修复：列表通路要求条目在**声明契约**——含契约子句（字段 / 方向 / 时机 / 证据…），
或整条以接口标识开头（`- POST /api/pay/deduct`）。表格通路不变：表格本身就是契约表。
"""

from forge.ledger.entries import parse_interaction_entries
from forge.ledger.research import inspect_research_interaction

BINDINGS = [
    {"id": "cb_order", "name": "订单系统", "local_path": ""},
    {"id": "cb_ass", "name": "售后服务", "local_path": ""},
]
SOURCE = BINDINGS[0]

# 真实事故文本：交互章里先给表格，再用列表补一段「现状说明」，正文提到两个类名。
NARRATIVE_DOC = """# 跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| IAfterSaleRpcService.saveRejectOrder | 售后服务 | 字段：orderNo；方向：订单系统 → 售后服务；证据：order-api/OrderController.java |

**现状说明**：

- **鲸品云 → 订单系统（现状）**：鲸品云开放平台通过 HTTP 回调或定时拉取，将正向单/逆向单/赔偿单的核销账单推送至订单系统。订单系统通过 `JpyOrderNoticeService` / `JpyRefundedNoticeService` 接收并落库，完成财务对账与订单状态同步。
- **订单系统 → 鲸品云（出向）**：定时任务调用 `JpyForwardPullJob` 拉取未核销账单，`JpyOpenPlatformClient` 负责签名与 HTTP 调用。
"""

# 两种真正的列表式契约声明：极简接口行 / 带契约子句
DECLARATIVE_DOC = """# 跨代码库数据交互

- POST /api/pay/deduct
- 订单落库回调：调用 `IAfterSaleRpcService.syncOrder`；字段：orderNo；方向：订单系统 → 售后服务
"""


def test_narrative_list_items_not_parsed_as_contracts():
    """业务流说明里的列表项（类名只是被提及）不入账。"""
    parsed = parse_interaction_entries(NARRATIVE_DOC, SOURCE, BINDINGS)
    ifaces = [e.get("iface") for e in parsed]
    assert len(parsed) == 1, ifaces
    assert "IAfterSaleRpcService.saveRejectOrder" in ifaces[0]
    assert not any("JpyOrderNoticeService" == (i or "") for i in ifaces)


def test_declarative_list_items_still_parsed():
    """极简接口行 / 带契约子句的列表项仍入账（不把列表通路关死）。"""
    parsed = parse_interaction_entries(DECLARATIVE_DOC, SOURCE, BINDINGS)
    keys = " ".join((e.get("iface") or "") for e in parsed)
    assert "/api/pay/deduct" in keys, keys
    assert "IAfterSaleRpcService.syncOrder" in keys, keys


def test_gate_no_false_direction_issue_from_narrative():
    """端到端：叙述行不再产生「未写明可用的调用方向」误报。"""
    res = inspect_research_interaction(NARRATIVE_DOC, SOURCE, BINDINGS,
                                       require_direction=True, require_evidence=False)
    assert not any("未写明可用的调用方向" in i for i in res["issues"]), res["issues"]
    assert res["entries"] == 1
