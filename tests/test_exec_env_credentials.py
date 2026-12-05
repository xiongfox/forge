"""执行器环境的两层边界：白名单（正向）+ 凭据名单（负向）。

为什么要有负向那一层：白名单是「列出允许」，它的失效模式是**有人为了排查临时加一个键**，
加完忘了删——那一加就把它透传给所有执行器，包括不该看见它的那个。正向白名单挡不住这个，
因为它挡的是「没列出来的」，挡不住「被列进来的」。
"""

import pytest

from forge.runners.common import (
    CLI_ALLOWED_ENV,
    _build_cli_env,
    _inherited_env,
    looks_like_credential,
)


@pytest.mark.parametrize("name", [
    "ANTHROPIC_API_KEY",
    "CODEBUDDY_API_KEY",
    "OPENAI_APIKEY",
    "GITHUB_TOKEN",
    "DB_PASSWORD",
    "MY_SECRET",
    "AWS_ACCESS_KEY_ID",
    "AZURE_CLIENT_SECRET",
    "FORGE_PROXY_MASTER_KEY",
])
def test_credential_names_detected(name):
    assert looks_like_credential(name) is True


@pytest.mark.parametrize("name", [
    "PATH", "HOME", "TMPDIR", "LANG", "NO_PROXY",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
    # 输出上限不是凭据：正则要求 TOKEN 前后是下划线边界，TOKENS 不该命中
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
])
def test_plain_names_not_flagged(name):
    assert looks_like_credential(name) is False


def test_credential_not_inherited_even_if_whitelisted(monkeypatch):
    """白名单被人加了凭据键 → 负向名单仍然拦住。"""
    monkeypatch.setattr("forge.runners.common.CLI_ALLOWED_ENV",
                        tuple(CLI_ALLOWED_ENV) + ("FAKE_API_KEY",))
    monkeypatch.setenv("FAKE_API_KEY", "sk-leak")
    assert "FAKE_API_KEY" not in _inherited_env()


def test_plain_whitelisted_var_inherited(monkeypatch):
    monkeypatch.setenv("TMPDIR", "/tmp/forge-test")
    assert _inherited_env().get("TMPDIR") == "/tmp/forge-test"


def test_explicit_injection_survives_negative_list(monkeypatch):
    """负向名单只作用于「继承」，不能把 forge 自己注入的凭据也删掉。

    ANTHROPIC_API_KEY / AUTH_TOKEN 名字命中凭据正则，但它们是 `_build_cli_env`
    在继承之后显式设置的——过滤必须发生在注入之前，否则 claude 直接起不来。
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "user-real-key")
    env = _build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat",
                         "placeholder-key", "sonnet", 6000)
    # 用户 shell 里的真 key 不该被继承
    assert env["ANTHROPIC_API_KEY"] != "user-real-key"
    # 我们自己的占位 key 必须还在
    assert env["ANTHROPIC_API_KEY"] == "placeholder-key"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "placeholder-key"
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
