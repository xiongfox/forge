"""阶段运行「状态播报」与「实时产出」分离的不变量测试。

背景：阶段入口的 `# 🚦 进入阶段：…（执行模式：…）` 原本以普通字符串 yield，
被 SSE 包装成 `{content}` 事件流进前端 streamText。前端以 `out.length > 0` 作为
「思考中(S0) → 产出中(S1)」切换点，于是阶段刚启动、模型还没开始思考时，思考过程
就被这行播报提前收起——与「先展开思考、产出开始后再收起」的展示顺序相悖。

约定（本测试锁定）：
- 所有状态播报（阶段入口 / 评审范围 / 缺章自愈 / 门禁拦截 / 保存结果 / notice）
  一律为 `{"type": "banner", "text": ...}` 结构化事件，绝不作为普通 str yield；
- 播报不得进入草稿正文（本来就不在 buf 里，此处兜底防回归）；
- 文档正文仍以普通 str / `{content}` 透传，不受影响。
"""

import asyncio

from conftest import REQ, make_orchestrator

DOC = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 三、业务影响范围

订单域与支付域联调。
"""


def _setup_mocks(orch, doc=DOC):
    """绕过真实 LLM / 网关：注入固定文档正文与一条 notice 过程事件。"""
    orch._probe_proxy = lambda: True  # 免探活网络

    async def _no_reflection(*a, **k):
        if False:
            yield

    orch._reflect_on_acceptance = _no_reflection

    async def _fake_run_doc(stage, requirement_id, provider=None, model=None,
                            code_changes="", codebase_id=None, fix_feedback=""):
        yield {"type": "content", "text": doc}
        # notice（提示词来源 / 工具调用等）同样属于状态播报，不得并进实时产出
        yield {"type": "notice", "text": "🔧 工具调用: Read"}

    orch._run_doc = _fake_run_doc


async def _collect(orch, fix_mode=None):
    out = []
    async for ch in orch.run_stage("research", REQ, codebase_id="", fix_mode=fix_mode):
        out.append(ch)
    return out


def _banners(chunks):
    return [c for c in chunks if isinstance(c, dict) and c.get("type") == "banner"]


# ============ 1) 阶段入口播报是 banner 事件，不是实时产出 ============
def test_stage_entry_narration_is_banner_event():
    orch = make_orchestrator()
    _setup_mocks(orch)
    chunks = asyncio.run(_collect(orch))

    banners = _banners(chunks)
    assert any("进入阶段" in b.get("text", "") for b in banners), (
        "阶段入口播报必须以 banner 结构化事件透传")
    # 关键不变量：任何普通字符串 chunk 都不得含播报——否则会被前端当成实时产出
    assert not any(isinstance(c, str) and "进入阶段" in c for c in chunks)
    # notice 也统一收敛为 banner，不再以正文字符串出现在实时产出面板
    assert any("工具调用" in b.get("text", "") for b in banners)
    assert not any(isinstance(c, str) and "工具调用" in c for c in chunks)
    # 任何 banner 都不得带 content 键（前端 dispatch 靠 ev.content 判定实时产出）
    assert all("content" not in b for b in banners)


# ============ 2) 播报不进草稿，正文照常落库 ============
def test_banner_text_never_enters_draft():
    orch = make_orchestrator()
    _setup_mocks(orch)
    asyncio.run(_collect(orch))

    saved = orch.state.records[("research", "")]["draft_content"]
    assert "结论：可实现" in saved          # 文档正文正常落库
    assert "进入阶段" not in saved          # 入口播报不进草稿
    assert "工具调用" not in saved          # notice 不进草稿
    assert "已保存为草稿" not in saved      # 收尾播报不进草稿


# ============ 3) 门禁 / 缺章自愈的拒绝提示同样是 banner ============
def test_section_fill_refusal_narration_is_banner_event():
    orch = make_orchestrator()
    _setup_mocks(orch)
    orch.state.put("research", "", DOC, status="draft", section_fill_applied=True)

    chunks = asyncio.run(_collect(orch, fix_mode="section_fill"))
    assert any(isinstance(c, dict) and c.get("type") == "banner"
               and "缺章自愈已达上限" in c.get("text", "") for c in chunks)
    assert not any(isinstance(c, str) and "缺章自愈已达上限" in c for c in chunks)


# ============ 4) 失败原因不得被收尾的通用提示盖掉 ============
def test_failure_reason_not_masked_by_generic_banner():
    """执行失败时必须留下**具体原因**，且它是最後一条 banner。

    前端运行结束只保留最后一条 banner（BannerStrip collapsed），此前 finally 的 else
    分支无条件追加「⚠️ 阶段未产生有效产出（或执行失败）」，把「预算超限 38,249 > 32,768
    + 4 条处理建议」整段挤掉——用户只看到一句无从下手的通用文案（真实事故）。
    """
    orch = make_orchestrator()
    _setup_mocks(orch)

    async def _boom(*a, **k):
        raise RuntimeError("执行器上下文预算超限：预算 ≈ 38,249 tokens 超过窗口 32,768")
        yield  # pragma: no cover

    orch._run_doc = _boom
    chunks = asyncio.run(_collect(orch))

    texts = [b.get("text", "") for b in _banners(chunks)]
    assert any("预算 ≈ 38,249" in t for t in texts), "具体失败原因必须播报给前端"
    assert not any("未产生有效产出" in t for t in texts), (
        "已播报具体原因时不得再追加通用文案——它会把原因挤出收尾展示位")
    # 收尾展示位（最后一条）必须是带原因的那条
    assert "预算 ≈ 38,249" in texts[-1]


# ============ 4b) 兜底异常必须补发 run_failed（否则会话把失败谎报成完成）============
def test_catch_all_exception_emits_run_failed():
    """运行器 / 后处理中途抛异常：只播 banner 不够，必须补发结构化 run_failed。

    漏发时上层（run_manager._run / forge_agent.run_stage_task）收不到 failure，
    会话会标 done、stage_runs 记 outcome=success——「跑到一半抛异常」被统计成
    成功并进成功率分子（假成功）。reason 复用 10 值闭集里既有的 upstream_error
    （与两处上层兜底同码，不新增值）；异常类型 + 正文进 reason_detail 供定位。
    """
    orch = make_orchestrator()
    _setup_mocks(orch)

    async def _boom(*a, **k):
        yield {"type": "content", "text": "半截正文"}
        raise RuntimeError("connection reset by peer")

    orch._run_doc = _boom
    chunks = asyncio.run(_collect(orch))

    failed = [c for c in chunks if isinstance(c, dict) and c.get("type") == "run_failed"]
    assert len(failed) == 1, "兜底异常必须发且只发一条 run_failed"
    assert failed[0]["reason"] == "upstream_error"
    assert failed[0]["failure_reason"] == "upstream_error"
    assert "RuntimeError: connection reset by peer" in failed[0]["reason_detail"]
    # 具体失败原因仍播给用户；半截产出不得落库成可确认草稿
    assert any("阶段执行失败" in b.get("text", "") for b in _banners(chunks))
    assert not any("未产生有效产出" in b.get("text", "") for b in _banners(chunks)), (
        "已播报具体失败原因时不得再追加通用收尾文案")
    assert ("research", "") not in orch.state.records


# ============ 5) 无错误但产出为空 → 必须显式判零产出，不得无声通过 ============
def test_generic_banner_kept_when_silently_empty():
    """执行器没报错、却也没吐出任何正文（静默空跑）→ 必须报出来。

    2026-11-20 调整：空跑以前只落到那条通用提示「阶段未产生有效产出」，用户看不出
    原因（现场就表现为「有思考过程、没有任何产出」）。现在走 fatal 通道报
    `zero_output`，banner 带具体成因，stage_runs 也能按 reason 归因。
    """
    orch = make_orchestrator()
    _setup_mocks(orch)

    async def _empty(*a, **k):
        if False:
            yield

    orch._run_doc = _empty
    chunks = asyncio.run(_collect(orch))

    texts = [b.get("text", "") for b in _banners(chunks)]
    assert any("未产生阶段产出" in t for t in texts)
    failed = [c for c in chunks if c.get("type") == "run_failed"]
    assert failed and failed[-1]["reason"] == "zero_output"
