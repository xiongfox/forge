"""multi_doc 子阶段依赖图与并行调度（forge/runners/phase_graph.py）。

覆盖四条必须守住的不变量：
1. **向后兼容**：未声明 needs 时保持旧串行语义（后置依赖全部前置）；
2. **真并发**：声明 needs: [] 的子阶段确实同时在跑，不是伪并行；
3. **正文不乱序**：并发时正文仍按声明顺序落稿（文档不能因谁先完成而错位）；
4. **错误隔离**：单个子阶段失败不连累同级 / 后续，仅配置级 PhaseFatalError 上抛。
"""

import asyncio

import pytest

from forge.runners.phase_graph import (
    PhaseFatalError,
    PhaseGraphError,
    normalize_phases,
    run_phase_graph,
)


STAGE = {"id": "demo"}


def _collect(phases, execute, **kwargs):
    """把 run_phase_graph 的事件流收集成 list（测试里同步调用更直观）。"""
    async def _run():
        events = []
        async for ev in run_phase_graph(STAGE, phases, execute, **kwargs):
            events.append(ev)
        return events

    return asyncio.run(_run())


def _texts(events):
    """取出落进草稿的正文（str 或 dict content），按出现顺序拼接。"""
    out = []
    for ev in events:
        if isinstance(ev, str):
            out.append(ev)
        elif isinstance(ev, dict) and ev.get("type", "content") == "content":
            out.append(ev.get("text", ""))
    return "".join(out)


# ---------------------------------------------------------------------------
# 1. 依赖归一化
# ---------------------------------------------------------------------------
def test_default_needs_is_serial_chain():
    """未声明 needs：每个子阶段依赖此前声明的全部子阶段（旧串行语义）。"""
    nodes = normalize_phases([
        {"role": "a"},
        {"role": "b"},
        {"role": "c"},
    ])
    assert [n["needs"] for n in nodes] == [[], ["a"], ["a", "b"]]


def test_explicit_empty_needs_breaks_chain_for_parallel():
    """needs: [] 显式声明无依赖 —— 这是并行的唯一开关。"""
    nodes = normalize_phases([
        {"role": "a", "needs": []},
        {"role": "b", "needs": []},
        {"role": "c"},                      # 缺省 → 依赖 a、b 两个并行分支
    ])
    assert nodes[0]["needs"] == []
    assert nodes[1]["needs"] == []
    assert nodes[2]["needs"] == ["a", "b"]


def test_needs_only_backward_reference():
    """依赖只能指向前置子阶段：前向引用会让落稿顺序不可判定，直接拒。"""
    with pytest.raises(PhaseGraphError) as e:
        normalize_phases([
            {"role": "a", "needs": ["b"]},
            {"role": "b"},
        ])
    assert "未前置" in str(e.value)


def test_needs_must_be_list_not_string():
    """`needs: a`（字符串）按下标拆字符是经典手误，必须显式拒绝。"""
    with pytest.raises(PhaseGraphError) as e:
        normalize_phases([{"role": "a"}, {"role": "b", "needs": "a"}])
    assert "须为列表" in str(e.value)


def test_duplicate_role_rejected():
    with pytest.raises(PhaseGraphError) as e:
        normalize_phases([{"role": "a"}, {"role": "a"}])
    assert "重复" in str(e.value)


# ---------------------------------------------------------------------------
# 2. 真并发（不是伪并行）
# ---------------------------------------------------------------------------
def test_declared_parallel_phases_really_overlap():
    """两个子阶段互相等待对方「已开始」：真并发才会同时满足，串行必超时。

    用 1s 超时探测：若退化成串行，先启动的那个会等到超时抛错，
    测试随即因正文缺失而失败——比比较耗时更稳定。
    """
    started = {"a": asyncio.Event(), "b": asyncio.Event()}

    async def execute(node, ctx, emit):
        role = node["role"]
        started[role].set()
        other = "b" if role == "a" else "a"
        await asyncio.wait_for(started[other].wait(), timeout=1.0)   # 串行此处必超时
        emit({"type": "content", "text": f"<{role}>"})
        return f"<{role}>"

    events = _collect(
        [{"role": "a", "needs": []}, {"role": "b", "needs": []}],
        execute,
        max_parallel=2,
    )
    assert "<a>" in _texts(events) and "<b>" in _texts(events)
    # 两个子阶段都应报告完成，没有被当成失败
    assert not [e for e in events if isinstance(e, dict) and "调用失败" in e.get("text", "")]


def test_serial_phases_do_not_overlap():
    """缺省（无 needs）必须严格串行：b 开始时 a 必须已经结束。"""
    timeline = []

    async def execute(node, ctx, emit):
        timeline.append(("start", node["role"]))
        await asyncio.sleep(0)
        timeline.append(("end", node["role"]))
        return f"<{node['role']}>" * 20

    _collect([{"role": "a"}, {"role": "b"}], execute)
    assert timeline == [
        ("start", "a"), ("end", "a"),
        ("start", "b"), ("end", "b"),
    ]


