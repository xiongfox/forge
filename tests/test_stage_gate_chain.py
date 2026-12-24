"""审查清单第 3 条：run_stage 前置门禁改为「有序列表 + 独立对象」。

锁住三件事：
1. GATE_CHAIN 是唯一顺序声明，顺序 / 检查点与旧实现的拦截优先级一致；
2. 首个拦截门禁短路，后续门禁不再执行（提前 return 语义不变）；
3. 门禁专属事件只在 stage_gates 里生成，run_stage 主流程不再内联任何一道。

行为层（事件文案、字段、落库）由既有的 binding / ledger / pending / section_fill
等用例覆盖，本组只守住结构，避免「又抄一份门禁回主函数」悄悄回退。
"""

import ast
import asyncio
from pathlib import Path

import forge.stage_gates as sg
from forge.stage_gates import (
    CHECKPOINT_EXEC,
    CHECKPOINT_PIPELINE,
    CHECKPOINT_PRERUN,
    GATE_CHAIN,
    GateContext,
    StageGate,
    gates_at,
    run_checkpoint,
)

EXPECTED_CHAIN = [
    ("stage_in_pipeline", CHECKPOINT_PIPELINE),
    ("untrusted_bindings", CHECKPOINT_PIPELINE),
    ("confirm_gate", CHECKPOINT_PIPELINE),
    ("pending_from_inputs", CHECKPOINT_PRERUN),
    ("own_pending", CHECKPOINT_PRERUN),
    ("ledger_gate", CHECKPOINT_PRERUN),
    ("proxy_probe", CHECKPOINT_EXEC),
    ("executor_login", CHECKPOINT_EXEC),
    ("build_sandbox_pending", CHECKPOINT_EXEC),
    ("review_scope", CHECKPOINT_EXEC),
]

GATE_ONLY_EVENTS = (
    "binding_untrusted",
    "blocked_pending",
    "own_pending_blocked",
    "interaction_ledger_blocked",
    "executor_login_required",
    "build_sandbox_pending",
    "review_config_required",
    "review_collect_failed",
    "review_scope_unconfirmed",
)


def test_gate_chain_is_single_ordered_source():
    assert [(g.name, g.checkpoint) for g in GATE_CHAIN] == EXPECTED_CHAIN
    names = [g.name for g in GATE_CHAIN]
    assert len(set(names)) == len(names), "门禁名必须唯一，便于日志与测试对账"
    assert all(isinstance(g, StageGate) and callable(g.check) for g in GATE_CHAIN)
    assert len({g.check for g in GATE_CHAIN}) == len(GATE_CHAIN), "每道门禁须是独立判定对象"
    # 分段取出的顺序必须与全局链一致（检查点只切段，不重排）
    for cp in (CHECKPOINT_PIPELINE, CHECKPOINT_PRERUN, CHECKPOINT_EXEC):
        assert [g.name for g in gates_at(cp)] == [
            name for name, point in EXPECTED_CHAIN if point == cp]


def test_first_blocking_gate_short_circuits(monkeypatch):
    calls = []

    async def _block(ctx):
        calls.append("block")
        return {"type": "blocked_pending"}

    async def _never(ctx):
        calls.append("never")
        return None

    chain = (
        StageGate("block", CHECKPOINT_PRERUN, _block),
        StageGate("never", CHECKPOINT_PRERUN, _never),
    )
    monkeypatch.setattr(sg, "gates_at", lambda cp: list(chain))
    ctx = GateContext(orc=None, requirement_id="r", stage_id="s")
    event = asyncio.run(run_checkpoint(ctx, CHECKPOINT_PRERUN))
    assert event == {"type": "blocked_pending"}
    assert calls == ["block"], "首个门禁拦截后，后续门禁不得执行"


def test_all_passing_gates_return_none(monkeypatch):
    calls = []

    async def _pass(ctx):
        calls.append("pass")
        return None

    monkeypatch.setattr(sg, "gates_at",
                        lambda cp: [StageGate("p1", cp, _pass), StageGate("p2", cp, _pass)])
    ctx = GateContext(orc=None, requirement_id="r", stage_id="s")
    assert asyncio.run(run_checkpoint(ctx, CHECKPOINT_EXEC)) is None
    assert calls == ["pass", "pass"]


def test_gate_context_carries_review_outputs():
    """评审范围门禁的产出经 ctx 回传，不在编排器里复制一套解析。"""
    ctx = GateContext(orc=None, requirement_id="r", stage_id="review")
    assert ctx.code_changes == ""
    assert ctx.review_scope_note == ""
    # 字段存在且可写，run_stage 放行后直接读取
    ctx.code_changes = "diff"
    ctx.review_scope_note = "scope"
    assert (ctx.code_changes, ctx.review_scope_note) == ("diff", "scope")


def test_run_stage_no_longer_inlines_gate_events():
    src = Path(__file__).resolve().parents[1] / "forge" / "stage_orchestrator.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_stage")
    body = ast.get_source_segment(src.read_text(encoding="utf-8"), fn)
    for event_type in GATE_ONLY_EVENTS:
        assert f'"{event_type}"' not in body, (
            f"门禁事件 {event_type} 不应回到 run_stage，请登记到 GATE_CHAIN")
