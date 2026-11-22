"""伪工具调用块清洗（strip_tool_markup / strip_narration 第三步）。

背景（2026-11-20 现场）：文档阶段已给 CLI 传 `--tools ""` 禁工具，但执行器 CLI 的
agent 提示词仍教模型「先建任务再干活」，模型把 `<taskCreate>…</taskCreate>` 当正文
吐出来。`strip_narration` 只认自述旁白，于是这 135 字符的工具块被当作草稿落库、
会话报 success —— 用户看到的是「只有思考过程、没有任何产出」。

本测试锁定两件事：
  1) 工具块必须被清掉（连同它前面的过程叙述，清洗后应为空）；
  2) 真实内容不许被误删——代码围栏内的示例、小写的真实 XML 片段、块内含 Markdown
     结构的内容一律保留（宁可不删不可误删）。
"""

import asyncio

import pytest

from conftest import REQ, make_orchestrator
from forge.stage_pending import StagePendingMixin

# 现场原文（订单系统 research 阶段实际落库的内容，含前面两句开场白）
ON_SITE = """I'll analyze the codebase and produce the research report. Let me start by examining the relevant code structures.
Let me search for the existing delivery order push logic to understand the current flow and identify the outbound fulfillment mechanism.
<taskCreate>
<name>调研雅斯生活小程序订单三方履约改造-可行性分析</name>
<status>in_progress</status>
<expectedResult>完成可行性调研结论</expectedResult>
</taskCreate>"""


def test_on_site_tool_block_cleans_to_empty():
    """现场原文 → 清洗后为空（它一个字都不是交付内容）。"""
    assert StagePendingMixin.strip_narration(ON_SITE) == ""


def test_todo_write_block_removed():
    doc = """<TodoWrite>
<todos>
<item>读代码</item>
<item>写报告</item>
</todos>
</TodoWrite>"""
    assert StagePendingMixin.strip_tool_markup(doc) == ""


def test_unknown_camel_case_block_removed():
    """不在清单里的 CamelCase 工具块也要删（块内无任何 Markdown 结构）。"""
    doc = "<RunShell><command>ls -al</command></RunShell>"
    assert StagePendingMixin.strip_tool_markup(doc) == ""


def test_block_with_markdown_kept():
    """块内有标题 / 列表的内容不当工具块（保守：宁可不删）。"""
    doc = "<Note>\n## 小节\n- 条目\n</Note>"
    assert "<Note>" in StagePendingMixin.strip_tool_markup(doc)


def test_lowercase_xml_kept():
    """真实 XML 片段（小写标签）不删——调研报告里经常粘 maven / mybatis 片段。"""
    doc = "<dependency><groupId>com.x</groupId></dependency>"
    assert StagePendingMixin.strip_tool_markup(doc) == doc


def test_fenced_xml_untouched():
    """代码围栏内一律不动（示例代码不是工具调用）。"""
    doc = "```xml\n<taskCreate><name>x</name></taskCreate>\n```\n"
    assert "<taskCreate>" in StagePendingMixin.strip_tool_markup(doc)


def test_real_document_survives():
    """工具块被删、正文照旧，且不产生多余空行。"""
    doc = (
        "# 调研报告\n\n"
        "## 代码分析\n订单系统已支持磁条卡核销。\n\n"
        "<taskCreate>\n<name>建任务</name>\n</taskCreate>\n\n"
        "## 结论\n可行。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    assert "taskCreate" not in out
    assert "# 调研报告" in out and "## 结论" in out and "可行。" in out
    assert "\n\n\n" not in out


def test_idempotent():
    once = StagePendingMixin.strip_narration(ON_SITE)
    assert StagePendingMixin.strip_narration(once) == once


# ---------------------------------------------------------------- 零产出闸门
TOOL_ONLY_DOC = ON_SITE


def _setup(orch):
    orch._probe_proxy = lambda: True

    async def _no_reflection(*a, **k):
        if False:
            yield

    orch._reflect_on_acceptance = _no_reflection

    async def _fake_run_doc(stage, requirement_id, provider=None, model=None,
                            code_changes="", codebase_id=None, fix_feedback=""):
        yield {"type": "content", "text": TOOL_ONLY_DOC}

    orch._run_doc = _fake_run_doc


def test_tool_markup_only_output_fails_instead_of_saving():
    """只剩工具块 = 零产出：必须报 zero_output，且不得当成草稿保存。

    此前不落库、不报错、会话照报 done —— 前端只显示「没有产出」，无从归因。
    """
    orch = make_orchestrator()
    _setup(orch)
    chunks = asyncio.run(_collect(orch))

    events = [c for c in chunks if isinstance(c, dict)]
    failed = [c for c in events if c.get("type") == "run_failed"]
    assert failed, "零产出必须走 fatal 通道，不能静默收尾"
    assert failed[-1]["reason"] == "zero_output"

    banners = [c.get("text", "") for c in events if c.get("type") == "banner"]
    assert any("未产生阶段产出" in t for t in banners)
    assert any("未保存草稿" in t for t in banners)


def test_build_kind_empty_output_not_judged_zero():
    """构建类阶段（kind=claude_code）的交付物是代码，正文为空不算零产出。

    零产出闸门只针对「以文档为交付物」的阶段；构建阶段模型可能只改码不写汇报，
    拿「没有文档」判它失败会把正常的构建运行整成 failed。
    """
    orch = make_orchestrator()
    _setup(orch)
    real_eff = orch.effective_pipeline

    async def _eff(req):
        d = await real_eff(req)
        # 与 runners_shell 的 `is_build` 同一判据：kind=claude_code
        d["stages"]["research"]["kind"] = "claude_code"
        return d

    orch.effective_pipeline = _eff

    async def _empty_build(*a, **k):
        if False:
            yield

    orch._run_build_self = _empty_build
    chunks = asyncio.run(_collect(orch))

    events = [c for c in chunks if isinstance(c, dict)]
    assert not [c for c in events if c.get("type") == "run_failed"]
    assert not any("未产生阶段产出" in (c.get("text") or "")
                   for c in events if c.get("type") == "banner")


async def _collect(orch):
    out = []
    async for ch in orch.run_stage("research", REQ, codebase_id=""):
        out.append(ch)
    return out
