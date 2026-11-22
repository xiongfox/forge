"""第二批 C1/C2 隔离单测：工作区按系统隔离 + 验证结果按作用域隔离。

C1：Claude Code 执行器 build 的统一工作区路径含 codebase_id 维度，多系统并行
    build 同一需求时各自独立目录，避免符号链接 / CLAUDE.md / 改码互相破坏。
C2：构建 / 测试的客观验证结果（build_check / build_changes / test_check）随
    `run_stage` 的一次运行存在（`StageContext.RunState`），跨 run 天然不可见。
    此前它们挂在编排器实例上、按 codebase_id 分槽，靠 run_stage 开头手工
    `pop(cb_key)` 清槽位——同 codebase 的两个需求并发时仍会互相覆盖。
"""
import types
import tempfile

from forge.stage_context import StageContext
from forge.stage_runners import StageRunnersMixin
from forge.stage_orchestrator import StageOrchestrator


def test_workspace_dir_isolated_by_codebase_c1():
    m = StageRunnersMixin._workspace_dir_for.__get__(types.SimpleNamespace())
    base = str(tempfile.gettempdir())
    p_a = m("req:1", "cbA")
    p_b = m("req:1", "cbB")
    p_all = m("req:1")
    assert str(p_a).startswith(base)
    # 路径维度来自 codebase_id
    assert "cbA" in str(p_a)
    assert "cbB" in str(p_b)
    # 不同系统工作区严格隔离
    assert "cbA" not in str(p_b) and "cbB" not in str(p_a)
    assert str(p_a) != str(p_b)
    # 无系统维度时回落 _all
    assert "_all" in str(p_all)
    # 需求 id 被安全化（冒号/斜杠替换），不会原样进入路径
    assert "req:1" not in str(p_a)


def test_reflection_verifications_isolated_by_codebase_c2():
    ctx = StageContext()
    o = types.SimpleNamespace(ctx=ctx)
    ctx.run.build_check["A"] = {"checked": True, "per_repo": [
        {"repo": "r", "passed": True, "command": "x", "output_tail": "out"}]}
    ctx.run.test_check["A"] = {"checked": True, "per_repo": [
        {"repo": "t", "passed": False, "command": "y", "error": "err"}]}
    m = StageOrchestrator._objective_verifications_for_reflection.__get__(o)
    outs_a = m(codebase_id="A")
    assert len(outs_a) == 2
    labels = {x["label"] for x in outs_a}
    assert any("本地构建/编译" in l for l in labels)
    assert any("自动化测试" in l for l in labels)
    # 不存在的系统 → 空（不会误取其它系统的验证结果）
    assert m(codebase_id="B") == []
    # 不带 codebase_id 时回落到 "" 槽位，无写入则为空
    assert m() == []


def test_validation_slots_do_not_leak_across_runs():
    """同一 codebase 重跑：上一轮的验证结论不得残留到下一轮。

    旧实现靠 run_stage 开头 `pop(cb_key)` 手工清槽位（「记得清」本身是条注释约定）；
    现在每次 run 都是新的 RunState，作用域天然干净。
    """
    ctx = StageContext()
    _, tok1 = ctx.enter("req:1", "A")
    try:
        ctx.run.build_check["A"] = {"checked": True, "from": "run1"}
        ctx.run.test_check["A"] = {"checked": True, "from": "run1"}
    finally:
        ctx.exit(tok1)

    rs2, tok2 = ctx.enter("req:1", "A")
    try:
        assert rs2.build_check == {}, "新一轮 run 看到了上一轮的构建验证结论"
        assert rs2.test_check == {}, "新一轮 run 看到了上一轮的测试验证结论"
    finally:
        ctx.exit(tok2)


def test_different_codebases_share_one_run_without_overwriting():
    """一次 run 内跨库执行：各系统槽位并存（多系统 build 依次写入，不能互相覆盖）。"""
    ctx = StageContext()
    rs, tok = ctx.enter("req:1", "")
    try:
        rs.build_check["A"] = {"repo": "a"}
        rs.build_check["B"] = {"repo": "b"}
        assert rs.build_check["A"] == {"repo": "a"}
        assert rs.build_check["B"] == {"repo": "b"}
    finally:
        ctx.exit(tok)

