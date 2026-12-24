"""执行器「内建模型清单」探测 + native 侧模型指定测试。

这套测试要防的回归都很具体：

  1. 清单来源解析错——codebuddy 的 help 里同时有 `--model` / `--fallback-model` /
     `--text-to-image-model`，宽泛匹配会把说明文字塞进下拉；
  2. 缓存失效导致每次开卡片都 fork 一次 CLI（`--help` 约 0.3~1s，弹窗会明显卡）；
  3. **native 执行器仍然不传 --model**——这是改造前的真实状态：就算用户在页面上
     选了模型，`_run_shell_stream` 也没把它拼进命令，属于「选了不生效」的假入口。
"""

import asyncio
import json
import stat

import pytest

from forge.executor_models import (
    _codebuddy_custom_models,
    _dedupe_keep_order,
    _parse_account_models,
    _parse_help_models,
    invalidate_cache,
    list_executor_models,
)
from forge.runners.runners_shell import RunnersShellMixin


def _write_stub(tmp_path, name: str, body: str) -> str:
    p = tmp_path / name
    p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    """模块级缓存会跨用例串味（同一 id 第二次直接命中旧结果）。

    同时隔离本机 executors.yaml：本文件测 native 探测 / 模型下发语义，必须显式关掉
    use_gateway（默认已反转成 true），否则 trae/codebuddy 判成网关模式、要求
    claude_cli 后端而误失败。网关行为由 test_executor_gateway.py 专测。
    """
    invalidate_cache()
    monkeypatch.setattr(
        "forge.cli_executors._load_overrides",
        lambda: {"codebuddy": {"use_gateway": False},
                 "trae": {"use_gateway": False},
                 "dsh": {"use_gateway": False}},
    )
    yield
    invalidate_cache()


# 与 `codebuddy --help` 实测输出同形状：只有 --model 那一行带 Currently supported，
# --fallback-model / --text-to-image-model 各有自己的说明，不能被误收。
_HELP_LIKE = """Usage: codebuddy|cbc [options] [command] [prompt]

Options:
  --model <model>          Model for the current session. Please provide the model ID. Currently supported: (fast-model, deep-model, custom-local:chat)
  --fallback-model <model> Model to switch to automatically when the default model is overloaded
  --text-to-image-model <model>  Model for text-to-image generation
"""


# ===========================================================================
# 1. help 文本解析
# ===========================================================================

def test_parse_help_models_reads_only_currently_supported_segment():
    got = _parse_help_models(_HELP_LIKE)
    assert got == ["fast-model", "deep-model", "custom-local:chat"]
    # 相邻参数的说明文字不得混入
    assert all("Model to" not in m for m in got)


def test_parse_help_models_handles_wrapped_text():
    """终端窄时 help 会折行，清单可能跨行出现。"""
    text = "  --model <m>  Currently supported: (\n  fast-model,\n  hy3-x,\n  custom-local:custom/chat\n  )\n"
    assert _parse_help_models(text) == ["fast-model", "hy3-x", "custom-local:custom/chat"]


def test_parse_help_models_returns_empty_without_segment():
    assert _parse_help_models("Options:\n  --model <m>  Use the model\n") == []


def test_parse_account_models_reads_sentinel_bullet_list():
    """哨兵报错里的账号清单是权威可跑集合（刻意不回落到 --help 的括号候选）。"""
    text = (
        "400 model [__probe__] service info not found (req-1)\n"
        "Currently supported models for your account:\n"
        "  - hy4std\n"
        "  - hy4flash-free\n"
        "  - custom-local:custom/chat\n"
        "Please use --model <model_id> to specify a valid model.\n"
    )
    assert _parse_account_models(text) == [
        "hy4std", "hy4flash-free", "custom-local:custom/chat",
    ]
    # help 的括号候选不是账号清单，不得混淆
    assert _parse_account_models(_HELP_LIKE) == []


def test_codebuddy_custom_models_accepts_object_and_list_shapes(monkeypatch, tmp_path):
    """真实 models.json 是 {"models": [...]}（历史上出现过裸数组），两种都要认。"""
    home = tmp_path / "home"
    cb = home / ".codebuddy"
    cb.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    cb.joinpath("models.json").write_text(json.dumps({
        "models": [
            {"id": "custom/chat", "name": "chat · 局域网"},
            {"id": "custom/other"},
            {"name": "缺 id 的脏项"},
        ],
    }), encoding="utf-8")
    got = _codebuddy_custom_models()
    assert got == [
        {"id": "custom-local:custom/chat", "label": "chat · 局域网", "source": "custom"},
        {"id": "custom-local:custom/other", "label": "custom-local:custom/other", "source": "custom"},
    ]
    # 裸数组形态向后兼容
    cb.joinpath("models.json").write_text(
        json.dumps([{"id": "custom/chat", "name": "chat · 局域网"}]), encoding="utf-8")
    assert _codebuddy_custom_models()[0]["label"] == "chat · 局域网"


