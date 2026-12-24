"""自研构建（self 模式）工具循环：事件契约 / 改码落地 / 轮次收尾 / 上下文裁剪。"""

import asyncio
import json

import pytest

from forge.llm_client import estimate_messages_tokens
from forge.self_build_agent import (
    _trim_messages,
    run_tool_loop,
    self_build_tool_guide,
)
from forge.self_build_tools import WorkspaceTools


def _ws_tools(tmp_path):
    repo = tmp_path / "order-core"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "App.java").write_text("class App {}\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "order-core").symlink_to(repo)
    return repo, WorkspaceTools(str(ws), {"order-core": str(repo)})


async def _collect(gen):
    return [ev async for ev in gen]


async def test_loop_applies_tool_then_outputs_final_document(tmp_path):
    repo, tools = _ws_tools(tmp_path)
    script = [
        {"ok": True, "content": "", "reasoning": "先改文件", "tool_calls": [
            {"id": "c1", "name": "replace_in_file",
             "arguments": json.dumps({"path": "./order-core/src/App.java",
                                      "old": "class App {}", "new": "class App { int paid; }"})},
        ], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
        {"ok": True, "content": "## 构建变更说明\n\n改了 App。\n\n## 验证结果\n\n通过。",
         "reasoning": "", "tool_calls": [], "usage": {"prompt_tokens": 20, "completion_tokens": 8,
                                                      "total_tokens": 28}},
    ]
    seen_calls = []

    async def chat(messages, tls, max_tokens=None):
        seen_calls.append((len(messages), tls))
        return script.pop(0)

    events = await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "改码"}],
        tools=[], tool_runner=tools, max_rounds=5))

    # 文件真的被改了
    assert "paid" in (repo / "src" / "App.java").read_text(encoding="utf-8")
    types = [e.get("type") for e in events]
    assert "thought" in types and "usage" in types
    contents = "".join(e.get("text", "") for e in events if e.get("type") == "content")
    assert "## 构建变更说明" in contents
    # 工具调用有过程播报
    notices = "".join(e.get("text", "") for e in events if e.get("type") == "notice")
    assert "replace_in_file" in notices and "已替换" in notices
    # 第二轮调用时 messages 已追加 assistant(tool_calls) + tool 结果
    assert seen_calls[1][0] >= 3


async def test_loop_reports_fatal_error_from_chat(tmp_path):
    _repo, tools = _ws_tools(tmp_path)

    async def chat(messages, tls, max_tokens=None):
        return {"ok": False, "fatal_reason": "ctx_exceeded", "error": "超窗"}

    events = await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "x"}],
        tools=[], tool_runner=tools, max_rounds=3))
    errs = [e for e in events if e.get("type") == "error"]
    assert errs and errs[0]["fatal"] is True and errs[0]["reason"] == "ctx_exceeded"


async def test_loop_max_rounds_forces_final_answer_without_tools(tmp_path):
    _repo, tools = _ws_tools(tmp_path)
    calls = []

    async def chat(messages, tls, max_tokens=None):
        calls.append(tls)
        if tls is None:
            return {"ok": True, "content": "## 构建变更说明\n\n收尾", "reasoning": "",
                    "tool_calls": [], "usage": None}
        return {"ok": True, "content": "", "reasoning": "", "usage": None, "tool_calls": [
            {"id": "c", "name": "list_files", "arguments": "{}"},
        ]}

    events = await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "x"}],
        tools=[{"type": "function"}], tool_runner=tools, max_rounds=2))
    assert len(calls) == 3 and calls[-1] is None
    assert any(e.get("type") == "content" and "收尾" in e.get("text", "") for e in events)


async def test_loop_empty_response_is_fatal_zero_output(tmp_path):
    _repo, tools = _ws_tools(tmp_path)

    async def chat(messages, tls, max_tokens=None):
        return {"ok": True, "content": "   ", "reasoning": "", "tool_calls": [], "usage": None}

    events = await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "x"}],
        tools=[], tool_runner=tools, max_rounds=3))
    errs = [e for e in events if e.get("type") == "error"]
    assert errs and errs[0]["reason"] == "zero_output"


def test_trim_messages_shrinks_tool_outputs_and_drops_old_rounds():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "instruction"},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "content": "A" * 20000},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "content": "B" * 20000},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "content": "C" * 20000},
    ]
    before = estimate_messages_tokens(messages)
    _trim_messages(messages, 6000)
    after = estimate_messages_tokens(messages)
    assert after < before
    assert messages[0]["content"] == "sys"
    assert messages[1]["content"] == "instruction"
    assert after <= int(6000 * 0.85)


def test_tool_guide_mentions_repo_root_and_no_tools_tail():
    guide = self_build_tool_guide(["order-core"], True)
    assert "./order-core" in guide
    assert "隔离副本" in guide
    assert "停止调用工具" in guide
    assert "真实代码库" in self_build_tool_guide(["order-core"], False)


async def test_loop_emits_heartbeat_while_waiting(tmp_path):
    """非流式调用等待期间必须有心跳事件，否则前端看起来就是卡死。"""
    _repo, tools = _ws_tools(tmp_path)

    async def chat(messages, tls, max_tokens=None):
        await asyncio.sleep(0.15)
        return {"ok": True, "content": "## 构建变更说明\n\n完成", "reasoning": "",
                "tool_calls": [], "usage": None}

    events = await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "x"}], tools=[],
        tool_runner=tools, max_rounds=2, heartbeat_seconds=0.03))
    notices = "".join(e.get("text", "") for e in events if e.get("type") == "notice")
    assert "仍在推理" in notices
    assert any(e.get("type") == "content" for e in events)


async def test_loop_times_out_slow_round(tmp_path):
    """单轮超过超时上限必须明确失败（reason=timeout），不能无限挂起。"""
    _repo, tools = _ws_tools(tmp_path)
    cancelled = []

    async def chat(messages, tls, max_tokens=None):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return {"ok": True, "content": "late", "reasoning": "", "tool_calls": [], "usage": None}

    events = await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "x"}], tools=[],
        tool_runner=tools, max_rounds=2, round_timeout=0.08, heartbeat_seconds=0.02))
    errs = [e for e in events if e.get("type") == "error"]
    assert errs and errs[0]["fatal"] is True and errs[0]["reason"] == "timeout"
    assert cancelled, "超时后应取消底层 LLM 请求"


async def test_loop_passes_round_and_final_max_tokens(tmp_path):
    """工具轮与收尾轮分别使用各自的 max_tokens 上限。"""
    _repo, tools = _ws_tools(tmp_path)
    seen = []

    async def chat(messages, tls, max_tokens=None):
        seen.append((tls is None, max_tokens))
        if tls is None:
            return {"ok": True, "content": "## 构建变更说明\n\n终稿", "reasoning": "",
                    "tool_calls": [], "usage": None}
        return {"ok": True, "content": "", "reasoning": "", "usage": None,
                "tool_calls": [{"id": "c", "name": "list_files", "arguments": "{}"}]}

    await _collect(run_tool_loop(
        chat=chat, messages=[{"role": "user", "content": "x"}], tools=[{"type": "function"}],
        tool_runner=tools, max_rounds=1, round_max_tokens=2048, final_max_tokens=8192))
    assert seen[0] == (False, 2048)
    assert seen[1] == (True, 8192)
