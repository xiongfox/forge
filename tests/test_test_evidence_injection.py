"""测试阶段客观证据前移 + `{test_evidence}` 注入（建议 1）。

背景（P0-1 时序错位）：`objective_verify` 原先只在 `_apply_post_run_transforms` 里执行——
此时 test 的两个子阶段（测试架构 / 测试执行）早已写完，报告提示词里没有任何执行记录，
只能按纪律写「未执行」；而 `_verdict_gate` 只读报告正文的通过率 → 真跑通也会被拦。

本文件锁住四件事：
1. `format_test_evidence` 对四态（通过 / 未通过 / 验不了·跳过 / 无记录）的口径；
2. `test_evidence` 已登记为系统占位符，且执行子阶段提示词确实引用它；
3. `_run_multi_doc` 把 `test_evidence` 渲染进子阶段提示词；
4. `run_stage` 在调用执行分支**之前**先跑客观验证，且 `_apply_post_run_transforms`
   不会重跑已预跑的验证（同一轮只跑一次）。
"""

import asyncio
from pathlib import Path

import pytest

from forge.prompts_service import SYSTEM_PLACEHOLDERS
from forge.runners.runners_verify import format_test_evidence
from forge.stage_config import resolve_sdlc_config

from conftest import REQ, make_orchestrator


# ---------------------------------------------------------------- 1) 证据文本口径

def _res(**over):
    r = {"checked": True, "per_repo": [{
        "repo": "订单系统", "command": "pytest -q", "passed": True,
        "exit_code": 0, "output_tail": "3 passed in 0.12s",
    }]}
    r.update(over)
    return r


def test_evidence_passed_repo_is_rendered_with_command_and_exit_code():
    text = format_test_evidence(_res())
    assert "订单系统" in text and "pytest -q" in text and "退出码 0" in text
    assert "✅ 通过" in text
    assert "3 passed in 0.12s" in text, "输出尾必须原样给出（模型据此回指）"
    assert "回指" in text, "必须要求模型逐条回指记录编号"


def test_evidence_failed_repo_is_not_hidden():
    text = format_test_evidence(_res(per_repo=[{
        "repo": "订单系统", "command": "npm test", "passed": False, "exit_code": 1,
        "output_tail": "FAIL src/a.test.js",
    }]))
    assert "❌ 未通过" in text and "退出码 1" in text
    assert "FAIL src/a.test.js" in text
    assert "不得隐去" in text


def test_evidence_inconclusive_is_not_treated_as_pass_or_fail():
    text = format_test_evidence(_res(per_repo=[{
        "repo": "支付系统", "command": "mvn test", "passed": None, "inconclusive": True,
        "missing_tools": ["mvn"], "error": "环境预检未通过",
    }]))
    assert "⚠️ 验不了" in text and "非未通过" in text
    assert "未执行" in text, "验不了要落到「未执行」而不是通过/未通过"
    # 该仓库本身不得被标成通过 / 未通过（末尾「使用纪律」里提到这两个词是给模型的规则，不算判定）
    body = text.split("使用纪律")[0]
    assert "✅ 通过" not in body and "❌ 未通过" not in body


def test_evidence_skipped_repo_is_explained():
    text = format_test_evidence(_res(per_repo=[{
        "repo": "订单系统", "command": None, "skipped": "未识别到可自动探测的测试命令",
    }]))
    assert "跳过" in text and "未识别到可自动探测的测试命令" in text
    assert "不代表代码没有测试" in text


@pytest.mark.parametrize("result", [None, {}, {"checked": False, "per_repo": []}])
def test_evidence_absent_only_allows_not_executed(result):
    text = format_test_evidence(result)
    assert "未执行" in text
    assert "不得填写通过率" in text
    assert "✅ 通过" not in text and "❌ 未通过" not in text


# ---------------------------------------------------------------- 2) 占位符与提示词

def test_test_evidence_is_registered_system_placeholder():
    assert "test_evidence" in SYSTEM_PLACEHOLDERS
    assert "证据" in SYSTEM_PLACEHOLDERS["test_evidence"]


def test_executor_prompt_references_test_evidence():
    root = Path(__file__).resolve().parent.parent
    cfg = resolve_sdlc_config(root / "config" / "sdlc.yaml")
    stage = cfg["stages"]["test"]
    prompt = next(ph["prompt"] for ph in stage["phases"]
                  if ph["role"] == "test_executor_webview")
    assert "{test_evidence}" in prompt, "执行子阶段提示词必须引用 {test_evidence} 才能拿到证据"
    assert "未执行" in prompt and "回指" in prompt


