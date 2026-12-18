"""多执行器（claude / codebuddy / trae / dsh）适配层测试。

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
    native_shell_model,
    normalize_cli_id,
)
from forge.runners.cli_parsers import (
    extract_final_text,
    parse_stream_event,
    try_parse_json_line,
)
from forge.runners.common import _build_cli_env
from forge.runners.runners_shell import RunnersShellMixin


@pytest.fixture(autouse=True)
def _isolate_from_local_executors_config(monkeypatch):
    """这些测试测**描述符本身的命令拼装/解析**，不该被本机 executors.yaml 干扰。

    默认 use_gateway 已反转成 true，native 路径要显式关掉才会走「不注入代理」分支；
    否则会被当成网关路径要求 claude_cli 后端——与本文件要验证的语义无关。
    统一 mock 成「三者显式关闭」，让测试确定性。网关行为由 test_executor_gateway.py 专测。
    """
    monkeypatch.setattr(
        "forge.cli_executors._load_overrides",
        lambda: {"codebuddy": {"use_gateway": False},
                 "trae": {"use_gateway": False},
                 "dsh": {"use_gateway": False}},
    )


# ===========================================================================
# 1. 注册表
# ===========================================================================

def test_registry_covers_all_four_executors_and_keeps_claude_first():
    assert SHELL_CLI_IDS == ("claude", "codebuddy", "trae", "dsh")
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
    assert is_known_cli("TRAE")          # 大小写不敏感
    assert not is_known_cli("qoder")     # qoder 已移除，不再识别


def test_legacy_workbuddy_alias_maps_to_codebuddy():
    """早期版本把 CodeBuddy CLI 记作 workbuddy（本机并无该可执行文件）。

    库里残留的 shell_cli="workbuddy" 必须读成 codebuddy，否则会被当成未知执行器
    回落到 claude —— 表现为「界面显示一个 CLI、实际跑另一个」。
    """
    assert get_executor("workbuddy").id == "codebuddy"
    assert get_executor("WorkBuddy").id == "codebuddy"
    assert normalize_cli_id("workbuddy") == "codebuddy"
    assert is_known_cli("workbuddy")
    # 下拉清单里只应有新 id，不能出现 workbuddy
    assert "workbuddy" not in SHELL_CLI_IDS


# ===========================================================================
# 2. 命令拼装（各 CLI 的非交互形态差异）
# ===========================================================================

@pytest.mark.parametrize("cli,expected_prefix", [
    ("claude", ["claude", "-p"]),
    ("codebuddy", ["codebuddy", "-p"]),
    ("trae", ["traecli", "exec"]),
    ("dsh", ["dsh", "--profile", "headless"]),
])
def test_build_argv_prefix_matches_each_cli_noninteractive_form(cli, expected_prefix):
    ex = get_executor(cli)
    argv = ex.build_argv(ex.bins[0], "PROMPT")
    assert argv[:len(expected_prefix)] == expected_prefix


def test_trae_always_passes_skip_git_repo_check():
    """trae 必须无条件带 --skip-git-repo-check：forge 的 cwd 是临时空目录，非 git 仓库。"""
    ex = get_executor("trae")
    argv = ex.build_argv(ex.bins[0], "PROMPT")
    assert "--skip-git-repo-check" in argv
    # 必须是选项，不能落在提示词位置之后（否则会被当 prompt 的取值）
    assert argv.index("--skip-git-repo-check") < argv.index("PROMPT")


def test_dsh_uses_json_event_stream():
    """dsh 必须带 --json 且输出模式为 stream-json，正文才只取 final。"""
    ex = get_executor("dsh")
    assert ex.output_mode == "stream-json"
    argv = ex.build_argv(ex.bins[0], "PROMPT")
    assert "--json" in argv
    assert argv.index("--json") < argv.index("PROMPT")


def test_dsh_overhead_is_below_claude_default():
    """dsh 无工具 schema，固有开销必须小于 Claude 默认，否则技能预算被过度压缩。"""
    from forge.cli_executors import DEFAULT_CLI_FIXED_OVERHEAD_TOKENS
    assert 0 < get_executor("dsh").fixed_overhead_tokens < DEFAULT_CLI_FIXED_OVERHEAD_TOKENS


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


def test_doc_stage_disables_cli_tools_and_build_stage_keeps_them():
    """文档阶段只允许 stdout 产出：CLI 有 Write 时会把报告写文件再回一句权限说明，
    runner 会把那句说明当正文存草稿（实测事故）。`--tools ""` 从源头禁用。"""
    ex = get_executor("claude")
    doc = ex.build_argv("claude", "P", disable_tools=True)
    assert doc.count("--tools") == 1
    assert doc[doc.index("--tools") + 1] == ""

    build = ex.build_argv("claude", "P", disable_tools=False, allowed_tools=["Write"])
    assert "--tools" not in build
    assert build.count("--allowedTools") == 1

    # 两家主流 CLI 实测都支持 `--tools ""`；无该开关的执行器不得硬塞参数
    assert get_executor("codebuddy").build_argv(
        "codebuddy", "P", disable_tools=True).count("--tools") == 1
    assert get_executor("dsh").no_tools_flag is None


def test_runner_wires_disable_tools_to_doc_mode():
    import inspect
    from forge.runners.runners_shell import RunnersShellMixin

    src = inspect.getsource(RunnersShellMixin._run_shell_stream)
    # 2026-11-24 只读探索模式：doc 阶段默认仍全禁用，但显式传入只读集
    # （allowed_tools 非空）时不全禁——否则 `--tools ""` 会覆盖 `--allowedTools`。
    assert "disable_tools=not edit_files and not allowed_tools" in src


def test_readonly_tools_declared_for_doc_exploration():
    """doc 类阶段只读探索模式（2026-11-24）：claude/codebuddy 声明只读集；
    工具名体系不可枚举的执行器（trae/dsh）必须为 None——回落旧行为而非猜名字。"""
    assert get_executor("claude").readonly_tools == ("Read", "Grep", "Glob")
    assert get_executor("codebuddy").readonly_tools == ("Read", "Grep", "Glob")
    assert get_executor("trae").readonly_tools is None
    assert get_executor("dsh").readonly_tools is None
    # 只读集授权在 argv 里真实生效（csv 风格 codebuddy / repeat 风格 claude）
    cb_argv = get_executor("codebuddy").build_argv(
        "codebuddy", "P", allowed_tools=["Read", "Grep", "Glob"])
    assert cb_argv[cb_argv.index("--allowedTools") + 1] == "Read,Grep,Glob"
    cl_argv = get_executor("claude").build_argv(
        "claude", "P", allowed_tools=["Read", "Grep"])
    assert cl_argv.count("--allowedTools") == 2


def test_tool_flag_styles_differ_per_cli():
    """工具授权参数名与取值风格各家不同，拼错会被 CLI 当未知参数直接退出。"""
    assert get_executor("claude").tool_flag == "--allowedTools"
    assert get_executor("claude").tool_arg_style == "repeat"
    assert get_executor("codebuddy").tool_flag == "--allowedTools"
    assert get_executor("codebuddy").tool_arg_style == "csv"   # 官方支持逗号串
    assert get_executor("trae").tool_flag == "--allowed-tool"
    assert get_executor("dsh").tool_flag is None               # headless 不授工具


def test_positional_prompt_executors_put_prompt_last():
    """trae / dsh 的提示词是位置参数：必须最后，否则会被当成上一个选项的取值。"""
    for cid in ("trae", "dsh"):
        argv = get_executor(cid).build_argv(get_executor(cid).bins[0], "任务正文")
        assert argv[-1] == "任务正文"


def test_trae_uses_json_events_and_grants_workspace_write_on_build():
    ex = get_executor("trae")
    argv = ex.build_argv("traecli", "P", edit_files=True, final_file="/tmp/f.md")
    # 正文/思考都从 --json 事件流取，不再落 --output-last-message 文件
    assert "--json" in argv
    assert "--output-last-message" not in argv
    assert "-s" in argv and argv[argv.index("-s") + 1] == "workspace-write"
    # 只读场景（doc 阶段）不应带写权限
    argv_doc = ex.build_argv("traecli", "P", edit_files=False)
    assert "-s" not in argv_doc
    # Codex 系的信任检查开关仍在
    assert "--skip-git-repo-check" in argv_doc


def test_model_flag_matches_each_cli_real_interface():
    """模型开关一律以各 CLI 的 `--help` 实测为准，不能凭印象留空。

    早期版本把 trae 记成「无模型参数」，实际 `traecli exec --help` 明确有
    `-m, --model <MODEL>`——留空会让页面上的模型选择被静默丢弃（选了不生效）。
    dsh 是真的没有：headless profile 只认 Harness profile 里配置的模型路由。
    """
    assert get_executor("trae").model_flag == "-m"
    assert get_executor("codebuddy").model_flag == "--model"
    assert get_executor("dsh").model_flag is None
    # 前端据此决定「给不给下拉」：没有开关的执行器不该出现假入口
    assert get_executor("dsh").supports_model_selection is False
    assert get_executor("trae").supports_model_selection is True


def test_build_cli_command_rejects_unknown_executor():
    import types
    m = RunnersShellMixin._build_cli_command.__get__(types.SimpleNamespace(
        _normalize_cli_model=RunnersShellMixin._normalize_cli_model))
    with pytest.raises(RuntimeError, match="不支持的执行器"):
        m("cursor", "P", "claude-3", [])


def test_command_name_prefers_explicit_override(monkeypatch):
    ex = get_executor("codebuddy")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", "/opt/custom/codebuddy")
    assert ex.command_name() == "/opt/custom/codebuddy"
    monkeypatch.delenv("FORGE_CLI_CODEBUDDY_BIN")
    # 未显式指定 → 裸名交给 PATH（避免把本机绝对路径写进命令与日志）
    assert ex.command_name() == "codebuddy"


# ===========================================================================
# 3. 环境注入
# ===========================================================================

def test_claude_gets_proxy_env_but_native_clis_get_none():
    env = _build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat", "k", "sonnet", 6000)
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "chat"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "6000"

    for cid in ("codebuddy", "trae", "dsh"):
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


def test_parser_handles_codebuddy_message_shape():
    """CodeBuddy 用 type:"message" + content[].output_text，与 claude 不同。"""
    ev = parse_stream_event({
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "codebuddy 的正文"}],
    }, doc_mode=False)
    assert "codebuddy 的正文" in ev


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


@pytest.mark.parametrize("event,expected", [
    ({"type": "thinking", "text": "dsh 推理"}, "dsh 推理"),          # dsh --json 顶层
    ({"type": "thinking", "thinking": "claude 推理"}, "claude 推理"),
    ({"type": "reasoning", "reasoning_content": "openai 推理"}, "openai 推理"),
    ({"type": "message", "content": [{"type": "reasoning", "text": "嵌套推理"}]}, "嵌套推理"),
])
def test_parser_routes_thinking_to_thought_not_body(event, expected):
    """思考一律作 thought(src=thinking)，绝不进正文（doc / build 两种模式都成立）。"""
    for doc_mode in (True, False):
        ev = parse_stream_event(event, doc_mode=doc_mode)
        assert not any(isinstance(e, str) for e in ev), f"思考进了正文：{event}"
        assert any(isinstance(e, dict) and e.get("type") == "thought"
                   and e.get("src") == "thinking" and expected in e.get("text", "")
                   for e in ev), ev


def test_parser_handles_codex_jsonl_reasoning_and_agent_message():
    """traecli --json（codex-rs）：reasoning→thought，agent_message→正文，命令过程忽略。"""
    th = parse_stream_event(
        {"type": "item.completed", "item": {"id": "i0", "type": "reasoning", "text": "思考"}},
        doc_mode=True)
    assert th == [{"type": "thought", "text": "思考", "src": "thinking"}]

    body = parse_stream_event(
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "报告"}},
        doc_mode=True)
    assert body == ["报告"]

    # 命令执行 / 文件变更只作过程，不产正文也不产 thought
    ignored = parse_stream_event(
        {"type": "item.completed", "item": {"id": "i2", "type": "command_execution",
                                            "command": "ls"}}, doc_mode=True)
    assert ignored == []

    usage = parse_stream_event(
        {"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 5}}, doc_mode=True)
    assert usage and usage[0]["type"] == "usage" and usage[0]["total_tokens"] == 35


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


def _drain_events(coro) -> list:
    """收集所有事件（含 thought/usage dict），用于断言思考过程分流。"""
    async def _run():
        return [chunk async for chunk in coro]
    return asyncio.run(_run())


def test_end_to_end_dsh_json_mode_final_only(tmp_path, monkeypatch):
    """dsh（stream-json）：正文只取 final.text，过程的 text / thinking 事件不进草稿。

    切 JSON 模式前 dsh 是 text 模式，stdout 逐行全收——中间轮的「正在读取文件」、
    思考片段都会混进交付文档。现在按 dsh 官方 --json 事件流解析，doc 阶段只认 final。
    """
    stub = _write_stub(tmp_path, "dsh", r'''
import json
print(json.dumps({"type": "session", "sessionId": "s1"}))
print(json.dumps({"type": "status", "phase": "turn_start", "turn": 1}))
print(json.dumps({"type": "text", "text": "正在读取文件…"}))
print(json.dumps({"type": "thinking", "text": "先确认范围再下结论"}))
print(json.dumps({"type": "tool_call", "name": "read"}))
print(json.dumps({"type": "final", "sessionId": "s1", "reason": {"kind": "completed"},
                  "text": "## 结论\n已实现"}))
''')
    monkeypatch.setenv("FORGE_CLI_DSH_BIN", stub)

    orch = RunnersShellMixin()
    events = _drain_events(orch._run_shell_stream(
        "dsh", str(tmp_path), "任务", [], {}, None, edit_files=False))
    out = "".join(e for e in events if isinstance(e, str))
    assert "已实现" in out
    # 过程输出绝不进正文
    assert "正在读取文件" not in out
    assert "先确认范围" not in out
    assert "tool_call" not in out
    # 但 thinking 必须以 thought 事件流出，供前端思考面板展示
    thoughts = [e for e in events if isinstance(e, dict) and e.get("type") == "thought"]
    assert any("先确认范围" in t.get("text", "") and t.get("src") == "thinking" for t in thoughts)
    # 正文必须同时进 last_build_result（运行态，见 stage_context.RunState）
    assert "已实现" in orch.ctx.run.last_build_result


def test_end_to_end_trae_codex_jsonl_thought_and_body(tmp_path, monkeypatch):
    """trae（Codex JSONL）：reasoning → thought，agent_message → 正文，命令过程不进草稿。

    traecli 是 codex-rs fork，--json 输出标准 Codex 事件。此前用 --output-last-message
    取正文、把 stdout 过程日志伪装成 thought，拿不到模型真正的推理；切 JSONL 后两者
    各取权威来源。
    """
    stub = _write_stub(tmp_path, "traecli", r'''
import json
evs = [
  {"type":"item.completed","item":{"id":"i0","type":"reasoning","text":"先分析范围"}},
  {"type":"item.completed","item":{"id":"i1","type":"command_execution","command":"ls"}},
  {"type":"item.completed","item":{"id":"i2","type":"agent_message","text":"trae 的最终产出"}},
]
for e in evs: print(json.dumps(e, ensure_ascii=False))
''')
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", stub)

    orch = RunnersShellMixin()
    events = _drain_events(orch._run_shell_stream(
        "trae", str(tmp_path), "任务", [], {}, None, edit_files=False))
    bodies = "".join(e for e in events if isinstance(e, str))
    thoughts = [e for e in events if isinstance(e, dict) and e.get("type") == "thought"]
    assert "trae 的最终产出" in bodies
    # 推理进 thought，绝不进正文；命令过程两者都不进
    assert any("先分析范围" in t.get("text", "") and t.get("src") == "thinking" for t in thoughts)
    assert "先分析范围" not in bodies
    assert "command_execution" not in bodies


def test_end_to_end_stream_json_mode_uses_normalizer(tmp_path, monkeypatch):
    """codebuddy（stream-json + 非 claude 事件形状）：归一化后正文正确落草稿。"""
    stub = _write_stub(tmp_path, "codebuddy", '''
import json
print(json.dumps({"type": "message", "role": "assistant",
                  "content": [{"type": "output_text", "text": "中间过程"}]}, ensure_ascii=False))
print(json.dumps({"type": "thinking", "text": "推理一下范围"}, ensure_ascii=False))
print(json.dumps({"type": "result", "result": "最终报告正文",
                  "usage": {"input_tokens": 100, "output_tokens": 20}}, ensure_ascii=False))
''')
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    orch = RunnersShellMixin()
    events = _drain_events(orch._run_shell_stream(
        "codebuddy", str(tmp_path), "任务", [], {}, None, edit_files=False))
    out = "".join(e for e in events if isinstance(e, str))
    # doc 阶段：正文只取最终 result，中间轮只作 thought
    assert "最终报告正文" in out
    assert "中间过程" not in out
    assert "推理一下范围" not in out
    thoughts = [e for e in events if isinstance(e, dict) and e.get("type") == "thought"]
    assert any("推理一下范围" in t.get("text", "") for t in thoughts)
    assert orch.ctx.run.last_build_result == "最终报告正文"


def test_missing_cli_fails_fast_with_install_hint(monkeypatch):
    """未安装时要在启动前给出安装/配置指引，而不是裸 FileNotFoundError。"""
    monkeypatch.delenv("FORGE_CLI_TRAE_BIN", raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr("forge.cli_executors._overrides_cache", None)

    orch = RunnersShellMixin()
    with pytest.raises(RuntimeError) as ei:
        _drain(orch._run_shell_stream(
            "trae", "/tmp", "任务", [], {}, None, edit_files=False))
    msg = str(ei.value)
    assert "未找到执行器 Trae CLI" in msg
    assert "FORGE_CLI_TRAE_BIN" in msg
    assert "executors.yaml" in msg


def test_native_shell_model_never_falls_back_to_litellm_alias():
    """forge 的模型名是 LiteLLM 别名（chat 等），传给自带账号体系的 CLI 必被拒绝。

    这条锁定「native 执行器只在自己的模型命名空间里取模型」：阶段上残留的 `chat`
    不能被顶到 --model 上。codebuddy 的默认模型是免费模型 hy4flash-free。
    """
    ex = get_executor("codebuddy")
    assert ex.native_default_model == "hy4flash-free"
    # 只有别名、没有 CLI 模型 → 用描述符默认（hy4flash-free），不是把 chat 发过去
    assert native_shell_model({"model": "chat"}, ex) == "hy4flash-free"
    # 有 CLI 模型时以它为准，别名忽略
    assert native_shell_model(
        {"model": "chat", "shell_model": "deepseek-v4-pro"}, ex) == "deepseek-v4-pro"
    # 两者都没有 → 描述符默认（codebuddy 为 hy4flash-free）
    assert native_shell_model({}, ex) == "hy4flash-free"


def test_native_shell_model_falls_back_to_executors_yaml(monkeypatch):
    """页面上没选时，用 executors.yaml 的机器级配置兜底（优先于描述符默认）。"""
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"codebuddy": {"model": "hy3"}})
    ex = get_executor("codebuddy")
    assert ex.default_model == "hy3"
    assert native_shell_model({}, ex) == "hy3"
    assert native_shell_model({"shell_model": "hy4std"}, ex) == "hy4std"
    # 显式写空串 = 清除默认（回到 CLI 自身默认模型），而不是回落到 hy4flash-free
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"codebuddy": {"model": ""}})
    assert get_executor("codebuddy").default_model == ""
    assert native_shell_model({}, get_executor("codebuddy")) == ""


def test_native_executor_default_model_without_config():
    # codebuddy 默认免费模型 hy4flash-free；trae/dsh 留空（用 CLI 默认模型）
    assert get_executor("codebuddy").default_model == "hy4flash-free"
    for cid in ("trae", "dsh"):
        assert get_executor(cid).default_model == ""


# ===========================================================================
# 7. 节点心跳能力上报（必须与 is_installed() 同源）
# ===========================================================================

@pytest.mark.asyncio
async def test_node_capabilities_use_bin_override_not_only_path(monkeypatch, tmp_path):
    """节点自报能力必须读 executors.yaml 的 bin 覆盖。

    只扫 PATH 裸名会把装在 nvm 等非 PATH 位置的 codebuddy / dsh 误报成未安装，
    控制面按节点展示时就得到一份错清单。
    """
    from forge_agent.client import AgentClient

    fake = tmp_path / "codebuddy"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"codebuddy": {"bin": str(fake)}})
    monkeypatch.setattr("shutil.which", lambda name: None)

    client = AgentClient("http://127.0.0.1:1", "t", "node_test")
    try:
        caps = client.capabilities({"repo": "/tmp/repo"})
    finally:
        await client.aclose()
    assert "codebuddy" in caps["cli"]
    assert "dsh" not in caps["cli"]
    assert caps["repo_ids"] == ["repo"]


@pytest.mark.asyncio
async def test_node_capabilities_fall_back_to_path_without_registry(monkeypatch):
    """节点独立部署、拿不到 forge 包时降级到裸名探测，但不能让心跳失败。"""
    import builtins
    from forge_agent.client import AgentClient

    real_import = builtins.__import__

    def _no_registry(name, *args, **kwargs):
        if name == "forge.cli_executors":
            raise ImportError("no registry")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_registry)
    monkeypatch.setattr("shutil.which",
                        lambda name: "/usr/bin/claude" if name == "claude" else None)

    client = AgentClient("http://127.0.0.1:1", "t", "node_test")
    try:
        caps = client.capabilities({})
    finally:
        await client.aclose()
    assert caps["cli"] == ["claude"]


# ===========================================================================
# 8. 执行器清单按节点查询（分离部署下 installed 不能以控制面机器为准）
# ===========================================================================

@pytest.fixture
def executors_api(monkeypatch):
    import forge.api.executors as api_mod

    monkeypatch.setattr(api_mod, "describe_all", lambda: [
        {"id": "claude", "installed": True, "executable": "/srv/bin/claude"},
        {"id": "codebuddy", "installed": True, "executable": "/srv/bin/codebuddy"},
        {"id": "dsh", "installed": True, "executable": "/srv/bin/dsh"},
    ])
    return api_mod


@pytest.mark.asyncio
async def test_executors_api_node_id_uses_node_capabilities(executors_api, monkeypatch):
    class FakeDB:
        async def get_agent_node(self, node_id):
            return {"node_id": node_id, "capabilities": {"cli": ["codebuddy"]}}

    monkeypatch.setattr(executors_api, "db", FakeDB())
    out = await executors_api.api_executors(node_id="node1")
    by_id = {e["id"]: e for e in out["executors"]}
    assert by_id["codebuddy"]["installed"] is True
    assert by_id["claude"]["installed"] is False
    assert by_id["dsh"]["installed"] is False
    # 节点本机路径不下发控制面
    assert all(e["executable"] is None for e in out["executors"])
    assert out["capability_source"] == "node:node1"
    assert out["capabilities_reported"] is True


@pytest.mark.asyncio
async def test_executors_api_unreported_node_keeps_server_probe(executors_api, monkeypatch):
    """节点还没心跳：不能把「没数据」伪装成「该节点一个 CLI 都没有」。"""
    class FakeDB:
        async def get_agent_node(self, node_id):
            return {"node_id": node_id, "capabilities": {}}

    monkeypatch.setattr(executors_api, "db", FakeDB())
    out = await executors_api.api_executors(node_id="node1")
    assert out["capability_source"] == "server"
    assert out["capabilities_reported"] is False
    assert all(e["installed"] is True for e in out["executors"])


@pytest.mark.asyncio
async def test_executors_api_unknown_node_returns_404(executors_api, monkeypatch):
    from fastapi import HTTPException

    class FakeDB:
        async def get_agent_node(self, node_id):
            return None

    monkeypatch.setattr(executors_api, "db", FakeDB())
    with pytest.raises(HTTPException) as exc:
        await executors_api.api_executors(node_id="missing")
    assert exc.value.status_code == 404
    assert "missing" in str(exc.value.detail)
