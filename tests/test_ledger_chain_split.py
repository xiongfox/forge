"""多元链路自动拆成二元契约组（不依赖模型自觉写 flow 声明）。

覆盖：
  - 方向段复合链 `方向：A → B → C` 自动逐跳拆分（共享流、ID 前缀体现链位）；
  - 反向书写 `方向：C ← B ← A` 整体反转后拆分；
  - 文字说明里的链路自动建流，逐跳表格行归入同一条流；
  - 外部三方（未绑定）直调行不再被「两绑定兜底」错配到无关绑定系统（悬空伪节点）；
  - 状态机 / 流程图文案（无绑定节点）不会误建流。
"""

from conftest import (
    CB_ORDER,
    CB_PAY,
    REQ,
    make_orchestrator,
)

from forge.stage_ledger import parse_interaction_entries

BINDS = [
    {"id": CB_ORDER, "name": "订单系统"},
    {"id": CB_PAY, "name": "支付系统"},
]
SRC_ORDER = {"id": CB_ORDER, "name": "订单系统"}


# ---------------------------------------------------------------------------
# 解析层
# ---------------------------------------------------------------------------
def test_composite_direction_row_splits_into_hops():
    text = """## 跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/balance | 订单系统 | 余额查询链：方向：POS终端 → 订单系统 → 冶商三方渠道；字段：cardNo（BalanceReq）；证据：order-core/OrderPosQueryService.java |
"""
    entries = parse_interaction_entries(text, SRC_ORDER, BINDS)
    # 一条复合行 → 两条二元契约（逐跳），不再压成「首 → 中」丢尾跳
    assert len(entries) == 2
    hop1, hop2 = entries
    assert (hop1["caller"], hop1["callee"]) == ("POS终端", "订单系统")
    assert (hop2["caller"], hop2["callee"]) == ("订单系统", "冶商三方渠道")
    # 同一条链路流；第 2 跳的路由以第 1 跳为前缀（route 仅用于流视图分组，不进 ID）
    assert hop1["flow"] and hop1["flow"] == hop2["flow"]
    assert hop1["flow_code"] == hop2["flow_code"]
    assert hop2["route"].startswith(hop1["route"] + ".")
    # 解析阶段只算 flow/route 等结构化字段，不分配 ID（ID 由入账层 merge_entries 统一分配为 C-N）
    assert hop1.get("id", "") == ""
    assert hop2.get("id", "") == ""
    # 外部三方 → 确定性伪节点（悬空），不是猜出来的绑定系统
    assert hop2["peer_id"].startswith("ext:")
    # 第 1 跳（POS 终端 → 订单系统）从订单系统视角看，本系统之外的一方是 POS 终端，
    # 因此对端也应是外部伪节点——旧实现把 peer 写成「本系统自己」，影响文案会自指。
    assert hop1["peer_id"].startswith("ext:")
    assert hop1["callee_id"] == CB_ORDER


def test_backward_chain_reversed():
    text = """## 跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| topic: order.paid | 支付系统 | 结果回链：方向：清算渠道 ← 支付系统 ← 订单系统；证据：order-core/OrderPaidListener.java |
"""
    entries = parse_interaction_entries(text, SRC_ORDER, BINDS)
    assert len(entries) == 2
    hop1, hop2 = entries
    # 反向书写整体反转：订单 → 支付 → 清算渠道
    assert (hop1["caller"], hop1["callee"]) == ("订单系统", "支付系统")
    assert (hop2["caller"], hop2["callee"]) == ("支付系统", "清算渠道")
    assert hop1["flow_code"] == hop2["flow_code"]


def test_prose_chain_groups_perhop_rows():
    """文字说明里的链路自动建流：逐跳表格行（模型未写 flow 声明）归入同一条流。"""
    text = """## 跨代码库数据交互

余额查询链路为 POS终端 → 订单系统 → 冶商三方，订单系统直接 HTTP 调用冶商。

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /rpc/posQuery | POS终端 | 余额查询；方向：POS终端 → 订单系统；证据：order-core/OrderPosQueryService.java |
| POST /rpc/yeShangQuery | 冶商三方 | 订单→冶商 HTTP 直调；方向：订单系统 → 冶商三方；证据：order-core/OrderPosYeshangCardFacade.java |
"""
    entries = parse_interaction_entries(text, SRC_ORDER, BINDS)
    assert len(entries) == 2
    e1, e2 = entries
    # 两跳都归入散文链路派生的同一条流（节点名一致：POS终端 / 订单系统 / 冶商三方）
    assert e1["flow"] and e1["flow"] == e2["flow"]
    assert e2["route"].startswith(e1["route"] + ".")


def test_external_direct_call_not_mispaired_to_default_peer():
    """「订单系统 → 冶商三方」不得被「只绑两个系统 → 另一个就是对端」的兜底错配成支付系统。"""
    text = """## 跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /rpc/queryBalance | 冶商三方 | 订单→冶商 HTTP 直调；方向：订单系统 → 冶商三方；证据：order-core/OrderPosYeshangCardFacade.java |
"""
    entries = parse_interaction_entries(text, SRC_ORDER, BINDS)
    assert len(entries) == 1
    e = entries[0]
    assert e["callee"] == "冶商三方"
    assert e["peer_id"].startswith("ext:")       # 悬空伪节点
    assert e["peer_id"] != CB_PAY                 # 绝不落到无关绑定系统


