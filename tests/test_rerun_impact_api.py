"""重跑影响预览端点：判据必须与 `mark_downstream_stale` 逐字对齐，且严格只读。

这条端点的价值全在「口径一致」：如果它自己按 order 索引切下游、或者把已 stale 的
下游再算一次，用户看到的影响面就与实际发生的标脏对不上——比不展示更糟。
所以测试直接钉住三条判据：有产出、未被标脏、按依赖图闭包。
"""

import pytest
from starlette.requests import Request

import forge.api.pipeline as pl


REQ = "requirements:req_test"


class FakeState:
    """只读状态桩：故意不实现任何写方法，端点一旦越界写就会 AttributeError。"""

    def __init__(self, by_stage):
        self._by_stage = by_stage
        self.reads = 0

    async def list_states_for_system(self, requirement_id, codebase_id=None):
        self.reads += 1
        return dict(self._by_stage)


class FakeOrch:
    def __init__(self, stages, order):
        self._stages = stages
        self._order = order
        self.downstream_calls = []

    async def effective_pipeline(self, requirement_id, overrides=None):
        return {"stages": dict(self._stages), "order": list(self._order)}

    def downstream_ids(self, stages, order, stage_id):
        # 与 PipelineService.downstream_ids 同形：这里只保留一条线性链，够验证调用契约
        self.downstream_calls.append((stage_id, list(order)))
        try:
            idx = order.index(stage_id)
        except ValueError:
            return []
        return list(order[idx + 1:])


def _request():
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


@pytest.fixture
def wired(monkeypatch):
    stages = {
        "research": {"name": "调研", "order": 1},
        "plan": {"name": "方案", "order": 2},
        "design": {"name": "设计", "order": 3},
        "build": {"name": "构建", "order": 4},
    }
    order = ["research", "plan", "design", "build"]
    orch = FakeOrch(stages, order)
    # plan（已产出未 stale）、design（已确认但已被标脏）、build（只跑过草稿）
    st = FakeState({
        "plan": {"status": "confirmed", "confirmed_content": "x"},
        "design": {"status": "confirmed", "confirmed_content": "y", "stale": True,
                   "stale_from": "plan"},
        # 只起了草稿（无内容）→ 与「从未跑过」等价，标脏无意义
        "build": {"status": "pending"},
    })
    monkeypatch.setattr(pl, "orchestrator", orch)
    monkeypatch.setattr(pl, "state", st)

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pl, "_require_requirement_access", _noop)
    return orch, st


async def test_impact_uses_dependency_graph_not_order_slice(wired):
    orch, st = wired
    out = await pl.stage_rerun_impact("research", REQ, None, _request())
    # 下游必须来自 downstream_ids（同一判据源），而不是端点自己切 order
    assert orch.downstream_calls == [("research", ["research", "plan", "design", "build"])]
    assert [d["stage"] for d in out["downstream"]] == ["plan", "design", "build"]


async def test_only_unstale_outputs_count_as_new_impact(wired):
    _, st = wired
    out = await pl.stage_rerun_impact("research", REQ, None, _request())
    by_id = {d["stage"]: d for d in out["downstream"]}
    # 已产出且未 stale → 会新增标记
    assert by_id["plan"]["will_mark_stale"] is True
    # 已 stale → 不重复计数（重复点重跑不该让影响面变大）
    assert by_id["design"]["will_mark_stale"] is False
    assert by_id["design"]["already_stale"] is True
    # 无产出 → 标脏无意义
    assert by_id["build"]["will_mark_stale"] is False
    assert by_id["build"]["has_output"] is False
    assert out["will_mark_stale"] == ["plan"]
    assert out["impact_count"] == 1
    assert out["confirmed_count"] == 1
    assert st.reads == 1


async def test_impact_is_read_only(wired):
    """端点不得写库：FakeState 没有写方法，一旦写了会直接抛 AttributeError。"""
    _, st = wired
    await pl.stage_rerun_impact("plan", REQ, "cb1", _request())
    assert st.reads == 1


async def test_unknown_stage_returns_404(wired):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        await pl.stage_rerun_impact("not_a_stage", REQ, None, _request())
    assert ei.value.status_code == 404


async def test_empty_downstream_when_stage_is_terminal(wired):
    _, _ = wired
    out = await pl.stage_rerun_impact("build", REQ, None, _request())
    assert out["downstream"] == []
    assert out["impact_count"] == 0


async def test_draft_counts_as_output(wired, monkeypatch):
    """草稿也算产出：`mark_downstream_stale` 的判据是 draft or confirmed，
    预览端点必须一致——否则「跑过但没确认」的下游会被少报。"""
    _, _ = wired
    st = FakeState({"plan": {"status": "draft", "draft_content": "半成品"}})
    monkeypatch.setattr(pl, "state", st)
    out = await pl.stage_rerun_impact("research", REQ, None, _request())
    plan = [d for d in out["downstream"] if d["stage"] == "plan"][0]
    assert plan["has_output"] is True
    assert plan["will_mark_stale"] is True
