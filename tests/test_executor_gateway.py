"""执行器接入 forge LiteLLM 代理（`use_gateway`）的测试。

这是「CLI 执行器能否沿用 forge 既有 LLM 配置」的关键开关，防两类回归：

  1. 开关打开却没注入端点变量 → CLI 仍连自己账号，`providers.yaml` 的模型名被当未知模型；
  2. 开关关闭却被注入 → 把用户已登录的 CLI 顶成鉴权失败（改造前刻意不注入就是这个原因）。
"""

import pytest

from forge.cli_executors import get_executor, uses_gateway
from forge.executor_models import list_executor_models
from forge.runners.common import _build_cli_env


@pytest.fixture
def gateway_on(monkeypatch):
    """模拟 executors.yaml 里给 codebuddy 开了 use_gateway。"""
    monkeypatch.setattr(
        "forge.cli_executors._load_overrides",
        lambda: {"codebuddy": {"use_gateway": True}},
    )


@pytest.fixture
def gateway_off(monkeypatch):
    """模拟「显式 use_gateway: false」——默认值已反转成 true，关闭必须显式写。"""
    monkeypatch.setattr(
        "forge.cli_executors._load_overrides",
        lambda: {"codebuddy": {"use_gateway": False},
                 "trae": {"use_gateway": False},
                 "dsh": {"use_gateway": False}},
    )


@pytest.fixture
def gateway_unset(monkeypatch):
    """完全不写 use_gateway（新机器 / 全新配置）——默认应走网关。"""
    monkeypatch.setattr("forge.cli_executors._load_overrides", lambda: {})


# ===========================================================================
# 1. 能力与开关判定
# ===========================================================================

def test_gateway_is_default_when_unset(gateway_unset):
    """不写 use_gateway 时取执行器默认：trae / dsh 走网关，codebuddy 走 native。

    codebuddy 的免费模型 hy4flash-free 只在 CLI 自身账号/端点下可用（网关的
    providers.yaml 模型清单没有它），所以它默认不进网关。
    """
    assert uses_gateway(get_executor("codebuddy")) is False
    for cli in ("trae", "dsh"):
        assert uses_gateway(get_executor(cli)) is True, f"{cli} 默认应走网关"


def test_codebuddy_defaults_to_free_model_native(gateway_unset):
    """选择 codebuddy 执行器：默认 native + 免费模型 hy4flash-free。"""
    ex = get_executor("codebuddy")
    assert ex.gateway_enabled() is False
    assert ex.default_model == "hy4flash-free"


def test_gateway_false_string_and_booleans_close(gateway_unset, monkeypatch):
    """显式 false / 0 / no / off（字符串或布尔）都能关；未知值按默认开。"""
    for val in (False, "false", "0", "no", "off"):
        monkeypatch.setattr("forge.cli_executors._load_overrides",
                            lambda v=val: {"codebuddy": {"use_gateway": v}})
        assert get_executor("codebuddy").gateway_enabled() is False, val
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"codebuddy": {"use_gateway": "true"}})
    assert get_executor("codebuddy").gateway_enabled() is True


def test_only_claude_always_uses_gateway_with_explicit_off(gateway_off):
    """显式关闭后 codebuddy / trae / dsh 退出网关；claude 无选择，恒走代理。"""
    assert uses_gateway(get_executor("claude")) is True
    for cli in ("codebuddy", "trae", "dsh"):
        assert uses_gateway(get_executor(cli)) is False


def test_codebuddy_has_gateway_env_mapping():
    """codebuddy 的三个变量来自官方文档（明确「无需改 models.json」）。"""
    gw = get_executor("codebuddy").gateway_env
    assert gw == {
        "base_url": "CODEBUDDY_BASE_URL",
        "api_key": "CODEBUDDY_API_KEY",
        "model": "CODEBUDDY_MODEL",
        # lite 场景单独一个变量，漏注入会让子任务绕过代理
        "small_model": "CODEBUDDY_SMALL_FAST_MODEL",
    }
    assert get_executor("codebuddy").supports_gateway is True


def test_trae_dsh_gateway_support_via_non_env_channels():
    """trae / dsh 虽无环境变量端点入口，但通过 -c 参数 / profile patch 支持网关。

    早期实现只认环境变量，把它们判成「不支持网关」；新实现扩展了两条进程级注入通道，
    不改各自全局配置即可走 LiteLLM。注入形态由 gateway_inject 表达。
    """
    trae = get_executor("trae")
    assert trae.supports_gateway is True
    assert trae.gateway_inject == "config-args"
    dsh = get_executor("dsh")
    assert dsh.supports_gateway is True
    assert dsh.gateway_inject == "profile-patch"


