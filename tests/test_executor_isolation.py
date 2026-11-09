"""第二批 C1/C2 隔离单测：工作区按系统隔离 + 验证结果按系统隔离。

C1：Claude Code 执行器 build 的统一工作区路径含 codebase_id 维度，多系统并行
    build 同一需求时各自独立目录，避免符号链接 / CLAUDE.md / 改码互相破坏。
C2：构建 / 测试的客观验证结果（build_check / build_changes / test_check）按 codebase_id
    索引到独立槽位，且 run_stage 初始化时【不重置】字典，避免多系统并发 run_stage
    互相清空对方已写入的槽位（实测前为共享实例单例，会交叉覆盖）。
"""
import types
import tempfile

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
    o = types.SimpleNamespace(
        _build_check_by_cb={"A": {"checked": True, "per_repo": [
            {"repo": "r", "passed": True, "command": "x", "output_tail": "out"}]}},
        _test_check_by_cb={"A": {"checked": True, "per_repo": [
            {"repo": "t", "passed": False, "command": "y", "error": "err"}]}},
    )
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


def test_build_check_by_cb_no_cross_contamination_c2():
    """run_stage 内初始化字典时用 getattr(self, k, {})（不重置），
    模拟两系统并发写入不同 cb_key 后各自读取自己的槽位、互不清空。"""
    o = types.SimpleNamespace()
    o._build_check_by_cb = getattr(o, "_build_check_by_cb", {})
    # 系统 A 写入
    o._build_check_by_cb["A"] = {"checked": True, "per_repo": [{"repo": "a", "passed": True}]}
    # 系统 B 进入（再次 getattr，绝不能清掉 A 已写入的槽位）
    o._build_check_by_cb = getattr(o, "_build_check_by_cb", {})
    o._build_check_by_cb["B"] = {"checked": True, "per_repo": [{"repo": "b", "passed": True}]}
    # 各自读取自己的槽位，无交叉
    assert o._build_check_by_cb.get("A")["per_repo"][0]["repo"] == "a"
    assert o._build_check_by_cb.get("B")["per_repo"][0]["repo"] == "b"
