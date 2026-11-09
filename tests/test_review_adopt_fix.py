"""
A2 回归门禁：采纳修复链路（StageReviewMixin.run_finding_fix + review.py 的 SSE 包装）。

锁定两类历史缺陷不得回归：
1. run_finding_fix 不得再引用从未定义的 `_run_claude_code_stream`
   （原 bug：调用即抛 AttributeError，被 except 吞成失败，且 SSE 无条件补 done）。
2. 流经 run_finding_fix 的错误事件必须同时带 `error` 与 `text`；
   成功路径必须产出 `type=done` 且不得出现 `type=error`，且必须真正调用 `_run_shell_stream`。

因 StageReviewMixin.__init__ 由主类注入 self.state / self.llm，此处用 __new__ 绕过，
注入内存桩（与 conftest 的编排器桩同思路）。
"""

import types
from pathlib import Path

import pytest

from forge.stage_review import StageReviewMixin

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "forge" / "stage_review.py"


def _make_mixin(*, bindings, provider, overrides=None):
    m = StageReviewMixin.__new__(StageReviewMixin)

    class FakeDB:
        def __init__(self, binds):
            self._binds = binds

        async def list_codebase_bindings(self, requirement_id):
            return list(self._binds)

        async def patch_review_finding(self, *a, **k):
            return None

    class FakeLLM:
        def __init__(self, prov):
            self._prov = prov

        def get_provider(self, name):
            return self._prov

    m.state = types.SimpleNamespace(forge_db=FakeDB(bindings))
    m.llm = FakeLLM(provider)
    for k, v in (overrides or {}).items():
        setattr(m, k, v)
    return m


def _existing_dir():
    # 任一真实存在的目录，作为可用的本地代码库路径
    return str(Path("/tmp").expanduser())


# ---------- 1. 静态守卫：不得再出现未定义方法引用 ----------

def test_no_undefined_run_claude_code_stream_reference():
    text = SRC.read_text(encoding="utf-8")
    assert "_run_claude_code_stream" not in text, (
        "run_finding_fix 不得再引用未定义的 _run_claude_code_stream，"
        "必须改用既有 _run_shell_stream"
    )


# ---------- 2. 错误路径：未绑定代码库 / 无 claude_cli 供应商 ----------

async def test_no_codebase_yields_shaped_error_event():
    m = _make_mixin(bindings=[], provider={"type": "claude_cli", "default_model": "x"})
    events = [e async for e in m.run_finding_fix("r1", {"id": "f1", "file": ""})]
    assert len(events) == 1, f"无代码库应只产出一个错误事件，实际：{events}"
    ev = events[0]
    assert ev.get("type") == "error"
    assert ev.get("error"), "错误事件必须带 error 字段（前端主判定用）"
    assert ev.get("text"), "错误事件必须带 text 字段（日志展示用）"


async def test_no_claude_cli_yields_shaped_error_event():
    m = _make_mixin(
        bindings=[{"local_path": _existing_dir()}],
        provider=None,  # 未配置 claude_cli 供应商
    )
    events = [e async for e in m.run_finding_fix("r1", {"id": "f1", "file": ""})]
    assert events[0].get("type") == "error"
    assert events[0].get("error")
    assert events[0].get("text")


# ---------- 3. 成功路径：产出 done 且不得出现 error（含 _run_shell_stream 真实调用） ----------

async def test_success_path_emits_done_and_no_error():
    shell_calls = []

    async def fake_shell_stream(*args, **kwargs):
        shell_calls.append((args, kwargs))
        yield "progress line"

    overrides = {
        "_build_unified_workspace": lambda *a, **k: (_existing_dir(), {}),
        "_inject_build_skills": lambda *a, **k: None,
        "_finding_fix_prompt": lambda *a, **k: "fix prompt",
        "_run_shell_stream": fake_shell_stream,
        "_capture_scope_diff": lambda *a, **k: {
            "diff": "", "changed_files": [], "extra_files": [], "scope_ok": True,
        },
        "_cleanup_workspace": lambda *a, **k: None,
    }
    m = _make_mixin(
        bindings=[{"local_path": _existing_dir()}],
        provider={"type": "claude_cli", "default_model": "x"},
        overrides=overrides,
    )
    events = [e async for e in m.run_finding_fix("r1", {"id": "f1", "file": "/tmp/x.py"})]
    types = [e.get("type") for e in events]
    assert "done" in types, f"成功路径应产出 done 事件，实际：{types}"
    assert "error" not in types, f"成功路径不得出现 error 事件，实际：{events}"
    assert shell_calls, "成功路径必须真正调用 _run_shell_stream 执行修复"
