"""LLM 配置页的「窗口大小 / 输出上限」可配置性。

此前 context_limit / max_tokens 只能手改 providers.yaml，页面上看不到也改不了——
排查「窗口有限」时才发现生效值还是旧模型回落期留下的 32768，而真实后端能收 135k tokens。
这里守住整条读写链路：列表可见、保存写裸整数、清零删字段、新增可带预算。
"""
import pytest

from forge.llm_client import LLMClient

MINIMAL = """\
default_provider: demo
providers:
  demo:
    label: "Demo"
    category: lan
    type: openai
    provider_url: "http://127.0.0.1:9000/v1"
    api_key: ""
    default_model: chat
    context_limit: 32768
    max_tokens: 9000
    models:
      - chat
"""


def _client(tmp_path):
    p = tmp_path / "providers.yaml"
    p.write_text(MINIMAL, encoding="utf-8")
    return LLMClient(providers_path=str(p)), p


def test_list_providers_exposes_window(tmp_path):
    c, _ = _client(tmp_path)
    p = c.list_providers()["providers"][0]
    assert p["context_limit"] == 32768
    assert p["max_tokens"] == 9000


def test_update_window_writes_plain_int(tmp_path):
    c, p = _client(tmp_path)
    out = c.update_provider("demo", context_limit=262144, max_tokens=32000)
    assert out["context_limit"] == 262144
    assert out["max_tokens"] == 32000
    text = p.read_text(encoding="utf-8")
    assert "context_limit: 262144\n" in text
    assert "max_tokens: 32000\n" in text
    # 必须是裸整数。写成 "262144" 会让 yaml.safe_load 返回字符串，预检里的 int 比较会失准。
    assert 'context_limit: "' not in text
    # 重新构造（模拟服务重启）仍读得到
    assert LLMClient(providers_path=str(p)).get_provider("demo")["context_limit"] == 262144


def test_update_window_zero_clears_field(tmp_path):
    """清空输入框 → 传 0 → 整行删除，回到「未配置 / 不启用预检」。"""
    c, p = _client(tmp_path)
    c.update_provider("demo", context_limit=0, max_tokens=0)
    text = p.read_text(encoding="utf-8")
    assert "context_limit" not in text
    assert "max_tokens" not in text
    got = LLMClient(providers_path=str(p)).get_provider("demo")
    assert got.get("context_limit") is None
    assert got.get("max_tokens") is None


def test_update_window_none_keeps_existing(tmp_path):
    """只改其它字段时不得顺手抹掉窗口配置。"""
    c, p = _client(tmp_path)
    c.update_provider("demo", label="改名")
    assert "context_limit: 32768" in p.read_text(encoding="utf-8")


def test_add_provider_with_window(tmp_path):
    c, p = _client(tmp_path)
    c.add_provider("other", {
        "label": "Other", "category": "lan", "type": "openai",
        "provider_url": "http://127.0.0.1:9001/v1", "api_key": "",
        "default_model": "chat", "models": ["chat"],
        "context_limit": 131072, "max_tokens": 8000,
    })
    other = LLMClient(providers_path=str(p)).get_provider("other")
    assert other["context_limit"] == 131072
    assert other["max_tokens"] == 8000


def test_add_provider_rejects_nonpositive_window(tmp_path):
    c, _ = _client(tmp_path)
    with pytest.raises(ValueError):
        c.add_provider("bad", {"default_model": "chat", "context_limit": 0})


# ---- 执行器后端（claude_cli）的 max_output_tokens 写回 ----
# claude_litellm 的输出上限字段是 max_output_tokens（不是自研路径的 max_tokens）。
# 此前 update_provider 只认 max_tokens，页面改执行器预算会静默不落盘，只能手改 yaml。
CLI_MINIMAL = """\
default_provider: claude_litellm
providers:
  claude_litellm:
    label: "Claude CLI（执行器后端）"
    category: executor
    type: claude_cli
    proxy_url: "http://127.0.0.1:4000"
    api_key: "local"
    default_model: chat
    context_limit: 262144
    max_output_tokens: 16000
    models:
      - chat
"""


def _cli_client(tmp_path):
    p = tmp_path / "providers.yaml"
    p.write_text(CLI_MINIMAL, encoding="utf-8")
    return LLMClient(providers_path=str(p)), p


def test_update_max_output_tokens_writes_plain_int(tmp_path):
    c, p = _cli_client(tmp_path)
    out = c.update_provider("claude_litellm", context_limit=131072, max_output_tokens=8000)
    assert out["context_limit"] == 131072
    assert out["max_output_tokens"] == 8000
    text = p.read_text(encoding="utf-8")
    assert "context_limit: 131072\n" in text
    assert "max_output_tokens: 8000\n" in text
    assert 'max_output_tokens: "' not in text  # 必须是裸整数
    # 模拟重启仍能读到
    got = LLMClient(providers_path=str(p)).get_provider("claude_litellm")
    assert got["context_limit"] == 131072
    assert got["max_output_tokens"] == 8000


def test_update_max_output_tokens_zero_clears_field(tmp_path):
    c, p = _cli_client(tmp_path)
    c.update_provider("claude_litellm", max_output_tokens=0)
    text = p.read_text(encoding="utf-8")
    assert "max_output_tokens" not in text
    got = LLMClient(providers_path=str(p)).get_provider("claude_litellm")
    assert got.get("max_output_tokens") is None
    # 清输出上限不得误伤窗口
    assert got.get("context_limit") == 262144


def test_update_self_budget_leaves_exec_output_intact(tmp_path):
    """只改自研路径的 max_tokens 时，不得动执行器的 max_output_tokens。"""
    c, p = _cli_client(tmp_path)
    c.update_provider("claude_litellm", max_tokens=32000)
    text = p.read_text(encoding="utf-8")
    assert "max_tokens: 32000\n" in text
    assert "max_output_tokens: 16000\n" in text