# ---------------------------------------------------------------------------
# 3. 正文按声明顺序落稿
# ---------------------------------------------------------------------------
def test_content_order_follows_declaration_when_parallel():
    """后声明的子阶段先完成时，其正文必须等队头写完再落稿（否则文档乱序）。"""
    async def execute(node, ctx, emit):
        role = node["role"]
        if role == "slow_first":
            await asyncio.sleep(0.05)           # 先声明但慢
        else:
            await asyncio.sleep(0)              # 后声明但快
        emit({"type": "content", "text": f"[{role}]"})
        return f"[{role}]"

    events = _collect(
        [{"role": "slow_first", "needs": []}, {"role": "fast_second", "needs": []}],
        execute,
        max_parallel=2,
    )
    text = _texts(events)
    assert text.index("## slow_first") < text.index("[slow_first]") < text.index("[fast_second]")


def test_executor_path_string_events_keep_shape():
    """执行器路径正文是裸字符串：落稿事件也必须仍是 str（编排器据此进草稿 buf）。"""
    async def execute(node, ctx, emit):
        emit(f"\n## LEGACY-{node['role']}\n")
        emit(f"body-{node['role']}")
        return f"body-{node['role']}"

    events = _collect(
        [{"role": "a", "needs": []}, {"role": "b", "needs": []}],
        execute,
        header_format=lambda label: f"\n## {label}\n",
    )
    contents = [e for e in events if isinstance(e, str)]
    assert contents, "执行器路径不应产出 dict content"
    assert all(isinstance(e, str) for e in contents)
    assert "".join(contents).index("## a") < "".join(contents).index("## b")


# ---------------------------------------------------------------------------
# 4. 依赖上下文与错误隔离
# ---------------------------------------------------------------------------
def test_dependency_context_is_injected():
    """后置子阶段能拿到依赖子阶段的正文（供 {phase.<role>} 渲染）。"""
    seen = {}

    async def execute(node, ctx, emit):
        seen[node["role"]] = dict(ctx)
        return f"out-{node['role']}" * 10

    _collect([{"role": "a"}, {"role": "b"}], execute)
    assert "a" not in seen["a"]
    assert seen["b"]["a"].startswith("out-a")


def test_postprocess_applies_to_context_only():
    """postprocess 只作用于喂给下游的上下文，不影响已落进草稿的原文。"""
    async def execute(node, ctx, emit):
        emit({"type": "content", "text": "原始正文" * 10})
        return "原始正文" * 10

    seen = {}

    async def execute_wrapper(node, ctx, emit):
        seen[node["role"]] = ctx
        return await execute(node, ctx, emit)

    events = _collect(
        [{"role": "a"}, {"role": "b"}], execute_wrapper,
        postprocess=lambda t: "<<已确认决策>>")
    assert seen["b"]["a"] == "<<已确认决策>>"
    assert "原始正文" in _texts(events)


def test_single_phase_failure_does_not_stop_siblings():
    """一个子阶段抛异常：只标记该子阶段失败，同级与后续继续执行。"""
    async def execute(node, ctx, emit):
        if node["role"] == "bad":
            raise RuntimeError("boom")
        emit({"type": "content", "text": f"[{node['role']}]" * 10})
        return f"[{node['role']}]" * 10

    events = _collect(
        [{"role": "bad", "needs": []}, {"role": "good", "needs": []},
         {"role": "after"}],                    # after 依赖两者：失败也要照跑
        execute,
        max_parallel=2,
    )
    text = _texts(events)
    notices = "".join(e.get("text", "") for e in events if isinstance(e, dict))
    assert "[good]" in text and "[after]" in text
    assert "调用失败" in notices
    assert "存在未完成的子阶段" in notices


def test_fatal_error_aborts_instead_of_being_swallowed():
    """配置级错误（如空提示词）必须上抛，不能被当成「产出偏薄」静默继续。"""
    async def execute(node, ctx, emit):
        raise PhaseFatalError("子阶段提示词为空")

    with pytest.raises(PhaseFatalError):
        _collect([{"role": "a"}], execute)


def test_thin_output_marked_incomplete():
    """产出偏薄（<30 字）仍落草稿，但要标注未完成。"""
    async def execute(node, ctx, emit):
        emit({"type": "content", "text": "略"})
        return "略"

    events = _collect([{"role": "a"}], execute)
    notices = "".join(e.get("text", "") for e in events if isinstance(e, dict))
    assert "产出偏薄" in notices
    assert "存在未完成的子阶段" in notices


