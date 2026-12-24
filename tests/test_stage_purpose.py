"""阶段「用途/是否写码」判定的单一源守护。

`kind` 是执行器类型（doc / multi_doc / claude_code），不是「是不是构建阶段」。
构建/写码判定唯一实现在 forge/stage_purpose.py，GateService / 编排器零产出豁免 /
runners_shell 构建分支全部收敛到它。本组用例锁住两点：判据语义 + 单一源引用。
"""

import ast
from pathlib import Path

from forge.stage_purpose import stage_writes_code
from forge.gate_service import GateService

ROOT = Path(__file__).resolve().parents[1]


def test_stage_writes_code_semantics():
    """显式 writes_code 优先，未声明时 kind==claude_code 兜底。"""
    assert stage_writes_code({"kind": "doc", "writes_code": True}) is True
    assert stage_writes_code({"kind": "doc", "writes_code": False}) is False
    assert stage_writes_code({"kind": "multi_doc", "writes_code": True}) is True
    assert stage_writes_code({"kind": "claude_code"}) is True
    assert stage_writes_code({"kind": "claude_code", "writes_code": False}) is False
    assert stage_writes_code({"kind": "doc"}) is False
    assert stage_writes_code({"kind": "multi_doc"}) is False
    assert stage_writes_code(None) is False
    assert stage_writes_code("not-a-dict") is False


def test_gate_service_delegates_to_single_source():
    """GateService.stage_writes_code 必须转发给 stage_purpose，不再自带一份实现。"""
    for stage in ({"kind": "doc", "writes_code": True},
                  {"kind": "claude_code"}, {"kind": "doc"}):
        assert GateService.stage_writes_code(stage) == stage_writes_code(stage)
    # 转发体里不得再出现按 kind 的判定字面量（防止又写回第二份实现）
    tree = ast.parse((ROOT / "forge" / "gate_service.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "stage_writes_code")
    assert not any(isinstance(n, ast.Compare) for n in ast.walk(fn)), (
        "GateService.stage_writes_code 里出现了比较判定，判据必须只在 stage_purpose.py")


def test_no_duplicate_build_judgement_in_hot_paths():
    """构建语义变量（_is_build / is_build）必须来自 stage_writes_code，不再各写判定。

    注意 `elif kind == "claude_code"` 是 run_stage 的**执行器分支分发**（决定走
    _run_build_self 还是 doc 路径），不是「是不是构建阶段」的用途判定，属合法逻辑，
    不在本用例约束范围内（见 forge/stage_purpose 模块头）。
    """
    checks = {
        "forge/stage_orchestrator.py": "_is_build = self.stage_writes_code(stage)",
        "forge/runners/runners_shell.py": "is_build = stage_writes_code(stage)",
    }
    for rel, expected in checks.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert expected in text, f"{rel} 的构建判定没有收敛到 stage_writes_code"
        # 不允许再用按 kind 的判据给这两个变量赋值
        for ln in text.splitlines():
            if ("_is_build =" in ln or "is_build =" in ln) and "claude_code" in ln:
                raise AssertionError(f"{rel} 仍按 kind 判构建：{ln.strip()}")
