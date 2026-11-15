"""多执行器（claude / workbuddy / qoder / trae / dsh）适配层测试。

核心断言不是「字符串拼得对不对」，而是：
  - 每个 CLI 的**非交互形态**被正确表达（trae 是 `exec` 子命令 + 位置参数，
    dsh 是 `--profile headless`，其余是 `-p`）——拼错位置会让 CLI 进交互模式卡死；
  - 环境注入按执行器类型分派（claude 走代理，native 完全不注入）；
  - 正文获取按 output_mode 分派，且**用真实子进程跑一遍**（stub 脚本），
    避免「mock 掉 subprocess 后自我感觉良好」。
"""

import asyncio
import os
import stat

import pytest

from forge.cli_executors import (
    EXECUTORS,
    SHELL_CLI_IDS,
    get_executor,
    is_known_cli,
    reload_overrides,
)
from forge.runners.cli_parsers import (
    extract_final_text,
    parse_stream_event,
    try_parse_json_line,
)
from forge.runners.common import _build_cli_env
from forge.runners.runners_shell import RunnersShellMixin


# ===========================================================================
# 1. 注册表
# ===========================================================================

def test_registry_covers_all_five_executors_and_keeps_claude_first():
    assert SHELL_CLI_IDS == ("claude", "workbuddy", "qoder", "trae", "dsh")
    for eid in SHELL_CLI_IDS:
        ex = EXECUTORS[eid]
        assert ex.id == eid
        assert ex.label and ex.install_hint
        assert ex.bins, f"{eid} 必须至少有一个可执行候选名"


def test_only_claude_requires_proxy_backend():
    """其余 CLI 自带账号体系，不应被要求配 claude_cli 后端（否则选了也用不了）。"""
    assert [e.id for e in EXECUTORS.values() if e.requires_proxy] == ["claude"]
    assert all(e.env_kind == "native"
               for e in EXECUTORS.values() if e.id != "claude")


def test_unknown_cli_falls_back_to_claude_but_is_reportable():
    assert get_executor("cursor").id == "claude"
    assert not is_known_cli("cursor")
    assert is_known_cli("QODER")          # 大小写不敏感


# ===========================================================================
# 2. 命令拼装（各 CLI 的非交互形态差异）
# ===========================================================================

@pytest.mark.parametrize("cli,expected_prefix", [
    ("claude", ["claude", "-p"]),
    ("workbuddy", ["workbuddy", "-p"]),
    ("qoder", ["qoder", "-p"]),
    ("trae", ["traecli", "exec"]),
    ("dsh", ["dsh", "--profile", "headless"]),
])
def test_build_argv_prefix_matches_each_cli_noninteractive_form(cli, expected_prefix):
    ex = get_executor(cli)
    argv = ex.build_argv(ex.bins[0], "PROMPT")
    assert argv[:len(expected_prefix)] == expected_prefix


def test_claude_command_is_byte_identical_to_pre_multi_cli_behaviour():
    """重构前 claude 的命令数组必须逐字不变——这是零回归的硬约束。"""
    from forge.runners.runners_shell import RunnersShellMixin as M
    import types
    m = M._build_cli_command.__get__(types.SimpleNamespace(
        _normalize_cli_model=M._normalize_cli_model))
    cmd = m("claude", "PROMPT", "chat", ["Read", "Edit"])
    assert cmd == [
        "claude", "-p", "PROMPT", "--output-format", "stream-json", "--verbose",
        "--model", "sonnet",            # 非档位别名被降级
        "--allowedTools", "Read", "--allowedTools", "Edit",
    ]


def test_tool_flag_styles_differ_per_cli():
    """工具授权参数名与取值风格各家不同，拼错会被 CLI 当未知参数直接退出。"""
    assert get_executor("claude").tool_flag == "--allowedTools"
    assert get_executor("claude").tool_arg_style == "repeat"
    assert get_executor("workbuddy").tool_flag == "--allowedTools"
    assert get_executor("workbuddy").tool_arg_style == "csv"   # 官方支持逗号串
    assert get_executor("qoder").tool_flag == "--allowed-tools"
    assert get_executor("trae").tool_flag == "--allowed-tool"
    assert get_executor("dsh").tool_flag is None               # headless 不授工具

    argv = get_executor("qoder").build_argv("qoder", "P", allowed_tools=["Read", "Bash"])
    assert argv[argv.index("--allowed-tools") + 1] == "Read,Bash"


def test_positional_prompt_executors_put_prompt_last():
    """trae / dsh 的提示词是位置参数：必须最后，否则会被当成上一个选项的取值。"""
    for cid in ("trae", "dsh"):
        argv = get_executor(cid).build_argv(get_executor(cid).bins[0], "任务正文")
        assert argv[-1] == "任务正文"