def test_max_parallel_caps_concurrency():
    """并发上限生效：同时运行数不超过 max_parallel。"""
    running = {"now": 0, "peak": 0}

    async def execute(node, ctx, emit):
        running["now"] += 1
        running["peak"] = max(running["peak"], running["now"])
        await asyncio.sleep(0.01)
        running["now"] -= 1
        return "x" * 40

    _collect(
        [{"role": "a", "needs": []}, {"role": "b", "needs": []},
         {"role": "c", "needs": []}, {"role": "d", "needs": []}],
        execute,
        max_parallel=2,
    )
    assert running["peak"] == 2


# ---------------------------------------------------------------------------
# 5. 运行器接线（调度器测试是自造 execute，这里验证真实适配没接错）
# ---------------------------------------------------------------------------
def test_run_multi_doc_wires_phases_into_ordered_draft():
    """自研路径的 _run_multi_doc 应把两个并行子阶段按声明顺序写进同一份草稿。"""
    from forge.runners.runners_doc import RunnersDocMixin

    concurrent = {"n": 0}
    calls = []

    class FakeLLM:
        async def run_agent_stream(self, role, prompt, provider=None, model=None,
                                   temperature=None):
            calls.append((role, prompt))
            # 真并行：两个子阶段都会把计数加到 2；若退化成串行，先跑的那个会卡在这里
            # 直到 1s 超时抛错 → 该子阶段被标记失败，后面的正文断言随即可见。
            concurrent["n"] += 1
            deadline = asyncio.get_running_loop().time() + 1.0
            while concurrent["n"] < 2:
                if asyncio.get_running_loop().time() > deadline:
                    raise RuntimeError("另一个子阶段没有并发启动")
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.02 if role == "pa" else 0)   # 先声明的更慢
            yield {"type": "content", "text": f"正文-{role}" * 10}

    class Stub(RunnersDocMixin):
        pass

    s = Stub()
    s.llm = FakeLLM()

    async def _rc(rid):
        return "需求正文"

    async def _cb(rid, content, filter_ids=None, repo_budget_chars=None,
                  line_index=True):
        return ""

    async def _ci(rid, stage, codebase_id=None):
        return ""

    async def _rv(rid, codebase_id=None):
        return {}

    async def _ea(stage, rid):
        return []

    async def _sk(stage, rid, budget_chars=None, tool_less=False):
        return ""

    async def _realized(rid, codebase_id=None):
        return ""

    async def _ledger(rid, codebase_id=None, stage_id=""):
        return ""

    async def _facts(rid, codebase_id=None, stage_id="", stage=None,
                     repo_budget=None):
        return ""

    async def _own(rid, sid, codebase_id):
        return []

    async def _up(rid, sid, codebase_id):
        return []

    async def _pt(stage, role, rid):
        return ("子阶段 {requirement_content} 模板", "default")

    async def _refs(prompt, rid, stage):
        return prompt

    s._requirement_content = _rc
    s._codebase_str = _cb
    # 注入预算由 StageContentMixin 提供；本 stub 不走真实编排器，返回 None（不限制）即可
    s._repo_budget = lambda provider=None, cli=False: None
    # 技能预算同源（StageContentMixin._skills_budget）：None = 不限制，避免本用例受窗口影响
    s._skills_budget = lambda prompt_text, provider=None, cli=False: None
    s._confirmed_inputs = _ci
    # 需求级事实投影（rq_view / research_test_view / build_change）：本用例只关心调度顺序
    s._research_views = _rv
    s._effective_acceptance = _ea
    s._stage_skills_context = _sk
    s._realized_implementation = _realized
    s.render_interaction_ledger = _ledger
    # 代码事实清单：_run_multi_doc 在仓库索引之前渲染它，并据此关掉 lino 段
    s.render_code_facts = _facts
    s.get_own_confirmed_items = _own
    s.get_upstream_confirmed_items = _up
    s._prompt_tpl = _pt
    s._append_references = _refs
    s._patch_missing_placeholders = lambda stage, role, tpl: tpl
    s._render = lambda tpl, **kw: tpl + "|phase=" + repr(sorted((kw.get("phase") or {}).keys()))
    s._prompt_source_label = lambda src: "默认"
    s._prompt_health_notice = lambda stage, role: ""
    s.strip_pending_section = lambda text: text

    stage = {"id": "review", "kind": "multi_doc",
             "phases": [{"role": "pa", "label": "静态审查", "needs": []},
                        {"role": "pb", "label": "业务逻辑审查", "needs": []}]}

    async def _run():
        evs = []
        async for ev in s._run_multi_doc(stage, "requirements:x", provider="p", model="m"):
            evs.append(ev)
        return evs

    events = asyncio.run(_run())
    text = _texts(events)

    assert {role for role, _ in calls} == {"pa", "pb"}
    # 正文按声明顺序：静态审查在前
    assert text.index("## 静态审查") < text.index("正文-pa") < text.index("正文-pb")
    # 并行子阶段互不注入上下文（needs: [] → 渲染时 phase 为空）
    assert all("phase=[]" in prompt for _, prompt in calls)