# ---------------------------------------------------------------- 3) 渲染接线

def test_run_multi_doc_renders_test_evidence_into_prompt():
    """`test_evidence` 必须真的作为渲染上下文传给子阶段提示词。"""
    from forge.runners.runners_doc import RunnersDocMixin

    seen = []

    class FakeLLM:
        async def run_agent_stream(self, role, prompt, provider=None, model=None,
                                   temperature=None):
            seen.append(prompt)
            yield {"type": "content", "text": "## 执行结果\n\n未执行\n"}

    class Stub(RunnersDocMixin):
        pass

    s = Stub()
    s.llm = FakeLLM()

    async def _const(*a, **k):
        return ""

    async def _empty_list(*a, **k):
        return []

    async def _pt(stage, role, rid):
        return ("证据如下：{test_evidence}", "default")

    s._requirement_content = _const
    s._codebase_str = _const
    s._repo_budget = lambda provider=None, cli=False: None
    s._skills_budget = lambda prompt_text, provider=None, cli=False: None
    s._confirmed_inputs = _const
    async def _rv(rid, codebase_id=None):
        return {}
    s._research_views = _rv
    s._effective_acceptance = _empty_list
    s._stage_skills_context = _const
    s._realized_implementation = _const
    s.render_interaction_ledger = _const
    s.render_code_facts = _const
    s.get_own_confirmed_items = _empty_list
    s.get_upstream_confirmed_items = _empty_list
    s._prompt_tpl = _pt
    async def _refs(prompt, rid, stage):
        return prompt
    s._append_references = _refs
    s._patch_missing_placeholders = lambda stage, role, tpl: tpl
    s._render = lambda tpl, **kw: tpl.replace(
        "{test_evidence}", str(kw.get("test_evidence", "<MISSING>")))
    s._prompt_source_label = lambda src: "默认"
    s._prompt_health_notice = lambda stage, role: ""
    s.strip_pending_section = lambda text: text

    stage = {"id": "test", "kind": "multi_doc",
             "phases": [{"role": "test_executor_webview", "label": "测试执行", "needs": []}]}

    async def _run():
        async for _ in s._run_multi_doc(
                stage, "requirements:x", provider="p", model="m",
                test_evidence="【客观证据】pytest -q 退出码 0"):
            pass

    asyncio.run(_run())
    assert seen, "子阶段未调用 LLM"
    assert "【客观证据】pytest -q 退出码 0" in seen[0]
    assert "{test_evidence}" not in seen[0], "占位符未被替换"


# ---------------------------------------------------------------- 4) 时序：先验证、后执行

def _setup_test_run(orch, evidence_res, captured):
    """桩掉网络 / 反思 / 执行体，记录调用顺序与注入的证据文本。"""
    orch._probe_proxy = lambda: True

    async def _no_reflection(*a, **k):
        if False:
            yield

    orch._reflect_on_acceptance = _no_reflection

    async def _valid(requirement_id, codebase_id=None):
        captured["verify_called"] += 1
        return [{"id": "cb1", "name": "订单系统", "local_path": "/tmp/order"}]

    orch._list_valid_codebases = _valid
    orch._run_test_verification_sync = lambda valid, plan_commands=None: evidence_res

    async def _multi(stage, requirement_id, provider=None, model=None,
                     code_changes="", codebase_id=None, fix_feedback="",
                     test_evidence=""):
        captured["evidence_seen_by_runner"] = test_evidence
        captured["order"].append("runner")
        yield {"type": "content", "text": "## 执行结果\n\n通过率 100%\n"}

    orch._run_multi_doc = _multi

    # 真实执行顺序：预跑必须发生在 runner 之前（notice 先于正文）
    orig_verify = orch._run_test_verification_sync

    def _verify(valid, plan_commands=None):
        captured["order"].append("verify")
        return orig_verify(valid, plan_commands=plan_commands)

    orch._run_test_verification_sync = _verify


def _seed_test_prereqs(orch, codebase_id=""):
    """把 test 的上游（research/plan/design/build/review）种成 confirmed。"""
    for sid in ("research", "plan", "design", "build", "review"):
        orch.state.put(sid, codebase_id, f"## {sid} 已确认产出", status="confirmed")


