"""run_stage 层的最小 loop 集成测试：assertion_loop 开关控制 R2 自查是否追加核对表。

锁定：
1. assertion_loop=true 且 R2 返回核对表 → 核对表追加到草稿末尾（不覆盖 R1 结论）；
2. assertion_loop=false（默认）→ 不调 R2、不追加；
3. R2 返回空串（无事实 / 零判定）→ 不追加、草稿保持原样；
4. 删掉 prepend_verdict_banner 后，模型偏离不再被正则改写（结论保持模型原样）。
"""

import asyncio

from conftest import REQ, make_orchestrator


DOC = """## 一、可行性结论

判定结果：可实现，需新建出站通道。

## 二、对照表

| 功能点 | 现状 |
"""

CHECK = "| 草稿判断 | 核对结果 | 依据 |\n|---|---|---|\n| 可实现 | 推断 | 无直接事实 |"


def _setup(orch, check_text=None, check_calls=None):
    """mock 掉真实 LLM / DB 扫描，注入固定正文与可控的 R2 自查结果。"""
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
        if check_calls is not None:
            check_calls.append((draft, codebase_id))
        return check_text or ""

    orch._run_assertion_self_check = _fake_self_check


async def _collect(orch):
    out = []
    async for ch in orch.run_stage("research", REQ, codebase_id=""):
        out.append(ch)
    return out


def _final_draft(orch):
    st = asyncio.run(orch.state.get_state(REQ, "research", ""))
    return (st or {}).get("draft_content") or ""


def _enable_assertion_loop(orch):
    """强制开启 assertion_loop（sdlc.yaml 默认 false）。

    get_stage 返回 catalog 里的同一 dict 引用，effective_pipeline 复用该引用，
    直接改 dict 即可让 run_stage 读到（无需动缓存）。
    """
    orch.get_stage("research")["assertion_loop"] = True


def test_assertion_loop_on_appends_check():
    orch = make_orchestrator()
    _enable_assertion_loop(orch)
    calls = []
    _setup(orch, check_text=CHECK, check_calls=calls)
    asyncio.run(_collect(orch))
    assert len(calls) == 1, "assertion_loop 开时应恰好调一次 R2"
    assert "可实现" in calls[0][0], "R2 应收到 R1 草稿全文"
    content = _final_draft(orch)
    assert "断言核对（自动自查" in content, "核对表应追加到草稿末尾"
    assert "可实现" in content, "R1 结论不被覆盖，仍保留"


def test_assertion_loop_off_skips_check():
    orch = make_orchestrator()
    calls = []
    _setup(orch, check_text=CHECK, check_calls=calls)
    asyncio.run(_collect(orch))
    assert len(calls) == 0, "默认 assertion_loop=false 不应调 R2"


def test_assertion_loop_empty_check_not_appended():
    orch = make_orchestrator()
    _enable_assertion_loop(orch)
    _setup(orch, check_text="")  # R2 返回空串
    asyncio.run(_collect(orch))
    content = _final_draft(orch)
    assert "断言核对" not in content, "空串核对结果不得追加"


def test_no_prepend_banner_rewrite():
    """删掉 prepend_verdict_banner 后，模型偏离（写可实现）不再被正则改写成「已实现」。"""
    orch = make_orchestrator()
    _setup(orch, check_text="")  # 不跑 R2，纯验证「不强制改写」
    asyncio.run(_collect(orch))
    content = _final_draft(orch)
    assert "可实现" in content, "模型结论保持原样，不被正则改写"
    assert "🔒 系统依据代码事实自动判定" not in content, "旧权威横幅已删除"
