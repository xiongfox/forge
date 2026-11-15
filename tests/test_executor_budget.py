"""执行器上下文预算（2026-11-15 research 阶段「跑完却反问用户要做什么」的回归锁）。

事故链路：research 提示词 ≈3.1 万 tokens，Claude Code 又把 20 个工具 schema + system
（实测 6.4 万字符 ≈1.7 万 tokens）塞进同一次请求，且默认索要 max_tokens=32000。
在 num_ctx=32768 的本地模型上，提示词只剩几百 token，任务描述被 Ollama 静默截断丢弃，
模型只看到 system，于是复述工具清单反问用户；该反问又被当成 result 正文落库成草稿。

本文件锁三件事：
1. 输出上限必须显式注入 CLI（默认 32000 → 配置值），把窗口让给提示词；
2. 启动子进程前必须做「固有开销 + 提示词 + 输出」预算校验，超限快速失败；
3. 运行面板可看到本次预算构成（可观测性，避免再从日志反推）。
"""

import asyncio

import pytest

from forge.runners import common as runners_common
from forge.runners.runners_shell import RunnersShellMixin


class _DummyRunner(RunnersShellMixin):
    """仅用于调用 _run_shell_stream 前置校验的轻量实例（不触碰编排器状态）。"""


def _provider(**over):
    p = {
        "label": "Claude CLI（执行器后端）",
        "type": "claude_cli",
        "base_url": "http://127.0.0.1:4000",
        "default_model": "qwen3:14b",
        "small_fast_model": "qwen3:14b",
        "api_key": "local",
        "context_limit": 32768,
        "max_output_tokens": 6000,
    }
    p.update(over)
    return p


async def _first_event(agen):
    """取第一个事件后立即关闭生成器——此时尚未构建命令、更未启动子进程。"""
    try:
        return await agen.__anext__()
    finally:
        await agen.aclose()


# ----------------------- token 估算口径 -----------------------

def test_estimate_tokens_counts_cjk_as_one_and_ascii_as_quarter():
    assert runners_common.estimate_tokens("") == 0
    # 10 个汉字（10）+ 4 个 ASCII 字符（1）
    assert runners_common.estimate_tokens("汉字汉字汉字汉字汉字abcd") == 11
    # 纯 ASCII：4 字符 ≈ 1 token
    assert runners_common.estimate_tokens("abcdefgh") == 2


def test_estimate_tokens_int_floor():
    # 不足 4 字符的 ASCII 也应记 0（int 截断），避免短串被高估
    assert runners_common.estimate_tokens("ab") == 0


# ----------------------- 输出上限注入 -----------------------

def test_build_cli_env_injects_default_output_cap():
    env = runners_common._build_cli_env(
        "claude", "http://127.0.0.1:4000", "qwen3:14b", "qwen3:14b", "k", "sonnet")
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == str(
        runners_common.DEFAULT_CLI_MAX_OUTPUT_TOKENS)
    # 默认值必须远小于 Claude Code 的 32000，否则窗口仍会被输出预留吃光
    assert runners_common.DEFAULT_CLI_MAX_OUTPUT_TOKENS <= 8192


def test_build_cli_env_honours_explicit_max_output():
    env = runners_common._build_cli_env(
        "claude", "http://b", "m", "m", "k", "sonnet", 2500)
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "2500"


# ----------------------- 预算预检 -----------------------

def test_shell_stream_blocks_prompt_beyond_context_budget():
    runner = _DummyRunner()
    # 9 字 × 5000 轮 = 45000 tokens，远超 32768 窗口
    huge = "订单主流程回归测试" * 5000
    agen = runner._run_shell_stream("claude", "/tmp", huge, [], _provider())
    with pytest.raises(RuntimeError, match="上下文预算超限"):
        asyncio.run(_first_event(agen))


def test_blocked_error_message_is_actionable():
    runner = _DummyRunner()
    agen = runner._run_shell_stream(
        "claude", "/tmp", "汉字" * 30000, [], _provider())
    with pytest.raises(RuntimeError) as ei:
        asyncio.run(_first_event(agen))
    msg = str(ei.value)
    # 必须给出可操作路径，而不是一句「超限」了事
    assert "自研" in msg
    assert "context_limit" in msg
    assert "max_output_tokens" in msg


def test_shell_stream_announces_budget_when_within_limit():
    runner = _DummyRunner()
    agen = runner._run_shell_stream("claude", "/tmp", "调研这个需求", [], _provider())
    ev = asyncio.run(_first_event(agen))
    assert ev["type"] == "notice"
    assert "上下文预算" in ev["text"]
    assert "32,768" in ev["text"]


def test_shell_stream_skips_check_without_context_limit():
    """未配置窗口上限的后端（云厂商）不拦截，与自研路径口径一致。"""
    runner = _DummyRunner()
    agen = runner._run_shell_stream(
        "claude", "/tmp", "x" * 200_000, [], _provider(context_limit=None))
    ev = asyncio.run(_first_event(agen))
    assert ev["type"] == "notice"
    assert "未配置窗口上限" in ev["text"]


def test_provider_config_exposes_max_output_tokens():
    """providers.yaml 的 max_output_tokens 必须能透传到执行器（否则预检用默认值）。"""
    from forge.llm_client import LLMClient

    client = LLMClient.__new__(LLMClient)
    p = client._normalize_provider(
        "claude_litellm",
        {"type": "claude_cli", "proxy_url": "http://127.0.0.1:4000",
         "context_limit": 32768, "max_output_tokens": 4321},
    )
    assert p["context_limit"] == 32768
    assert p["max_output_tokens"] == 4321