def test_dedupe_keeps_first_occurrence_order():
    items = [
        {"id": "custom-local:chat", "label": "chat · 局域网"},
        {"id": "fast-model", "label": "fast-model"},
        {"id": "custom-local:chat", "label": "重复项"},
    ]
    got = _dedupe_keep_order(items)
    assert [m["id"] for m in got] == ["custom-local:chat", "fast-model"]
    assert got[0]["label"] == "chat · 局域网"


# ===========================================================================
# 2. 各执行器的「能不能选模型」
# ===========================================================================

def test_dsh_declares_no_model_selection(monkeypatch, tmp_path):
    """dsh headless 没有模型参数：必须如实标 False，否则前端给了下拉也白选。"""
    # 用 stub 假装已安装，才能验证到「能力边界」这一层——否则先被「未安装」拦掉，
    # 测不出「无模型参数不该被当成探测失败」这个关键语义。
    stub = _write_stub(tmp_path, "dsh", 'print("done")\n')
    monkeypatch.setenv("FORGE_CLI_DSH_BIN", stub)

    r = asyncio.run(list_executor_models("dsh"))
    assert r["installed"] is True
    assert r["supports_model_selection"] is False
    assert r["model_flag"] == ""
    assert r["models"] == []
    # 这是已知能力边界，不该被当成 error 弹告警
    assert r["error"] == ""
    assert "profile" in r["hint"]


def test_claude_models_come_from_proxy_not_cli():
    r = asyncio.run(list_executor_models("claude"))
    assert r["source"] == "proxy"
    assert r["models"] == []
    assert "LiteLLM" in r["hint"]


def test_trae_uses_dash_m_flag():
    r = asyncio.run(list_executor_models("trae"))
    assert r["supports_model_selection"] is True
    assert r["model_flag"] == "-m"


def test_uninstalled_executor_reports_reason(monkeypatch, tmp_path):
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", str(tmp_path / "definitely-not-here"))
    # 显式指定的路径被信任（可能是待安装位置），此时不算未安装，但探测会失败；
    # 这里改为清掉覆盖、让 which 找不到，验证 error 文案。
    monkeypatch.delenv("FORGE_CLI_TRAE_BIN", raising=False)
    from forge.cli_executors import get_executor
    ex = get_executor("trae")
    if ex.resolve_executable():
        pytest.skip("本机确实装了 trae，跳过未安装路径")
    r = asyncio.run(list_executor_models("trae"))
    assert r["installed"] is False
    assert "未安装" in r["error"]


# ===========================================================================
# 3. 真实子进程：清单探测 + 缓存
# ===========================================================================