def test_trae_writes_final_message_to_file_and_grants_workspace_write_on_build():
    ex = get_executor("trae")
    argv = ex.build_argv("traecli", "P", edit_files=True, final_file="/tmp/f.md")
    assert argv[argv.index("--output-last-message") + 1] == "/tmp/f.md"
    assert "-s" in argv and argv[argv.index("-s") + 1] == "workspace-write"
    # 只读场景（doc 阶段）不应带写权限
    argv_doc = ex.build_argv("traecli", "P", edit_files=False)
    assert "-s" not in argv_doc


def test_trae_and_dsh_do_not_pass_model_flag():
    """文档未列 --model 的 CLI 传了会直接启动失败，故由 CLI 自身配置决定模型。"""
    assert get_executor("trae").model_flag is None
    assert get_executor("dsh").model_flag is None
    assert get_executor("qoder").model_flag == "--model"


def test_build_cli_command_rejects_unknown_executor():
    import types
    m = RunnersShellMixin._build_cli_command.__get__(types.SimpleNamespace(
        _normalize_cli_model=RunnersShellMixin._normalize_cli_model))
    with pytest.raises(RuntimeError, match="不支持的执行器"):
        m("cursor", "P", "claude-3", [])


def test_command_name_prefers_explicit_override(monkeypatch):
    ex = get_executor("qoder")
    monkeypatch.setenv("FORGE_CLI_QODER_BIN", "/opt/custom/qodercn")
    assert ex.command_name() == "/opt/custom/qodercn"
    monkeypatch.delenv("FORGE_CLI_QODER_BIN")
    # 未显式指定 → 裸名交给 PATH（避免把本机绝对路径写进命令与日志）
    assert ex.command_name() == "qoder"


# ===========================================================================
# 3. 环境注入
# ===========================================================================

def test_claude_gets_proxy_env_but_native_clis_get_none():
    env = _build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat", "k", "sonnet", 6000)
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "chat"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "6000"

    for cid in ("workbuddy", "qoder", "trae", "dsh"):
        e = _build_cli_env(cid, "http://127.0.0.1:4000", "chat", "chat", "k", "chat", 6000)
        assert "ANTHROPIC_BASE_URL" not in e, f"{cid} 不应被注入代理地址"
        assert "ANTHROPIC_API_KEY" not in e


# ===========================================================================
# 4. 事件归一化（多 CLI 形状）
# ===========================================================================

def test_parser_handles_claude_shape():
    ev = parse_stream_event({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "中间轮"}]},
    }, doc_mode=True)
    assert ev == [{"type": "thought", "text": "中间轮", "src": "assistant_text"}]

    ev = parse_stream_event({"type": "result", "result": "最终结论"}, doc_mode=True)
    assert ev[0] == "最终结论"


def test_parser_handles_workbuddy_message_shape():
    """WorkBuddy/CodeBuddy 用 type:"message" + content[].output_text，与 claude 不同。"""
    ev = parse_stream_event({
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "workbuddy 的正文"}],
    }, doc_mode=False)
    assert "workbuddy 的正文" in ev


