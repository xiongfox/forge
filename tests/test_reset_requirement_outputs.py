"""需求级「一键清空全部产出」：reset_requirement_outputs。

覆盖：
  - 六个阶段产出文档（含内部待确认 / 已确认事项）被删除，删除后 list_states 仅剩台账虚拟阶段；
  - 跨系统交互契约台账被重置（旧条目归档、落 cleared_at），ledger_enabled 关闭时不处理；
  - 评审范围待确认事项被清空；
  - 保留项：代码库绑定 / 阶段提示词覆盖 / 需求原文 不受影响（此处主要校验台账与阶段记录边界）。
"""

import pytest

from forge.stage_ledger import LEDGER_STAGE_ID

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

    # 1) 阶段产出文档被清空（仅剩虚拟台账记录）
    states = await orch.state.list_states(REQ)
    real_after = [(s, c) for (s, c) in states if s != LEDGER_STAGE_ID]
    assert real_after == [], f"仍有阶段记录残留：{real_after}"
    assert summary["stages_cleared"] == 6

    # 2) 台账被重置并归档
    assert summary["ledger"] is not None
    st = await orch.get_ledger_state(REQ) or {}
    assert st.get("cleared_at"), "台账应落 cleared_at"
    assert st.get("entries") == []
    assert (summary["ledger"].get("entries_before") or 0) > 0
    assert (summary["ledger"].get("archived_len") or 0) > 0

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
    assert (summary2["ledger"] is None or summary2["ledger"].get("entries_before") == 0)
    states = await orch.state.list_states(REQ)
    assert [(s, c) for (s, c) in states if s != LEDGER_STAGE_ID] == []
