"""evaluate_confirm_gate：确认门判据内核可独立调用，且与 confirm_stage 同源。

背景（方案 §21.2 / B1 完全体 P1）：门禁判据要从控制面搬到执行面算。
本轮先把 confirm_stage 的判据段原样抽成 evaluate_confirm_gate()，
服务端与节点共用同一份实现。这组测试锁定三件事：

1. **等价性**：evaluate_confirm_gate 抛的门禁与 confirm_stage 抛的完全一致
   （同一场景、同一 pending 内容）——杜绝「搬出去之后判据漂移」；
2. **纯计算**：调用前后不写库（state 不变），confirm_stage 才做状态转移；
3. **豁免参数**：节点不传豁免参数时拿到原始门禁（reflection_unmet 仍在），
   服务端传 exempt_reason 时放行——这是「豁免留服务端」的分工基础。
"""

import pytest

from forge.stage_gate import UpstreamPendingError
from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator


@pytest.fixture
def orch_unlocked():
    """多库 + 已播种 research 的编排器，plan 阶段有未闭环台账 → 确认门会拦。"""
    o = make_orchestrator()
    return o


async def _seed_ledger(o):
    await o.sync_ledger_from_research(REQ, CB_ORDER)
    await o.sync_ledger_from_research(REQ, CB_PAY)


@pytest.mark.asyncio
async def test_evaluate_gate_matches_confirm_stage_pending(seeded):
    """同一场景下，内核抛的 pending 与 confirm_stage 抛的逐项一致。"""
    o = seeded
    await _seed_ledger(o)
    with pytest.raises(UpstreamPendingError) as a:
        await o.evaluate_confirm_gate(REQ, "plan", codebase_id=CB_ORDER)
    with pytest.raises(UpstreamPendingError) as b:
        await o.confirm_stage(REQ, "plan", codebase_id=CB_ORDER)
    assert a.value.pending == b.value.pending


@pytest.mark.asyncio
async def test_evaluate_gate_is_read_only(seeded):
    """纯计算：调用内核前后，阶段状态（含台账）不变。"""
    o = seeded
    await _seed_ledger(o)
    before = await o.state.list_states(REQ)
    with pytest.raises(UpstreamPendingError):
        await o.evaluate_confirm_gate(REQ, "plan", codebase_id=CB_ORDER)
    after = await o.state.list_states(REQ)
    assert before == after


@pytest.mark.asyncio
async def test_evaluate_gate_unexempted_keeps_reflection_block():
    """节点不传豁免参数 → 保留原始反思门阻塞（豁免只留服务端做）。

    用最小桩直接构造 GateService，避免依赖完整编排器的其它门禁：
    一个 reflection_unmet 的 state + gate_on_confirm 策略，节点侧不传
    exempt_reason 时 evaluate_confirm_gate 必须照样拦下（pending 含反思门）。
    """
    from forge.gate_service import GateService
    from forge.stage_config import REFLECTION_GATE_KEY

    class StubPipeline:
        async def effective_pipeline(self, requirement_id):
            return {"stages": {"plan": {"label": "规划"}}}

        async def effective_stage(self, requirement_id, stage_id):
            return {"id": stage_id, "label": "规划"}

    class StubConfig:
        def ledger_source_stage(self):
            return "research"

        def reflection_policy(self, stage_id, stage=None):
            return {"gate_on_confirm": True}

    class StubState:
        async def list_states(self, requirement_id):
            return {}

        async def get_state(self, requirement_id, stage_id, codebase_id=None):
            return {
                "status": "draft",
                "draft_content": "正文",
                "reflection": {"items": [{"criterion": "验收项", "met": False,
                                          "comment": "未达标"}]},
            }

        def is_confirmed(self, state):
            return bool(state and state.get("status") == "confirmed")

    async def no_pending(*a, **k):
        return []

    svc = GateService(state=StubState(), pipeline=StubPipeline(), config=StubConfig(),
                      extract_pending_items=no_pending,
                      get_own_pending=no_pending)
    with pytest.raises(UpstreamPendingError) as ei:
        await svc.evaluate_confirm_gate(REQ, "plan")
    assert REFLECTION_GATE_KEY in ei.value.pending
    assert ei.value.pending[REFLECTION_GATE_KEY]["blocked_by"] == "reflection_unmet"

    # 服务端带豁免理由 → 反思门被解（其它门禁无阻塞时）
    out = await svc.evaluate_confirm_gate(REQ, "plan", exempt_reason="人工已核对")
    assert REFLECTION_GATE_KEY not in out["pending"]
    assert out["exemptions"] and out["exemptions"]["reason"] == "人工已核对"


@pytest.mark.asyncio
async def test_node_build_confirm_gate_maps_pending_to_structured_blockers():
    """节点上报：pending 转成带 blocked_by / entries 的结构化 blockers（P2）。"""
    from forge.gate_service import UpstreamPendingError
    from forge_agent.config import NodeConfig
    from forge_agent.runner import _build_confirm_gate

    class StubOrch:
        async def evaluate_confirm_gate(self, requirement_id, stage, codebase_id=None):
            raise UpstreamPendingError({
                "interaction_ledger": {
                    "name": "跨系统交互契约", "blocked_by": "interaction_ledger",
                    "items": [{"text": "C-1 未确认"}],
                    "entries": [{"id": "C-1", "status": "draft"}],
                },
                "some_upstream_stage": {
                    "name": "上游阶段", "items": [{"text": "有未勾选项"}],
                },
            }, stage_id=stage)

    cfg = NodeConfig(node_id="node1", server="http://x", token="t")
    out = await _build_confirm_gate(StubOrch(), REQ, "plan", None, cfg,
                                    {"config_version": "v1"})
    assert out["passed"] is False
    assert out["scope"] == "confirm"
    assert out["node_id"] == "node1"
    assert out["config_version"] == "v1"
    by_code = {b["code"]: b for b in out["blockers"]}
    assert by_code["interaction_ledger"]["blocked_by"] == "interaction_ledger"
    assert by_code["interaction_ledger"]["entries"] == [{"id": "C-1", "status": "draft"}]
    assert by_code["upstream_pending"]["upstream_stage"] == "some_upstream_stage"


@pytest.mark.asyncio
async def test_node_build_confirm_gate_pass_when_no_pending():
    """无阻塞 → passed=true。"""
    from forge_agent.config import NodeConfig
    from forge_agent.runner import _build_confirm_gate

    class StubOrch:
        async def evaluate_confirm_gate(self, requirement_id, stage, codebase_id=None):
            return {"pending": {}, "stage": {}, "state": {}}

    cfg = NodeConfig(node_id="node1", server="http://x", token="t")
    out = await _build_confirm_gate(StubOrch(), REQ, "plan", None, cfg, {})
    assert out["passed"] is True and out["blockers"] == []


@pytest.mark.asyncio
async def test_node_build_confirm_gate_failsafe_on_error():
    """门禁计算抛异常 → 返回 None，不误伤执行结果。"""
    from forge_agent.config import NodeConfig
    from forge_agent.runner import _build_confirm_gate

    class BrokenOrch:
        async def evaluate_confirm_gate(self, *a, **k):
            raise RuntimeError("本机 git 挂了")

    cfg = NodeConfig(node_id="node1", server="http://x", token="t")
    out = await _build_confirm_gate(BrokenOrch(), REQ, "plan", None, cfg, {})
    assert out is None
