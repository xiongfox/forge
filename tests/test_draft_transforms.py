"""落库前正文改写链的可审计事件（审查清单第 6 条）。

流式输出结束后正文还会被多步隐式改写（断言核对 / 待确认分离 / 已确认回填等），
用户实时所见 ≠ 最终落库。现在这些改写收敛到 `_apply_post_run_transforms`，并发一条
`draft_transforms` 事件：列出每步是否真的改动、原文长度与原文快照，让差异可解释、
可对比。本组用例锁住：事件必发、步骤齐全、changed_count 与落库内容一致、行为不变。
"""

import asyncio

from conftest import REQ, make_orchestrator

DOC = "## 一、可行性结论\n\n判定结果：可实现。\n\n## 二、对照表\n\n| 功能点 | 现状 |\n"
CHECK = "| 草稿判断 | 核对结果 | 依据 |\n|---|---|---|\n| 可实现 | 推断 | 无直接事实 |"


def _setup(orch, check_text=""):
    orch._probe_proxy = lambda: True

    async def _no_reflection(*a, **k):
        if False:
            yield

    orch._reflect_on_acceptance = _no_reflection

    async def _fake_run_doc(stage, requirement_id, provider=None, model=None,
                            code_changes="", codebase_id=None, fix_feedback=""):
        yield {"type": "content", "text": DOC}

    orch._run_doc = _fake_run_doc

    async def _fake_self_check(stage, requirement_id, draft, provider=None,
                               model=None, codebase_id=None):
        return check_text

    orch._run_assertion_self_check = _fake_self_check


def _collect(check_text=""):
    orch = make_orchestrator()
    _setup(orch, check_text)
    out = []
    async def _run():
        async for ch in orch.run_stage("research", REQ, codebase_id=""):
            out.append(ch)
    asyncio.run(_run())
    return orch, out


def _transforms(out):
    return [e for e in out if isinstance(e, dict) and e.get("type") == "draft_transforms"]


def test_draft_transforms_event_emitted_with_full_report():
    orch, out = _collect()
    evs = _transforms(out)
    assert len(evs) == 1, "每次正常运行恰好发一条改写链报告"
    ev = evs[0]
    assert ev["stage"] == "research"
    assert ev["original_length"] == len(DOC.rstrip())
    assert ev["final_length"] >= 0
    # 无改写触发时 raw_text 就是流式原文，changed_count=0
    assert ev["raw_text"] == DOC.rstrip()
    assert ev["changed_count"] == 0
    # 步骤名覆盖全部落库前处理（含不改正文的测试客观验证占位）
    names = [s["name"] for s in ev["steps"]]
    for n in ("待确认/已确认分离", "本阶段已确认回填", "跨阶段已确认勾除"):
        assert n in names, f"缺少步骤 {n}"


def test_assertion_check_records_changed_step():
    orch = make_orchestrator()
    orch.get_stage("research")["assertion_loop"] = True
    _setup(orch, check_text=CHECK)
    out = []
    async def _run():
        async for ch in orch.run_stage("research", REQ, codebase_id=""):
            out.append(ch)
    asyncio.run(_run())
    ev = _transforms(out)[0]
    step = next(s for s in ev["steps"] if s["name"] == "断言核对")
    assert step["changed"] is True
    assert ev["changed_count"] >= 1
    assert ev["raw_text"] == DOC.rstrip()  # 原文快照 = 进入改写链时的正文
    assert ev["final_length"] > ev["original_length"]

    # 落库内容确实包含追加的核对表——事件报告与实际落库一致（可解释性成立）
    st = asyncio.run(orch.state.get_state(REQ, "research", ""))
    assert "断言核对（自动自查" in (st or {}).get("draft_content", "")