def test_run_stage_pre_runs_objective_verify_before_runner_and_injects_evidence(monkeypatch):
    """非延迟形态（证据子阶段就是第一个子阶段 / 计划不参与）→ 仍在 runner 之前预跑。"""
    import forge.stage_orchestrator as so
    monkeypatch.setattr(so, "defer_objective_verify_to_phase", lambda st: False)
    orch = make_orchestrator(bindings=[])
    captured = {"verify_called": 0, "order": [], "evidence_seen_by_runner": ""}
    res = {"checked": True, "per_repo": [{
        "repo": "订单系统", "command": "pytest -q", "passed": True,
        "exit_code": 0, "output_tail": "3 passed",
    }]}
    _setup_test_run(orch, res, captured)
    _seed_test_prereqs(orch)

    out = []

    async def _run():
        async for ev in orch.run_stage("test", REQ, codebase_id=""):
            out.append(ev)

    asyncio.run(_run())

    # 顺序：先验证、后跑执行子阶段
    assert captured["order"] == ["verify", "runner"], f"实际顺序: {captured['order']}"
    # 证据文本已注入
    assert "订单系统" in captured["evidence_seen_by_runner"]
    assert "pytest -q" in captured["evidence_seen_by_runner"]
    assert "退出码 0" in captured["evidence_seen_by_runner"]
    # 验证只跑一次（post_run_transforms 不得重跑）
    assert captured["verify_called"] == 1, (
        f"同一轮测试验证被重复执行 {captured['verify_called']} 次")
    # 运行结束仍按既有结构产出 post-run 步骤记录
    dt = [e for e in out if isinstance(e, dict) and e.get("type") == "draft_transforms"]
    assert len(dt) == 1
    names = [s["name"] for s in dt[0]["steps"]]
    assert "测试客观验证" in names, f"缺少客观验证步骤记录: {names}"


def test_run_stage_defers_objective_verify_when_plan_phase_precedes_evidence_phase():
    """建议 4：test 阶段（test_architect 写计划 → test_executor 用证据）预跑应被推迟。

    计划命令只能由前序子阶段产出；预跑探测命令只会白跑一遍（随后还要按计划命令重跑）。
    推迟后预跑不调用验证，证据在消费 `{test_evidence}` 的子阶段渲染前由
    `_verify_refresh_from_plan` 生成（真实 _run_multi_doc 路径，本测试桩掉 runner，
    故只断言「没有预跑」与「证据落到未执行口径」，不假装有记录）。
    """
    orch = make_orchestrator(bindings=[])
    captured = {"verify_called": 0, "order": [], "evidence_seen_by_runner": ""}
    res = {"checked": True, "per_repo": [{
        "repo": "订单系统", "command": "pytest -q", "passed": True, "exit_code": 0,
    }]}
    _setup_test_run(orch, res, captured)
    _seed_test_prereqs(orch)

    out = []

    async def _run():
        async for ev in orch.run_stage("test", REQ, codebase_id=""):
            out.append(ev)

    asyncio.run(_run())

    # 预跑被推迟：runner 先跑（真实路径里证据由 _verify_refresh_from_plan 在证据子阶段
    # 渲染前生成；本测试桩掉了 _run_multi_doc，故槽位仍空，由 post-run 1b 步兜底跑一次）
    assert captured["order"][0] == "runner", (
        f"计划先行形态不应在 runner 之前预跑探测命令，实际顺序: {captured['order']}")
    assert captured["order"].count("verify") <= 1, (
        f"同一轮最多兜底跑一次，实际: {captured['order']}")
    assert "未执行" in captured["evidence_seen_by_runner"]
    assert "不得填写通过率" in captured["evidence_seen_by_runner"]
    dt = [e for e in out if isinstance(e, dict) and e.get("type") == "draft_transforms"]
    assert len(dt) == 1
    assert "测试客观验证" in [s["name"] for s in dt[0]["steps"]]


def test_run_stage_pre_run_failure_is_non_fatal_and_still_reports_not_executed():
    """验证探测抛错不能阻断阶段运行；证据须落到「未执行」口径。"""
    orch = make_orchestrator(bindings=[])
    captured = {"verify_called": 0, "order": [], "evidence_seen_by_runner": ""}
    _setup_test_run(orch, {"checked": True, "per_repo": []}, captured)

    async def _boom(*a, **k):
        raise RuntimeError("probe 崩了")

    orch._list_valid_codebases = _boom
    _seed_test_prereqs(orch)

    out = []

    async def _run():
        async for ev in orch.run_stage("test", REQ, codebase_id=""):
            out.append(ev)

    asyncio.run(_run())

    assert captured["order"] == ["runner"], "验证失败后仍必须进入执行分支"
    assert "未执行" in captured["evidence_seen_by_runner"]
    assert "不得填写通过率" in captured["evidence_seen_by_runner"]