def test_codebuddy_probe_parses_help_and_merges_custom_models(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".codebuddy").mkdir(parents=True)
    (home / ".codebuddy" / "models.json").write_text(json.dumps([
        {"id": "custom/chat", "name": "chat · 局域网"},
    ]), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    stub = _write_stub(tmp_path, "codebuddy", f"print({_HELP_LIKE!r})\n")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    r = asyncio.run(list_executor_models("codebuddy"))
    ids = [m["id"] for m in r["models"]]
    assert r["source"] == "help"
    # models.json 的 id 以 custom-local: 前缀进清单，并保留中文展示名
    assert "custom-local:custom/chat" in ids
    assert r["models"][ids.index("custom-local:custom/chat")]["label"] == "chat · 局域网"
    assert "fast-model" in ids


def test_codebuddy_probe_includes_default_model_missing_from_help(monkeypatch, tmp_path):
    """账号可用模型与 help 清单不一致时，默认模型仍要出现在下拉里。

    2026-12-17 实测：help 列 hy4-preview，账号侧却只支持 hy4flash-free；如果探测
    只返回 help 候选，用户选过别的模型后就再也选不回默认，只能清空选择。
    """
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    stub = _write_stub(tmp_path, "codebuddy", f"print({_HELP_LIKE!r})\n")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    r = asyncio.run(list_executor_models("codebuddy"))
    ids = [m["id"] for m in r["models"]]
    assert "hy4flash-free" in ids
    assert r["models"][ids.index("hy4flash-free")]["source"] == "default"
    assert ids.index("hy4flash-free") < ids.index("fast-model")
    assert "账号实际可用模型" in r["hint"]


def test_codebuddy_probe_prefers_account_models_when_logged_in(monkeypatch, tmp_path):
    """已登录时优先取账号实际可用模型（source=account），不被过期 --help 候选污染。"""
    home = tmp_path / "home"
    (home / ".codebuddy").mkdir(parents=True)
    (home / ".codebuddy" / "models.json").write_text(json.dumps({
        "models": [{"id": "custom/chat", "name": "chat · 局域网"}],
    }), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    sentinel = (
        "400 model [__probe__] service info not found (req-1)\n"
        "Currently supported models for your account:\n"
        "  - hy4std\n"
        "  - hy4flash-free\n"
        "  - custom-local:custom/chat\n"
    )
    calls = tmp_path / "calls.txt"
    body = (
        "import sys, pathlib\n"
        f"p = pathlib.Path({str(calls)!r})\n"
        "with p.open('a') as f: f.write(('help' if '--help' in sys.argv else 'sentinel') + '\\n')\n"
        "if '--help' in sys.argv:\n"
        f"    print({_HELP_LIKE!r})\n"
        "else:\n"
        f"    sys.stderr.write({sentinel!r})\n"
    )
    stub = _write_stub(tmp_path, "codebuddy", body)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    r = asyncio.run(list_executor_models("codebuddy"))
    assert r["source"] == "account"
    assert r["auth"]["logged_in"] is True
    assert r["auth"]["account_models"] == ["hy4std", "hy4flash-free", "custom-local:custom/chat"]
    ids = [m["id"] for m in r["models"]]
    # 账号清单在，help 里的旧候选（fast-model）不得混入
    assert "fast-model" not in ids
    assert {"hy4std", "hy4flash-free"} <= set(ids)
    # 自定义模型带中文展示名，且与账号清单里的同名项去重
    assert ids.count("custom-local:custom/chat") == 1
    assert r["models"][ids.index("custom-local:custom/chat")]["label"] == "chat · 局域网"
    # 账号清单已覆盖默认模型：默认项不重复插入
    assert ids.count("hy4flash-free") == 1
    # 已登录时不跑 --help（省一次 fork）
    assert calls.read_text().splitlines().count("help") == 0


def test_codebuddy_probe_falls_back_to_help_when_not_logged_in(monkeypatch, tmp_path):
    """未登录时仍展示 --help 候选，且来源如实标 help。"""
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    not_logged = "Authentication required. Please use /login command to sign in"
    body = (
        "import sys\n"
        "if '--help' in sys.argv:\n"
        f"    print({_HELP_LIKE!r})\n"
        "else:\n"
        f"    sys.stderr.write({not_logged!r})\n"
    )
    stub = _write_stub(tmp_path, "codebuddy", body)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    r = asyncio.run(list_executor_models("codebuddy"))
    assert r["auth"]["logged_in"] is False
    assert r["source"] == "help"
    ids = [m["id"] for m in r["models"]]
    assert "fast-model" in ids and "hy4flash-free" in ids


def test_probe_is_cached_until_refresh(monkeypatch, tmp_path):
    """缓存必须真的省掉 fork：否则每次打开阶段卡片都跑一次 --help。

    只计 `--help`（模型清单探测）调用次数：登录态探测是独立缓存（只缓存正向结果），
    不能和清单缓存混在一起断言。
    """
    counter = tmp_path / "calls.txt"
    stub = _write_stub(
        tmp_path, "codebuddy",
        "import sys, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "with p.open('a') as f:\n"
        "    f.write('h\\n' if '--help' in sys.argv else 'p\\n')\n"
        f"print({_HELP_LIKE!r})\n",
    )
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))

    def _help_calls() -> int:
        return counter.read_text().splitlines().count("h")

    asyncio.run(list_executor_models("codebuddy"))
    asyncio.run(list_executor_models("codebuddy"))
    assert _help_calls() == 1               # 第二次命中缓存，没有再 fork --help

    asyncio.run(list_executor_models("codebuddy", refresh=True))
    assert _help_calls() == 2               # refresh 强制重探


