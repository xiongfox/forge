"""需求级「一键清空全部产出」：reset_requirement_outputs。

覆盖：
  - 六个阶段产出文档（含内部待确认 / 已确认事项）被删除，删除后 list_states 一条不剩；
  - 跨系统交互契约台账**整条记录删除**（条目 / 候选 / 墓碑 / 归档 / frozen_at / cleared_at
    一并清空，不留「已清空 · 待重建」中间态），ledger_enabled 关闭时不处理；
  - 评审范围待确认事项被清空；
  - 保留项：代码库绑定 / 阶段提示词覆盖 / 需求原文 不受影响（此处主要校验台账与阶段记录边界）。
"""

import pytest

from forge.stage_ledger import LEDGER_STAGE_ID, ledger_auto_ingest_allowed

from conftest import (
    REQ,
    CB_ORDER,
    CB_PAY,
    make_orchestrator,
    seed_downstream,
)


async def _seed(orch):
    """铺满：双系统 research/plan/build 产出 + 评审范围确认状态 + 台账入账。"""
    seed_downstream(orch)
    orch.forge_db.scope_states[""] = {"signature": "x", "items": {}}
    orch.forge_db.scope_states[CB_ORDER] = {"signature": "y", "items": {}}
    orch.forge_db.scope_states[CB_PAY] = {"signature": "z", "items": {}}
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    return orch


async def test_reset_clears_stages_ledger_and_scope():
    orch = await _seed(make_orchestrator())
    # 前置断言：台账已入账、阶段文档存在
    entries = await orch.get_ledger_entries(REQ)
    assert len(entries) > 0
    states = await orch.state.list_states(REQ)
    real_before = [(s, c) for (s, c) in states if s != LEDGER_STAGE_ID]
    assert len(real_before) == 6  # research/plan/build × 2 系统

    summary = await orch.reset_requirement_outputs(REQ, operator="human", clear_ledger=True)

    # 1) 阶段产出文档被清空（虚拟台账记录也一并删除，不再留「待重建」空壳）
    states = await orch.state.list_states(REQ)
    assert states == {}, f"仍有阶段记录残留：{list(states)}"
    assert summary["stages_cleared"] == 6

    # 2) 台账记录被彻底删除：读取为「从未生成」，没有 cleared_at / 归档 / 条目
    assert summary["ledger"] is not None
    assert summary["ledger"]["discarded"] is True
    assert summary["ledger"]["entries_before"] > 0
    assert summary["ledger"]["records_deleted"] == 1
    st = await orch.get_ledger_state(REQ) or {}
    assert st == {}, f"台账记录应被删除，实际残留：{sorted(st)}"
    assert await orch.get_ledger_entries(REQ) == []
    # 懒入账重新可用（没有 cleared_at 挡着），但 research 已清空 → 不会凭空长出条目
    assert ledger_auto_ingest_allowed(st) is True

    # 3) 评审范围待确认事项被清空
    assert orch.forge_db.scope_states == {}
    assert summary["review_scope_cleared"] >= 1


async def test_reset_keeps_boundaries_when_ledger_disabled():
    """ledger_enabled 关闭时：仍清空阶段文档 + 评审范围，但不触碰台账（也无台账可清）。"""
    orch = await _seed(make_orchestrator())
    # 关掉台账开关
    orch.ledger_config = dict(orch.ledger_config or {})
    orch.ledger_config["enabled"] = False
    assert orch.ledger_enabled() is False

    # 先手工放一条台账记录模拟「禁用前残留」
    await orch.state._persist(REQ, LEDGER_STAGE_ID, {
        "requirement_id": REQ, "stage_id": LEDGER_STAGE_ID, "codebase_id": "",
        "status": "draft", "draft_content": "x", "entries": [{"id": "C-1"}], "updated_at": "t",
    }, None)

    summary = await orch.reset_requirement_outputs(REQ, clear_ledger=True)
    assert summary["ledger"] is None  # 未启用，不处理台账
    # 阶段文档清空
    states = await orch.state.list_states(REQ)
    real = [(s, c) for (s, c) in states if s != LEDGER_STAGE_ID]
    assert real == []
    # 台账残留记录仍在（未启用时不处理）
    ledger_rec = states.get((LEDGER_STAGE_ID, ""))
    assert ledger_rec is not None
    assert orch.forge_db.scope_states == {}


async def test_reset_is_idempotent():
    """连续两次清空不应报错，第二次应为空操作。"""
    orch = await _seed(make_orchestrator())
    await orch.reset_requirement_outputs(REQ)
    summary2 = await orch.reset_requirement_outputs(REQ)
    assert summary2["stages_cleared"] == 0
    assert (summary2["ledger"] is None
            or summary2["ledger"]["entries_before"] == 0)
    states = await orch.state.list_states(REQ)
    assert states == {}


async def test_reset_drops_candidates_tombstones_and_archive():
    """重置需求必须把「跨系统契约相关的一切」清掉：候选池、墓碑、归档、定稿标记。"""
    orch = await _seed(make_orchestrator())
    st = await orch.get_ledger_state(REQ) or {}
    st.update({
        "candidates": [{"id": "K-aaaaaaaa", "iface": "POST /x", "admission": "single"}],
        "removed_history": [{"id": "C-9", "fingerprint": "fp"}],
        "archived_content": "旧台账文档",
        "archived_history": [{"kind": "reset", "content": "旧台账文档"}],
        "frozen_at": "2026-11-01T00:00:00",
        "cleared_at": "2026-11-01T00:00:00",
    })
    await orch._save_ledger_state(REQ, st)

    summary = await orch.reset_requirement_outputs(REQ)

    assert summary["ledger"]["candidates_before"] == 1
    assert summary["ledger"]["removed_before"] == 1
    assert summary["ledger"]["archived_len"] > 0
    assert summary["ledger"]["frozen_at_before"]
    assert await orch.get_ledger_state(REQ) == {}