def test_use_gateway_accepts_string_truthy(monkeypatch):
    """YAML 里手写 `use_gateway: "true"` 也要生效（不是只有布尔字面量才认）。"""
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"codebuddy": {"use_gateway": "yes"}})
    assert get_executor("codebuddy").gateway_enabled() is True


# ===========================================================================
# 2. 环境注入
# ===========================================================================

def test_gateway_enabled_injects_endpoint_vars(gateway_on):
    env = _build_cli_env(
        "codebuddy", "http://127.0.0.1:4000", "chat", "chat", "sk-local")
    assert env["CODEBUDDY_BASE_URL"] == "http://127.0.0.1:4000"
    assert env["CODEBUDDY_API_KEY"] == "sk-local"
    # 模型名必须是 forge 的别名（providers.yaml 那套），CLI 才能经代理路由到本地模型
    assert env["CODEBUDDY_MODEL"] == "chat"
    # 轻量场景也要一起切走，否则一部分请求仍打官方网关
    assert env["CODEBUDDY_SMALL_FAST_MODEL"] == "chat"
    # 不能误注入 claude 的变量（两套协议不同，混注会让 CLI 走错通道）
    assert "ANTHROPIC_BASE_URL" not in env


def test_gateway_disabled_injects_nothing(gateway_off):
    """显式关闭后：不覆盖已登录 CLI 的后端地址（逃生口仍然有效）。"""
    env = _build_cli_env(
        "codebuddy", "http://127.0.0.1:4000", "chat", "chat", "sk-local")
    assert "CODEBUDDY_BASE_URL" not in env
    assert "CODEBUDDY_API_KEY" not in env


def test_native_cli_without_gateway_ability_stays_injected(gateway_off, monkeypatch):
    """trae 即使被写进 use_gateway 也不该注入——它没有对应的环境变量入口。"""
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"trae": {"use_gateway": True}})
    env = _build_cli_env("trae", "http://127.0.0.1:4000", "chat", "chat", "k")
    assert not any(k.startswith(("CODEBUDDY_", "ANTHROPIC_")) for k in env)


def test_claude_env_unchanged(gateway_off):
    """改造不能动 claude 的既有注入（它已稳定运行，模型双轨制靠 DEFAULT_* 映射）。"""
    env = _build_cli_env(
        "claude", "http://127.0.0.1:4000", "chat", "chat", "k",
        norm_model="sonnet")
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
    assert env["ANTHROPIC_MODEL"] == "sonnet"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "chat"


# ===========================================================================
# 3. 模型清单来源随开关切换
# ===========================================================================

def test_model_list_switches_source_when_gateway_on(gateway_on):
    """开了网关就不该再展示 CLI 内建模型——那些 ID 代理上根本不存在。"""
    import asyncio
    r = asyncio.run(list_executor_models("codebuddy"))
    assert r["source"] == "proxy"
    assert r["models"] == []
    assert "providers.yaml" in r["hint"]


def test_model_list_uses_cli_probe_when_gateway_off(gateway_off, monkeypatch, tmp_path):
    import asyncio
    import stat
    p = tmp_path / "codebuddy"
    p.write_text(
        "#!/usr/bin/env python3\n"
        "print('  --model <m>  Currently supported: (fast-model, hy3)')\n",
        encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", str(p))
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))

    from forge.executor_models import invalidate_cache
    invalidate_cache()
    r = asyncio.run(list_executor_models("codebuddy"))
    assert r["source"] == "help"
    # 默认模型不在 help 候选里也必须可见（真实账号里 hy4-preview 被拒、hy4flash-free 可用）
    assert [m["id"] for m in r["models"]] == ["hy4flash-free", "fast-model", "hy3"]


# ===========================================================================
# 4. 走网关时模型只经环境变量下发（不能同时传 --model）
# ===========================================================================

def test_gateway_model_goes_via_env_not_argv(gateway_on, monkeypatch, tmp_path):
    """codebuddy 的 --model 有内建模型白名单校验，喂 LiteLLM 别名会被客户端拒绝。

    gateway 模式下模型必须只走 CODEBUDDY_MODEL，argv 里不能再出现 --model，
    否则请求根本发不到代理（CliError: unrecognized model）。
    """
    import asyncio
    import json
    import stat
    from forge.runners.runners_shell import RunnersShellMixin

    argv_file = tmp_path / "argv.json"
    stub = tmp_path / "codebuddy"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, json, pathlib\n"
        f"pathlib.Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        'print(json.dumps({"type": "result", "result": "ok"}))\n',
        encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", str(stub))

    provider = {"type": "claude_cli", "base_url": "http://127.0.0.1:4000",
                "default_model": "chat", "api_key": "k"}

    async def _run():
        async for _ in RunnersShellMixin()._run_shell_stream(
                "codebuddy", str(tmp_path), "任务", [], provider, "chat",
                edit_files=False):
            pass

    asyncio.run(_run())

    argv = json.loads(argv_file.read_text(encoding="utf-8"))
    assert "--model" not in argv, f"gateway 模式不该传 --model：{argv}"
    assert "-p" in argv