def test_parser_ignores_user_echo_and_extracts_result_from_openai_shape():
    ev = parse_stream_event({
        "type": "message", "role": "user",
        "content": [{"type": "input_text", "text": "这是提示词回显"}],
    }, doc_mode=False)
    assert ev == []

    ev = parse_stream_event({
        "output": [{"content": [{"type": "output_text", "text": "响应体"}]}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }, doc_mode=False)
    assert "响应体" in ev
    usage = [e for e in ev if isinstance(e, dict) and e.get("type") == "usage"]
    assert usage and usage[0]["total_tokens"] == 13


def test_parser_never_treats_unknown_json_as_body():
    assert parse_stream_event({"type": "file-history-snapshot"}, doc_mode=False) == []
    assert try_parse_json_line("Starting agent...") is None
    assert try_parse_json_line('{"type":"result","result":"x"}')["result"] == "x"


def test_extract_final_text_reads_file_or_returns_empty(tmp_path):
    f = tmp_path / "final.md"
    f.write_text("最终消息\n", encoding="utf-8")
    assert extract_final_text(str(f)) == "最终消息"
    assert extract_final_text(str(tmp_path / "missing.md")) == ""


# ===========================================================================
# 5. 端到端：真实子进程（stub CLI）
# ===========================================================================

def _write_stub(tmp_path, name: str, body: str) -> str:
    """写一个可执行的 stub CLI，落盘到临时目录并返回路径。"""
    p = tmp_path / name
    p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def _drain(coro) -> str:
    async def _run():
        out = ""
        async for chunk in coro:
            if isinstance(chunk, str):
                out += chunk
        return out
    return asyncio.run(_run())


def test_end_to_end_text_mode_executor(tmp_path, monkeypatch):
    """dsh（text 模式）：stdout 即最终响应，逐行进正文。"""
    stub = _write_stub(tmp_path, "dsh", 'print("headless 结论：已实现")\n')
    monkeypatch.setenv("FORGE_CLI_DSH_BIN", stub)

    orch = RunnersShellMixin()
    out = _drain(orch._run_shell_stream(
        "dsh", str(tmp_path), "任务", [], {}, None, edit_files=False))
    assert "headless 结论：已实现" in out
    # 纯文本模式的正文必须同时进 _last_build_result（build 变更检测读它）
    assert "已实现" in orch._last_build_result


def test_end_to_end_last_message_file_mode(tmp_path, monkeypatch):
    """trae（last-message-file）：stdout 是过程，正文从落盘文件取。"""
    stub = _write_stub(tmp_path, "traecli", '''
import sys
path = sys.argv[sys.argv.index("--output-last-message") + 1]
print("过程日志：读取文件…")
with open(path, "w", encoding="utf-8") as f:
    f.write("trae 的最终产出")
''')
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", stub)

    orch = RunnersShellMixin()
    out = _drain(orch._run_shell_stream(
        "trae", str(tmp_path), "任务", [], {}, None, edit_files=False))
    assert "trae 的最终产出" in out
    # 过程日志不能混进产出正文
    assert "过程日志" not in out


def test_end_to_end_stream_json_mode_uses_normalizer(tmp_path, monkeypatch):
    """workbuddy（stream-json + 非 claude 事件形状）：归一化后正文正确落草稿。"""
    stub = _write_stub(tmp_path, "workbuddy", '''
import json
print(json.dumps({"type": "message", "role": "assistant",
                  "content": [{"type": "output_text", "text": "中间过程"}]}, ensure_ascii=False))
print(json.dumps({"type": "result", "result": "最终报告正文",
                  "usage": {"input_tokens": 100, "output_tokens": 20}}, ensure_ascii=False))
''')
    monkeypatch.setenv("FORGE_CLI_WORKBUDDY_BIN", stub)

    orch = RunnersShellMixin()
    out = _drain(orch._run_shell_stream(
        "workbuddy", str(tmp_path), "任务", [], {}, None, edit_files=False))
    # doc 阶段：正文只取最终 result，中间轮只作 thought
    assert "最终报告正文" in out
    assert "中间过程" not in out
    assert orch._last_build_result == "最终报告正文"


def test_missing_cli_fails_fast_with_install_hint(monkeypatch):
    """未安装时要在启动前给出安装/配置指引，而不是裸 FileNotFoundError。"""
    monkeypatch.delenv("FORGE_CLI_QODER_BIN", raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")
    reload_overrides()

    orch = RunnersShellMixin()
    with pytest.raises(RuntimeError) as ei:
        _drain(orch._run_shell_stream(
            "qoder", "/tmp", "任务", [], {}, None, edit_files=False))
    msg = str(ei.value)
    assert "未找到执行器 Qoder CLI" in msg
    assert "FORGE_CLI_QODER_BIN" in msg
    assert "executors.yaml" in msg


def test_native_executor_never_receives_litellm_alias(tmp_path, monkeypatch):
    """forge 的模型名是 LiteLLM 别名（chat 等），传给自带账号体系的 CLI 必被拒绝。

    这条锁定「native 执行器只用自己的模型配置」——否则用户从卡片切到 qoder 后，
    阶段上残留的 `chat` 会被原样发过去，报「模型不存在」。
    """
    argv_out = tmp_path / "argv.txt"
    stub = _write_stub(tmp_path, "qoder", f"""
import os, sys
open({str(argv_out)!r}, "w").write(" ".join(sys.argv[1:]))
""")
    monkeypatch.setenv("FORGE_CLI_QODER_BIN", stub)

    orch = RunnersShellMixin()
    _drain(orch._run_shell_stream(
        "qoder", str(tmp_path), "任务", [], {}, "chat", edit_files=False))
    argv = argv_out.read_text(encoding="utf-8")
    assert "--model" not in argv
    assert "chat" not in argv


def test_native_executor_default_model_is_empty_without_config():
    # 没配 executors.yaml 的 model 时留空（用 CLI 默认模型），绝不能拿 forge 的别名顶上
    for cid in ("workbuddy", "qoder", "trae", "dsh"):
        assert get_executor(cid).default_model == ""