def test_external_direct_call_with_bound_system_mention_in_prose():
    """详情散文提到绑定系统名（如「三方直调，不经支付系统」）不得让 ext 伪节点守卫失效——
    守卫只看「对端系统」列单元格，不看整行文本（否则伪节点永远落不下去，回落两绑定兜底错配）；
    且方向另一侧补全进 caller_id/callee_id，单跳路径的方向也要齐备（不再恒「方向待标注」）。"""
    text = """## 跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| 冶商购物卡余额查询（三方直调，不经支付系统） | 冶商三方渠道 | 字段：cardNo；方向：订单系统 → 冶商三方；证据：order-core/OrderPosYeshangCardFacade.java |
"""
    entries = parse_interaction_entries(text, SRC_ORDER, BINDS)
    assert len(entries) == 1
    e = entries[0]
    assert e["callee"] == "冶商三方"
    assert e["peer_id"].startswith("ext:")
    assert e["peer_id"] != CB_PAY
    # 方向两侧 id 齐备（调用方命中绑定 + 被调方伪节点）
    assert e["caller_id"] == CB_ORDER
    assert e["callee_id"].startswith("ext:")


def test_state_machine_prose_not_a_flow():
    """「待支付 → 已支付 → 已退款」这类状态机文案（无绑定节点）不得建流。"""
    text = """## 跨代码库数据交互

订单状态机为 待支付 → 已支付 → 已退款 → 已关闭。

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 支付系统 | 扣款；方向：订单系统 → 支付系统；证据：order-core/PayClient.java |
"""
    entries = parse_interaction_entries(text, SRC_ORDER, BINDS)
    assert len(entries) == 1
    e = entries[0]
    assert e["flow"] == ""                        # 未建流
    assert (e["caller"], e["callee"]) == ("订单系统", "支付系统")


# ---------------------------------------------------------------------------
# 入账层（经编排器：拆分结果落库、悬空过滤、路径 ID 唯一）
# ---------------------------------------------------------------------------
async def test_ingest_splits_composite_chain_into_ledger():
    orch = make_orchestrator()
    research = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/balance | 订单系统 | 余额查询链：方向：POS终端 → 订单系统 → 冶商三方渠道；字段：cardNo（BalanceReq）；证据：order-core/OrderPosQueryService.java |
| POST /api/pay/deduct | 支付系统 | 扣款；方向：订单系统 → 支付系统；证据：order-core/PayClient.java |

## 三、业务影响范围

影响余额查询链路与扣款链路。
"""
    orch.state.put("research", CB_ORDER, research, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    entries = await orch.get_ledger_entries(REQ)
    by_caller_callee = {(e["caller"], e["callee"]): e for e in entries}
    # 复合行拆成 2 条 + 普通行 1 条
    assert len(entries) == 3
    hop1 = by_caller_callee[("POS终端", "订单系统")]
    hop2 = by_caller_callee[("订单系统", "冶商三方渠道")]
    deduct = by_caller_callee[("订单系统", "支付系统")]
    # 链路两跳同流、ID 均为自增唯一键 C-N、外部三方悬空
    assert hop1["flow_code"] == hop2["flow_code"] and hop1["flow_code"]
    assert hop1["id"].startswith("C-") and hop1["id"][2:].isdigit()
    assert hop2["id"].startswith("C-") and hop2["id"][2:].isdigit()
    assert hop1["id"] != hop2["id"]
    assert hop2["route"].startswith(hop1["route"] + ".")
    assert hop2["peer_id"].startswith("ext:")
    assert hop2["dangling"] is True
    # 普通二元条目：只有订单系统一侧调研 → 只有订单侧代码依据，按新口径停在待确认
    #（自动确认要求双方系统代码都能佐证，单侧自证不再算闭环）
    assert deduct["status"] == "draft"
    assert set(deduct["evidence_sides"].keys()) == {CB_ORDER}
    # 全部 ID 唯一
    ids = [e["id"] for e in entries]
    assert len(ids) == len(set(ids))


async def test_reingest_repairs_mispaired_external_direct_call():
    """旧数据修复（真实 C-6 场景）：对端被兜底错配成支付系统、方向 id 残缺的存量条目，
    force 重入账时被解析修正认回**同一条**（pair 变化靠「来源系统 + iface 字面一致」兜底匹配），
    对端 / 方向一并纠正为 ext 伪节点，不产生重复条目。

    状态为待确认：对端是外部三方（无绑定代码库），永远凑不齐「双方代码佐证」，
    须由人工确认——这正是新口径要表达的「跨系统契约不承认单侧自证」。"""
    orch = make_orchestrator()
    research = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| 冶商购物卡余额查询（三方直调，不经支付系统） | 冶商三方渠道 | 字段：cardNo；方向：订单系统 → 冶商三方；证据：order-core/OrderPosYeshangCardFacade.java |

## 三、业务影响范围

余额查询链路。
"""
    orch.state.put("research", CB_ORDER, research, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    state = await orch.get_ledger_state(REQ)
    assert len(state["entries"]) == 1
    # 模拟旧数据：对端错配成支付系统、方向 id 双缺、状态草稿
    ent = state["entries"][0]
    ent.update({"peer": "支付系统", "peer_id": CB_PAY,
                "pair": sorted([CB_ORDER, CB_PAY]), "systems": [CB_ORDER, CB_PAY],
                "caller_id": "", "callee_id": "", "status": "draft"})
    await orch._save_ledger_state(REQ, state)

    await orch.sync_ledger_from_research(REQ, CB_ORDER, force=True)
    entries = await orch.get_ledger_entries(REQ)
    # 修正同一条而非新增重复条目
    assert len(entries) == 1
    fixed = entries[0]
    assert fixed["peer_id"].startswith("ext:")
    assert fixed["callee_id"].startswith("ext:")
    assert fixed["caller_id"] == CB_ORDER
    assert fixed["peer"] == "冶商三方"
    assert fixed["pair"] == sorted([CB_ORDER, fixed["peer_id"]])
    assert fixed["status"] == "draft"