# ===========================================================================
# 5. trae（Codex 系）经 -c 参数接入 LiteLLM
# ===========================================================================

def test_trae_gateway_injects_provider_via_config_args():
    """trae 走网关时用 -c 覆盖出自定义 provider 指向 LiteLLM，模型用 -c model 下发。

    密钥走环境变量 env_key（不进 argv）；native 的 -m 不再出现，避免两套模型名打架。
    """
    ex = get_executor("trae")
    argv = ex.build_argv(
        "traecli", "任务", gateway_ctx={
            "base": "http://127.0.0.1:4000", "model": "chat",
            "api_key_var": "FORGE_TRAE_GATEWAY_KEY",
        })
    provider_arg = next(a for a in argv if a.startswith("model_providers.forge="))
    assert 'base_url="http://127.0.0.1:4000/v1"' in provider_arg
    assert 'env_key="FORGE_TRAE_GATEWAY_KEY"' in provider_arg
    assert "model_provider=forge" in argv
    assert "model=chat" in argv
    assert "-m" not in argv, f"网关模式不该再用 -m 传内建模型：{argv}"
    assert argv[-1] == "任务"                 # 位置参数提示词仍在最后


def test_trae_gateway_env_injects_only_key(monkeypatch):
    """trae 网关通道只注入 api_key 环境变量；base_url 走 -c，不重复注入。"""
    monkeypatch.setattr("forge.cli_executors._load_overrides",
                        lambda: {"trae": {"use_gateway": True}})
    env = _build_cli_env("trae", "http://127.0.0.1:4000", "chat", "chat", "sk-llm")
    assert env["FORGE_TRAE_GATEWAY_KEY"] == "sk-llm"
    assert "OPENAI_BASE_URL" not in env
    assert "CODEBUDDY_BASE_URL" not in env


# ===========================================================================
# 6. dsh 经 profile patch 接入 LiteLLM
# ===========================================================================

def test_dsh_gateway_patch_points_to_litellm():
    """dsh 的 patch 覆盖 provider + agent-default-model，指向本地代理的模型别名。"""
    from forge.cli_executors import build_dsh_gateway_patch
    patch = build_dsh_gateway_patch("http://127.0.0.1:4000", "chat", "FORGE_DSH_GATEWAY_KEY")
    assert "- id: llm-pi-ai" in patch
    assert "api: openai-completions" in patch
    assert 'baseURL: "http://127.0.0.1:4000/v1"' in patch
    assert "apiKeyEnv: FORGE_DSH_GATEWAY_KEY" in patch
    assert "- id: agent-default-model" in patch
    assert "provider: forge" in patch
    assert 'model: "chat"' in patch
    # 密钥绝不写进落盘 patch（只放环境变量名）
    assert "sk-" not in patch


def test_dsh_gateway_argv_uses_patch_not_model_flag():
    """dsh headless 没有 --model；网关模式用 --patch 指向临时 patch 文件。"""
    ex = get_executor("dsh")
    argv = ex.build_argv(
        "dsh", "任务", gateway_ctx={
            "base": "http://127.0.0.1:4000", "model": "chat",
            "api_key_var": "FORGE_DSH_GATEWAY_KEY", "patch_path": "/tmp/forge_patch.yml",
        })
    assert argv[:2] == ["dsh", "--profile"]
    assert "--patch" in argv
    assert "/tmp/forge_patch.yml" in argv
    assert "--model" not in argv
    assert argv[-1] == "任务"


def test_trae_dsh_model_list_switches_to_proxy_when_gateway_on(monkeypatch):
    """开了网关，trae/dsh 的模型清单也回到 providers.yaml（不再探测 CLI 内建模型）。"""
    import asyncio
    monkeypatch.setattr(
        "forge.cli_executors._load_overrides",
        lambda: {"trae": {"use_gateway": True}, "dsh": {"use_gateway": True}},
    )
    for cli in ("trae", "dsh"):
        r = asyncio.run(list_executor_models(cli))
        assert r["source"] == "proxy", f"{cli} 网关模式模型来源应为 proxy"
        assert r["models"] == []
