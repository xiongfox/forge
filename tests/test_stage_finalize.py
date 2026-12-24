"""审查清单第 3 条：run_stage 收尾段抽出为 `_finalize_stage_draft`。

原 `finally` 中 135 行的 `if full:` 块（落库 → 清反馈 → 清缓存 → banner →
反思自动修复）改为独立方法 + 只读输入快照 `FinalizeContext`。这里锁住：
无产出时的两条分支不变、主流程确实委派且 ctx 解绑仍在最后、收尾文案不回内联。
落库与自动修复的行为由 section_fill / reflection_loop / draft_transforms 等既有
用例覆盖。
"""

import ast
import asyncio
from pathlib import Path

from conftest import REQ, make_orchestrator
from forge.stage_orchestrator import FinalizeContext, StageOrchestrator


def _ctx(full: str = "", failure_notice_sent: bool = False) -> FinalizeContext:
    return FinalizeContext(
        full=full, requirement_id=REQ, stage_id="research", codebase_id="",
        stage={"name": "调研"}, fix_mode=None, reflection=None,
        section_fill_original=None, section_fill_missing=[],
        fatal_error=None, degraded_reason=None,
        failure_notice_sent=failure_notice_sent, auto_fix_depth=0,
        provider=None, model=None, mode=None, shell_cli=None,
    )


def _collect(orch, c) -> list:
    out = []

    async def _run():
        async for ev in orch._finalize_stage_draft(c):
            out.append(ev)

    asyncio.run(_run())
    return out


def test_no_output_without_notice_yields_generic_banner():
    out = _collect(make_orchestrator(), _ctx())
    assert len(out) == 1
    assert out[0]["type"] == "banner"
    assert "未产生有效产出" in out[0]["text"]


def test_no_output_with_notice_stays_silent():
    """已有具体失败原因时不追加通用文案（否则最后一条 banner 会挤掉原因）。"""
    assert _collect(make_orchestrator(), _ctx(failure_notice_sent=True)) == []


def test_run_stage_delegates_finalize_and_keeps_ctx_exit_last():
    src = (Path(__file__).resolve().parents[1] / "forge"
           / "stage_orchestrator.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_stage")
    body = ast.get_source_segment(src, fn)
    assert "_finalize_stage_draft(FinalizeContext(" in body
    assert "self.ctx.exit(_run_token)" in body
    # 这些文案只属于收尾段，不应回到主流程（防回退成 708 行的大函数）
    for literal in ("草稿落库失败", "自动补章完成", "自动修复重跑",
                    "产出已保存为草稿", "确认门驳回反馈闭环（清环）"):
        assert literal not in body, f"{literal} 应留在 _finalize_stage_draft 中"


def test_finalize_is_a_method_on_orchestrator():
    assert callable(StageOrchestrator._finalize_stage_draft)
    assert hasattr(FinalizeContext, "__dataclass_fields__")
    expected = {
        "full", "requirement_id", "stage_id", "codebase_id", "stage", "fix_mode",
        "reflection", "section_fill_original", "section_fill_missing",
        "fatal_error", "degraded_reason", "failure_notice_sent", "auto_fix_depth",
        "provider", "model", "mode", "shell_cli",
    }
    assert set(FinalizeContext.__dataclass_fields__) == expected
