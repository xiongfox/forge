"""confirm 双轨判据（方案 §22.3）：优先消费节点有效结论，失效则回落服务端现算。

锁定三件事：
1. **有效结论**：scope=confirm + 指纹匹配 → 返回还原的 pending（confirm_stage 据此跳过判据）；
2. **三种回落**：无记录 / scope 不符 / 指纹失配 / 无指纹 → 返回 None（服务端现算，单机不回归）；
3. **指纹敏感性**：产出/reflection/台账任一变化 → 指纹变 → 回落，绝不拿旧结论放行。
"""

import pytest

import forge.api.confirm as confirm_api
from forge.gate_service import gate_input_fingerprint

REQ = "requirements:r1"
STAGE = "plan"
CB = "requirement_codebases:x"


class FakeDB:
    def __init__(self, result):
        self.result = result

    async def get_gate_result(self, requirement_id, stage, codebase_id=None):
        return self.result


class FakeState:
    def __init__(self, states):
        self._states = states

    async def list_states(self, requirement_id):
        return self._states


def _states(content="正文"):
    return {(STAGE, CB): {"status": "draft", "draft_content": content,
                          "reflection": {"items": []}}}


def _result(fp, *, scope="confirm", blockers=None):
    return {
        "scope": scope,
        "input_fingerprint": fp,
        "config_version": "v1",
        "blockers": blockers or [],
    }


@pytest.mark.asyncio
async def test_valid_confirm_blockers_return_pending(monkeypatch):
    states = _states()
    fp = gate_input_fingerprint(states, "v1")
    blockers = [{
        "code": "interaction_ledger", "blocked_by": "interaction_ledger",
        "detail": "台账未闭环", "items": [{"text": "C-1"}],
        "entries": [{"id": "C-1", "status": "draft"}],
    }]
    monkeypatch.setattr(confirm_api, "db", FakeDB(_result(fp, blockers=blockers)))
    monkeypatch.setattr(confirm_api, "state", FakeState(states))
    pending = await confirm_api._validated_gate_pending(REQ, STAGE, CB)
    assert pending is not None
    assert pending["interaction_ledger"]["blocked_by"] == "interaction_ledger"
    assert pending["interaction_ledger"]["entries"] == [{"id": "C-1", "status": "draft"}]


@pytest.mark.asyncio
async def test_no_result_falls_back(monkeypatch):
    monkeypatch.setattr(confirm_api, "db", FakeDB(None))
    monkeypatch.setattr(confirm_api, "state", FakeState(_states()))
    assert await confirm_api._validated_gate_pending(REQ, STAGE, CB) is None


@pytest.mark.asyncio
async def test_wrong_scope_falls_back(monkeypatch):
    states = _states()
    fp = gate_input_fingerprint(states, "v1")
    monkeypatch.setattr(confirm_api, "db", FakeDB(_result(fp, scope="pre_run")))
    monkeypatch.setattr(confirm_api, "state", FakeState(states))
    assert await confirm_api._validated_gate_pending(REQ, STAGE, CB) is None


@pytest.mark.asyncio
async def test_no_fingerprint_falls_back(monkeypatch):
    states = _states()
    r = _result(None)
    r["input_fingerprint"] = ""
    monkeypatch.setattr(confirm_api, "db", FakeDB(r))
    monkeypatch.setattr(confirm_api, "state", FakeState(states))
    assert await confirm_api._validated_gate_pending(REQ, STAGE, CB) is None


@pytest.mark.asyncio
async def test_stale_fingerprint_falls_back(monkeypatch):
    """产出在节点跑完后被编辑 → 指纹失配 → 回落服务端现算（不能拿旧结论放行）。"""
    old_states = _states("旧正文")
    fp = gate_input_fingerprint(old_states, "v1")
    new_states = _states("被人工改过的正文")
    monkeypatch.setattr(confirm_api, "db", FakeDB(_result(fp)))
    monkeypatch.setattr(confirm_api, "state", FakeState(new_states))
    assert await confirm_api._validated_gate_pending(REQ, STAGE, CB) is None


@pytest.mark.asyncio
async def test_reflection_change_invalidates_fingerprint():
    """指纹覆盖 reflection：反思重做后同一产出也失配。"""
    a = {(STAGE, CB): {"status": "draft", "draft_content": "同",
                       "reflection": {"items": [{"met": True}]}}}
    b = {(STAGE, CB): {"status": "draft", "draft_content": "同",
                       "reflection": {"items": [{"met": False}]}}}
    assert gate_input_fingerprint(a, "v1") != gate_input_fingerprint(b, "v1")


def test_human_confirmed_change_invalidates_fingerprint():
    """指纹必须覆盖人工确认痕：模型预勾选条目确认后只追加 human_confirmed_items，
    draft/confirmed/status 都不变——漏了它，节点判 pending 的旧结论会一直被判
    「新鲜」，用户确认完仍无限 409（2026-12-22 构建阶段实测）。"""
    a = {(STAGE, CB): {"status": "draft", "draft_content": "同",
                       "human_confirmed_items": ["甲"]}}
    b = {(STAGE, CB): {"status": "draft", "draft_content": "同",
                       "human_confirmed_items": ["甲", "乙"]}}
    assert gate_input_fingerprint(a, "v1") != gate_input_fingerprint(b, "v1")


@pytest.mark.asyncio
async def test_pending_override_skips_server_gate(seeded):
    """confirm_stage 传 pending_override={} → 跳过服务端判据（即便服务端判据会拦）。"""
    from conftest import CB_ORDER, REQ as R
    from forge.stage_gate import UpstreamPendingError

    o = seeded
    await o.sync_ledger_from_research(R, CB_ORDER)
    # 服务端现算会拦（台账未闭环）
    with pytest.raises(UpstreamPendingError):
        await o.evaluate_confirm_gate(R, "plan", codebase_id=CB_ORDER)
    # 传空 override（节点结论 passed）→ 跳过判据，不拦
    out = await o.evaluate_confirm_gate(R, "plan", codebase_id=CB_ORDER, pending_override={})
    assert out["pending"] == {}


def test_gate_result_fresh_same_criteria_as_validate(monkeypatch):
    """gate_result_fresh 与 confirm 消费判据同源：新鲜/失配/错 scope/无指纹结论一致。"""
    from forge.gate_service import gate_result_fresh

    states = _states("当前正文")
    fresh_fp = gate_input_fingerprint(states, "v1")
    stale_fp = gate_input_fingerprint(_states("旧正文"), "v1")
    # 新鲜
    assert gate_result_fresh(_result(fresh_fp), states) is True
    # 指纹失配
    assert gate_result_fresh(_result(stale_fp), states) is False
    # 错 scope
    assert gate_result_fresh(_result(fresh_fp, scope="pre_run"), states) is False
    # 无指纹
    assert gate_result_fresh(_result(""), states) is False
    # 空结论
    assert gate_result_fresh(None, states) is False
