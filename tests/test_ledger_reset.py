"""跨系统交互契约台账：清空（reset）与删除单条（remove entry）。

「重建」（rebuild）与「清空」（reset）是两件事，这里的用例锁住两者的差异：
  - rebuild = 清空 + 立刻按各系统 research 重灌；
  - reset   = 只清空，条目从零开始（不自动回填）。
清空必须做到的四件事（缺一条就是隐患）：
  1. 旧文档归档（`archived_content` + `archived_history`），否则无从追溯；
  2. 落 `cleared_at` → `ledger_auto_ingest_allowed` 为 False，否则前端一刷新就把清空填回来；
  3. 全部绑定系统自 plan 起 stale，否则下游拿着作废契约静默通关；
  4. 门禁在「已清空未重建」时继续拦截（否则清空 = 绕过门禁的捷径）。
"""

import pytest

from forge.stage_ledger import ledger_auto_ingest_allowed

from conftest import (
    CB_ORDER,
    CB_PAY,
    REQ,
    RESEARCH_ORDER,
    seed_downstream,
    stale_of,
)


def _ids(entries):
    return [e["id"] for e in entries]


def _clear_stale(orch, stages=("plan", "build"), systems=(CB_ORDER, CB_PAY)):
    """抹掉既有 stale 标记，用于单独验证「本次操作」是否标脏。

    初次全量入账时 C-2 会因两侧契约不同判 conflict，conflict 本身就会传导 stale；
    因此断言「某操作导致了 stale」前必须先把基线清干净。
    """
    for stage in stages:
        for cb in systems:
            rec = orch.state.records.get((stage, cb))
            if rec:
                for k in ("stale", "stale_from", "stale_at"):
                    rec.pop(k, None)


# 含一条「缺方向 / 缺证据」的草稿条目（不会被自动确认），用于验证草稿态专项行为
RES_DEFICIENT = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 支付系统 | 字段：orderNo/amount（PayDeductReq）；方向：订单系统 → 支付系统；时机：下单后扣款；证据：order-core/src/main/java/com/x/order/client/PayClient.java |
| POST /api/pay/cancel | 支付系统 | 字段：orderNo（PayCancelReq）；时机：取消订单时（方向待标注，证据待补） |

## 三、业务影响范围