def test_trae_probe_reads_models_json(monkeypatch, tmp_path):
    payload = [{"id": "claude-sonnet-4", "name": "Sonnet 4"}, {"id": "gpt-5"}]
    # traecli 有的版本会先打一行 WARNING 再输出 JSON，探测端要能跳过前缀
    stub = _write_stub(
        tmp_path, "traecli",
        "import sys\nprint('WARNING: something', file=sys.stderr)\n"
        f"print({json.dumps(payload)!r})\n",
    )
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", stub)

    r = asyncio.run(list_executor_models("trae"))
    assert [m["id"] for m in r["models"]] == ["claude-sonnet-4", "gpt-5"]
    assert r["models"][0]["label"] == "Sonnet 4"
    assert r["error"] == ""


def test_trae_empty_list_points_at_login(monkeypatch, tmp_path):
    stub = _write_stub(tmp_path, "traecli", "print('[]')\n")
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", stub)

    r = asyncio.run(list_executor_models("trae"))
    assert r["models"] == []
    assert "登录" in r["hint"]


# ===========================================================================
# 4. native 执行器真的把 --model 拼进命令
# ===========================================================================

def _capture_argv(tmp_path, name: str) -> str:
    """stub 把收到的 argv 落盘，避免和 stream-json 正文混在一起。"""
    out = tmp_path / "argv.json"
    body = (
        "import sys, json, pathlib\n"
        f"pathlib.Path({str(out)!r}).write_text(json.dumps(sys.argv[1:], ensure_ascii=False))\n"
        'print(json.dumps({"type": "result", "result": "ok"}))\n'
    )
    _write_stub(tmp_path, name, body)
    return str(out)


def _drain(coro) -> str:
    async def _run():
        buf = ""
        async for chunk in coro:
            if isinstance(chunk, str):
                buf += chunk
        return buf
    return asyncio.run(_run())


def test_native_executor_passes_selected_model(monkeypatch, tmp_path):
    """核心回归：页面上选了 codebuddy 的 deepseek-v4-pro，命令里必须出现 --model。"""
    argv_file = _capture_argv(tmp_path, "codebuddy")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", str(tmp_path / "codebuddy"))

    _drain(RunnersShellMixin()._run_shell_stream(
        "codebuddy", str(tmp_path), "任务", [], {}, "deepseek-v4-pro", edit_files=False))

    argv = json.loads(open(argv_file, encoding="utf-8").read())
    assert "--model" in argv
    assert argv[argv.index("--model") + 1] == "deepseek-v4-pro"


def test_native_executor_uses_default_model_when_empty(monkeypatch, tmp_path):
    """没选模型时用描述符默认模型（codebuddy 免费模型 hy4flash-free），仍显式传 --model。"""
    argv_file = _capture_argv(tmp_path, "codebuddy")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", str(tmp_path / "codebuddy"))

    _drain(RunnersShellMixin()._run_shell_stream(
        "codebuddy", str(tmp_path), "任务", [], {}, "", edit_files=False))

    argv = json.loads(open(argv_file, encoding="utf-8").read())
    assert argv[argv.index("--model") + 1] == "hy4flash-free"


def test_native_executor_omits_model_when_empty_and_no_default(monkeypatch, tmp_path):
    """没有描述符默认模型的执行器（trae）：留空 = 用 CLI 自身默认模型，不追加 -m。"""
    argv_file = _capture_argv(tmp_path, "traecli")
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", str(tmp_path / "traecli"))

    _drain(RunnersShellMixin()._run_shell_stream(
        "trae", str(tmp_path), "任务", [], {}, "", edit_files=False))

    argv = json.loads(open(argv_file, encoding="utf-8").read())
    assert "-m" not in argv
    assert "--model" not in argv


def test_trae_model_uses_dash_m(monkeypatch, tmp_path):
    """trae 的模型开关是 -m（不是 --model），且必须落在 exec 子命令之后。"""
    argv_file = _capture_argv(tmp_path, "traecli")
    monkeypatch.setenv("FORGE_CLI_TRAE_BIN", str(tmp_path / "traecli"))

    _drain(RunnersShellMixin()._run_shell_stream(
        "trae", str(tmp_path), "任务", [], {}, "claude-sonnet-4", edit_files=False))

    argv = json.loads(open(argv_file, encoding="utf-8").read())
    assert argv[0] == "exec"
    assert "-m" in argv
    assert argv[argv.index("-m") + 1] == "claude-sonnet-4"
    # 提示词是位置参数，必须在最后
    assert argv[-1] == "任务"
