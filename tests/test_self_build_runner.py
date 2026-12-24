"""自研构建 runner 集成：self 模式 build 真正改码 + 变更检测 + 提示词装配。"""

import json
import subprocess

from conftest import CB_ORDER, REQ, RolesOnlyLLM, make_orchestrator


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo(tmp_path):
    repo = tmp_path / "order-core"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "App.java").write_text("class App {}\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


class _FakeLLM(RolesOnlyLLM):
    def __init__(self, config_path):
        super().__init__(config_path)
        self.calls = []
        self.script = [
            {"ok": True, "content": "", "reasoning": "先改代码", "tool_calls": [
                {"id": "c1", "name": "replace_in_file",
                 "arguments": json.dumps({
                     "path": "./order-core/src/App.java",
                     "old": "class App {}",
                     "new": "class App { void pay() { int a = 1; } }"})}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
            {"ok": True,
             "content": "## 构建变更说明\n\n- src/App.java：新增 pay()。\n\n## 验证结果\n\n通过。",
             "reasoning": "", "tool_calls": [], "usage": None},
        ]

    async def chat_with_tools(self, **kw):
        self.calls.append(kw)
        return self.script.pop(0)


async def test_build_self_modifies_repo_and_reports_changes(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setenv("FORGE_BUILD_SANDBOX", "0")   # 直接改真实目录（免 worktree 清单落盘）
    orch = make_orchestrator(bindings=[{
        "id": CB_ORDER, "name": "订单系统", "local_path": str(repo)}])
    orch.state.put("design", CB_ORDER,
                   "# 技术方案\n\n在 `src/App.java` 中新增 `pay()` 方法。", status="confirmed")

    fake_llm = _FakeLLM(orch.agents_config)
    orch.llm = fake_llm

    async def _fake_codebase(*a, **kw):
        return "__CODEBASE__"

    async def _fake_facts(*a, **kw):
        return ""

    monkeypatch.setattr(orch, "_codebase_str", _fake_codebase)
    monkeypatch.setattr(orch, "render_code_facts", _fake_facts)
    monkeypatch.setattr(orch, "_append_references", _noop_refs())

    stage = dict(orch.get_stage("build"))
    events = [ev async for ev in orch._run_build_self(
        stage, REQ, "ollama", "qwen3:30b-a3b", codebase_id=CB_ORDER)]

    # 1) 代码库真的被改了
    assert "void pay()" in (repo / "src" / "App.java").read_text(encoding="utf-8")

    # 2) 最终文档作为 content 事件产出
    text = "".join(e.get("text", "") for e in events if e.get("type") == "content")
    assert "## 构建变更说明" in text and "## 验证结果" in text

    # 3) 送进模型的提示词含技术方案与工具说明（固定工作区相对路径约定）
    first = fake_llm.calls[0]
    msgs = first["messages"]
    joined = "\n".join(m.get("content") or "" for m in msgs)
    assert "新增 `pay()` 方法" in joined
    assert "工具使用说明" in joined and "./order-core" in joined
    assert first["tools"], "必须把工具 schema 传给模型"

    # 4) 变更检测写入本次 run 状态（确认门禁与反思同源消费）
    changes = orch.ctx.run.build_changes.get(CB_ORDER) or {}
    assert changes.get("checked") is True
    assert any("App.java" in p for p in changes.get("modified") or [])
    assert CB_ORDER in orch.ctx.run.build_check


def _noop_refs():
    async def _inner(prompt, requirement_id, stage):
        return prompt
    return _inner


def test_design_digest_keeps_toc_and_truncates_sections():
    """build self 提示词里的技术方案摘要是「章节目录 + 首句」，全文留给 ./DESIGN.md。"""
    from forge.runners.runners_workspace import RunnersWorkspaceMixin

    doc = ("# 技术方案\n\n## 总体设计\n\n一句话概述。" + "细" * 400 + "\n\n"
           "## 改动点\n\n- 改 A\n- 改 B\n")
    out = RunnersWorkspaceMixin.design_digest(doc)
    assert "./DESIGN.md" in out and "read_file" in out
    assert "## 总体设计" in out and "## 改动点" in out
    assert "一句话概述" in out
    assert "细" * 300 not in out          # 每节只留首句摘要，不内联正文
    # 无二级标题的短文档：直接原样返回
    short = "# t\n\n直接改"
    assert RunnersWorkspaceMixin.design_digest(short) == short