订单域与支付域联调。
"""


def _draft_of(entries):
    return next(e for e in entries if e["status"] != "confirmed")


# ---------------------------------------------------------------------------
# 懒入账判定（纯函数）
# ---------------------------------------------------------------------------
def test_auto_ingest_allowed_matrix():
    # 从没入过账 → 允许懒入账（兼容「台账功能上线前 research 已确认」的存量需求）
    assert ledger_auto_ingest_allowed({}) is True
    # 已入过账 → 不重复
    assert ledger_auto_ingest_allowed({"draft_content": "# 台账"}) is False
    # 主动清空且仍为空 → 不许回填（这是清空按钮能不能生效的关键）
    assert ledger_auto_ingest_allowed({"cleared_at": "t", "entries": []}) is False
    # 清空后又重新入过账（entries 非空）→ 视为未清空
    assert ledger_auto_ingest_allowed({"cleared_at": "t", "entries": [{"id": "C-1"}]}) is True


# ---------------------------------------------------------------------------
# 清空
# ---------------------------------------------------------------------------
async def test_reset_clears_entries_and_archives(seeded):
    orch = seeded
    await orch.ingest_interaction_ledger(REQ)
    before = await orch.get_ledger_state(REQ)
    assert before["entries"] and before["next_serial"] > 1

    res = await orch.reset_interaction_ledger(REQ)

    st = await orch.get_ledger_state(REQ)
    assert st["entries"] == []
    assert st["next_serial"] == 1          # 重置语义：ID 从 C-1 重新发号
    assert st["sources"] == {}             # 清水位线：下次入账按全量重算
    assert st["draft_content"] == "" and st["confirmed_content"] == ""
    assert st["status"] == "draft"
    assert st["cleared_at"] and st["cleared_by"] == "human"
    assert st["revision"] == before["revision"] + 1
    # 旧文档归档：全文可追溯 + 历史留痕（kind 标明是清空还是重建）
    assert st["archived_content"] == before["draft_content"]
    assert st["archived_history"][-1]["kind"] == "reset"
    assert res["entries_before"] == len(before["entries"])
    assert res["total"] == 0


async def test_reset_does_not_refill_on_next_read(seeded):
    """清空后读取台账不应触发懒入账把条目填回来（否则前端点完清空又满血）。"""
    orch = seeded
    await orch.ingest_interaction_ledger(REQ)
    await orch.reset_interaction_ledger(REQ)

    st = await orch.get_ledger_state(REQ)
    assert ledger_auto_ingest_allowed(st) is False
    # 服务端 GET 的判定就是这一行，模拟一次：不允许 → 不入账 → 仍为空
    if ledger_auto_ingest_allowed(st):
        await orch.ingest_interaction_ledger(REQ)
    assert (await orch.get_ledger_state(REQ))["entries"] == []

    # 用户主动「重新归并」后清空语义结束（水位线 / cleared 标记都被新产出覆盖）
    await orch.ingest_interaction_ledger(REQ, force=True)
    st2 = await orch.get_ledger_state(REQ)
    assert st2["entries"] and "cleared_at" not in st2


async def test_reset_marks_all_systems_stale(orch):
    seed_downstream(orch)
    await orch.ingest_interaction_ledger(REQ)
    _clear_stale(orch)      # 初次入账的 conflict 传导会留下基线 stale，先抹掉

    await orch.reset_interaction_ledger(REQ)

    # 清空后一份契约都不剩：两个系统的 plan / build 都必须提示重跑
    assert stale_of(orch, "plan", CB_ORDER) and stale_of(orch, "plan", CB_PAY)
    assert stale_of(orch, "build", CB_PAY)


async def test_reset_gate_blocks_until_reingested(seeded):
    orch = seeded
    await orch.ingest_interaction_ledger(REQ)
    await orch.reset_interaction_ledger(REQ)

    gate = await orch.check_ledger_gate(REQ, "plan", CB_PAY)
    assert gate["ok"] is False
    assert gate["cleared"] is True         # entries 为空但有明确原因，不是「0 条未闭环」
    assert gate["entries"] == []
    assert "已被清空" in gate["reason"]

    # 重新归并后恢复到常规门禁语义：干净条目自动确认不再拦门禁，仅争议条目（topic: order.paid，
    # 归被调方订单系统）仍拦，且走未闭环清单而非「已清空」
    await orch.ingest_interaction_ledger(REQ, force=True)
    gate2 = await orch.check_ledger_gate(REQ, "plan", CB_ORDER)
    assert gate2["ok"] is False
    assert gate2["cleared"] is False
    assert gate2["entries"]


async def test_reset_is_idempotent(seeded):
    orch = seeded
    await orch.ingest_interaction_ledger(REQ)
    await orch.reset_interaction_ledger(REQ)
    # 再点一次清空：不报错，归档保留第一次的全文（第二次没内容可归档）
    res = await orch.reset_interaction_ledger(REQ)
    assert res["entries_before"] == 0
    st = await orch.get_ledger_state(REQ)
    assert st["entries"] == [] and st["cleared_at"]


# ---------------------------------------------------------------------------
# 删除单条
# ---------------------------------------------------------------------------
async def test_remove_then_reingest_keeps_unique_ids(seeded):
    """自增唯一键 C-N：被删条目若 research 里仍声明，force 重入账会以**新序号**回来
    （自增不回收）；新增契约拿自己的序号，全部存活 ID 保持唯一——下游引用在
    「未删除且内容不变」场景下稳定，删除场景由内容而非 ID 重新对齐。"""
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    first = _ids(await orch.get_ledger_entries(REQ))[0]

    res = await orch.remove_interaction_entry(REQ, first, allow_confirmed=True)
    assert res["removed"] == first
    st = await orch.get_ledger_state(REQ)
    assert first not in _ids(st["entries"])

    # 再入账：原条目仍在 research 声明里 → 契约内容回归（自增下 ID 可能变化）；
    # 新契约 → 新序号，不与存活条目撞
    new_research = RESEARCH_ORDER.replace(
        "\n\n## 三、业务影响范围",
        "\n| POST /api/pay/query | 支付系统 | 字段：orderNo（PayQueryReq）；"
        "方向：订单系统 → 支付系统；证据：order-core/src/main/java/com/x/order/client/PayClient.java |"
        "\n\n## 三、业务影响范围")
    orch.state.put("research", CB_ORDER, new_research, status="confirmed")
    await orch.ingest_interaction_ledger(REQ, force=True)
    entries = await orch.get_ledger_entries(REQ)
    ids = _ids(entries)
    assert len(ids) == len(set(ids))             # 存活 ID 唯一
    assert all(eid.startswith("C-") and eid[2:].isdigit() for eid in ids)
    # 新接口照常入账（自增下 ID 不含「.QUERY」派生码，按内容 iface 校验）
    assert any(e["iface"] == "POST /api/pay/query" for e in entries)


async def test_remove_confirmed_requires_ack_and_stales_peers(seeded):
    orch = seeded
    await orch.ingest_interaction_ledger(REQ)
    entry = (await orch.get_ledger_entries(REQ))[0]
    await orch.confirm_interaction_entry(REQ, entry["id"], codebase_id=CB_ORDER)

    with pytest.raises(ValueError, match="已确认"):
        await orch.remove_interaction_entry(REQ, entry["id"])

    seed_downstream(orch)
    res = await orch.remove_interaction_entry(REQ, entry["id"], allow_confirmed=True)
    assert res["was_confirmed"] is True
    # 已对齐的契约被废弃 → 两个系统都要重跑（不能继续按已删契约施工）
    assert stale_of(orch, "plan", CB_ORDER) and stale_of(orch, "plan", CB_PAY)


async def test_remove_draft_entry_does_not_stale(seeded):
    """删一条还没确认的草稿（缺方向 / 缺证据）→ 双方都还没基于它施工，不必标脏。"""
    orch = seeded
    seed_downstream(orch)
    orch.state.put("research", CB_ORDER, RES_DEFICIENT, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    _clear_stale(orch)
    # 只跑了订单系统一侧 → 全部条目都是单侧待确认；取其中一条（cancel）验证「删草稿不标脏」
    draft = next(e for e in await orch.get_ledger_entries(REQ)
                 if e["iface"] == "POST /api/pay/cancel")
    assert draft["status"] == "draft"

    res = await orch.remove_interaction_entry(REQ, draft["id"])
    assert res["was_confirmed"] is False
    assert not stale_of(orch, "plan", CB_ORDER)
    assert not stale_of(orch, "plan", CB_PAY)


async def test_remove_last_entry_marks_cleared(seeded):
    """删空等价于清空：必须落 cleared_at，否则下次读取会把条目全拉回来。"""
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    for eid in _ids(await orch.get_ledger_entries(REQ)):
        await orch.remove_interaction_entry(REQ, eid, allow_confirmed=True)

    st = await orch.get_ledger_state(REQ)
    assert st["entries"] == []
    assert st["cleared_at"] and st["sources"] == {}
    assert ledger_auto_ingest_allowed(st) is False

    gate = await orch.check_ledger_gate(REQ, "plan", CB_PAY)
    assert gate["ok"] is False and gate["cleared"] is True


async def test_remove_unknown_entry_raises(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    with pytest.raises(ValueError, match="不存在"):
        await orch.remove_interaction_entry(REQ, "C-99")


async def test_remove_on_empty_ledger_raises(orch):
    with pytest.raises(ValueError, match="为空"):
        await orch.remove_interaction_entry(REQ, "C-1")


async def test_remove_records_history(seeded):
    orch = seeded
    orch.state.put("research", CB_ORDER, RES_DEFICIENT, status="confirmed")
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    draft = _draft_of(await orch.get_ledger_entries(REQ))
    await orch.remove_interaction_entry(REQ, draft["id"], codebase_id=CB_PAY)

    st = await orch.get_ledger_state(REQ)
    rec = st["removed_history"][-1]
    assert rec["id"] == draft["id"] and rec["iface"] == draft["iface"]
    assert rec["by"] == CB_PAY and rec["was_confirmed"] is False


# ---------------------------------------------------------------------------
# 重建（rebuild）= 清空 + 立刻重灌，与 reset 的差异
# ---------------------------------------------------------------------------
async def test_rebuild_reingests_and_stales_downstream(orch):
    seed_downstream(orch)
    await orch.ingest_interaction_ledger(REQ)
    first_ids = _ids(await orch.get_ledger_entries(REQ))

    res = await orch.rebuild_interaction_ledger(REQ)

    st = await orch.get_ledger_state(REQ)
    # 与 reset 的差别：条目立刻回来，且 ID 由内容确定性重派生（同 research → 同 ID 集合）
    assert st["entries"] and "cleared_at" not in st
    assert set(_ids(st["entries"])) == set(first_ids)
    assert all(eid.startswith("C-") for eid in _ids(st["entries"]))
    assert res["total"] == len(st["entries"])
    assert "archived_content" in st
    assert st["archived_history"][-1]["kind"] == "rebuild"
    # rebuild 语义上就是「契约台账重建」→ 下游一律重跑（不依赖 ID 变化与否）
    assert stale_of(orch, "plan", CB_ORDER) and stale_of(orch, "plan", CB_PAY)
    assert len(first_ids) == len(st["entries"])
