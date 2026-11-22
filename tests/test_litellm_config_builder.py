"""代理路由生成：真实地址投影 + 占位地址告警（两条执行器共用这张 model_list）。

背景：开源脱敏曾把 lan_gateway 的真实网关地址替换成 <UPSTREAM_GATEWAY_HOST>。
代理照常登记路由，直到执行器调用时才抛 DNS 500 —— 自研路径与 Claude CLI 路径
共用同一张表，因此两个执行器同时失败，且报错里完全看不出根因。
开发草稿的 providers.yaml 直接写真实地址；只有同步到开源基线时才用 ${ENV} 占位。
"""
from pathlib import Path

import pytest
import yaml

from forge.litellm_config_builder import build_config, validate_api_bases


def test_draft_provider_url_is_projected_to_all_aliases(monkeypatch):
    """草稿版直接写真实地址；默认供应商的自研 / CLI 裸别名 / 档位别名必须一起命中同一后端。

    注意这里不能用「某个固定供应商」写断言：默认供应商是可切换的（2026-11-16 由 ollama
    切到 vllm，因为本地 Ollama 停服、上游网关恢复），写死会把配置调整误判成回归。
    要守的不变量是——裸别名与 sonnet 档位别名跟随 default_provider，其余供应商仍落在
    自己的地址上，谁都不许出现脱敏占位符。
    """
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    cfg = build_config()
    by_name = {m["model_name"]: m["litellm_params"] for m in cfg["model_list"]}
    raw = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "config" / "providers.yaml")
        .read_text(encoding="utf-8"))
    default = raw["default_provider"]
    base = by_name[f"{default}/chat"]["api_base"]

    if "<" in base:
        pytest.skip(
            "providers.yaml 的默认供应商地址仍是脱敏占位符（开源基线未注入 "
            "FORGE_LAN_GATEWAY_URL）——本用例只校验真实地址的投影一致性；"
            "占位场景由 test_placeholder_gateway_url_is_flagged 覆盖"
        )

    assert base.startswith("http://"), "真实上游地址必须是 http(s) 端点"
    assert by_name["chat"]["api_base"] == base       # Claude CLI 裸别名 → default_provider
    assert by_name["sonnet"]["api_base"] == base     # 档位别名同上
    # 其余供应商按 namespaced 路由落到自己的地址，不得被默认供应商串台
    for name, lp in by_name.items():
        if "/" in name and not name.startswith(f"{default}/"):
            assert lp.get("api_base") != base, f"{name} 被默认供应商串台"
    assert not [w for w in cfg["_warnings"] if f"{default}/chat" in w]


def test_placeholder_gateway_url_is_flagged(tmp_path, monkeypatch):
    """开源基线用 ${ENV} 占位但未填值时，必须显式告警而非让两个执行器静默 500。"""
    monkeypatch.delenv("FORGE_LAN_GATEWAY_URL", raising=False)
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    p = tmp_path / "providers.yaml"
    p.write_text(
        'default_provider: ollama\n'
        'providers:\n'
        '  ollama:\n'
        '    label: ollama\n'
        '    category: lan\n'
        '    type: openai\n'
        '    provider_url: "${FORGE_LAN_GATEWAY_URL:-http://<UPSTREAM_GATEWAY_HOST>:4000/v1}"\n'
        '    api_key: unit-test-key\n'
        '    default_model: chat\n'
        '    models: [chat]\n',
        encoding="utf-8",
    )
    cfg = build_config(providers_path=p)
    hits = [w for w in cfg["_warnings"] if "占位符" in w]
    assert hits, "占位地址必须在生成路由时告警"
    assert any("FORGE_LAN_GATEWAY_URL" in w for w in hits)

    by_name = {m["model_name"]: m["litellm_params"] for m in cfg["model_list"]}
    assert "<UPSTREAM_GATEWAY_HOST>" in by_name["ollama/chat"]["api_base"]


def test_validate_api_bases_flags_empty_and_placeholder_only():
    warnings = []
    validate_api_bases([
        {"model_name": "a", "litellm_params": {"model": "openai/a"}},
        {"model_name": "b", "litellm_params": {"model": "openai/b", "api_base": "xxxxx"}},
        {"model_name": "c", "litellm_params": {"model": "openai/c", "api_base": "http://127.0.0.1:11434"}},
    ], warnings)
    # 空地址与 xxxxx 是两组不同的占位值，各产出一条告警；真实地址不入告警。
    assert len(warnings) == 2
    assert any("(未配置)" in w and "路由：a" in w for w in warnings)
    assert any("xxxxx" in w and "路由：b" in w for w in warnings)
    assert not any("路由：c" in w for w in warnings)
    assert all("FORGE_LAN_GATEWAY_URL" in w for w in warnings)


def test_call_tuning_passthrough(monkeypatch):
    """供应商 timeout / proxy_num_retries 必须透传为路由的 request_timeout / num_retries。

    背景（2026-11-15）：本地 qwen3:14b 验收反思含思考输出实测 300-620s，卡在 LiteLLM
    默认 600s 硬超时上；且代理超时放弃后 Ollama 仍把僵尸请求跑完（NUM_PARALLEL=1），
    连续 12 次 600s 超时把队列堵死（1k 字小请求都 300s 无响应）。providers.yaml 的
    timeout=1800 + proxy_num_retries=0 必须同时作用于自研 namespaced 路由、执行器
    裸名路由与档位回退路由——裸名 qwen3:14b 正是执行器/反思实际命中的 group。
    """
    monkeypatch.delenv("FORGE_LAN_GATEWAY_URL", raising=False)
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    p = tmp_providers_with_tuning()
    cfg = build_config(providers_path=p)
    by_name = {m["model_name"]: m["litellm_params"] for m in cfg["model_list"]}
    for route in ("ollama/chat", "chat", "qwen3:14b", "sonnet"):
        lp = by_name.get(route) or {}
        assert lp.get("request_timeout") == 1800, f"{route} 未透传 request_timeout"
        assert lp.get("num_retries") == 0, f"{route} 未透传 num_retries"
    # 未配置 tuning 的路由不得写出 None（LiteLLM 会把它当非法值）；配置了的必须是真整数。
    # 不针对具体供应商断言——哪个供应商配了 timeout 属于运维选择，不是代码不变量。
    cfg2 = build_config()
    lp2 = {m["model_name"]: m["litellm_params"] for m in cfg2["model_list"]}
    for name, lp in lp2.items():
        assert "request_timeout" not in lp or isinstance(lp["request_timeout"], int), name
        assert "num_retries" not in lp or isinstance(lp["num_retries"], int), name


def test_default_config_all_routes_have_num_retries_zero(monkeypatch):
    """默认 providers.yaml 生成的每条路由都必须带 num_retries=0（P1-0 / M0-1）。

    背景：litellm 1.106.0 未设 litellm.num_retries 时回落 openai.DEFAULT_MAX_RETRIES=2，
    每次请求打 3 次上游；超时重试把僵尸请求翻倍、失败 token 不记账。builder 现对未显式
    配置 proxy_num_retries 的供应商落默认 0，因此包括「档位回退别名 sonnet/opus/haiku」
    与「执行器裸名 chat」在内的所有派生路由都必须是 0。这条测试守住“未来新增 provider
    漏配就回归”——不针对具体供应商，只断言不变量。
    """
    monkeypatch.delenv("FORGE_LAN_GATEWAY_URL", raising=False)
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    cfg = build_config()
    assert cfg["model_list"], "生成配置不应为空"
    for m in cfg["model_list"]:
        nr = m["litellm_params"].get("num_retries", "<MISSING>")
        assert nr == 0, f"路由 {m['model_name']} 的 num_retries = {nr!r}，期望 0"


def tmp_providers_with_tuning():
    from pathlib import Path
    import tempfile
    p = Path(tempfile.mkdtemp()) / "providers.yaml"
    p.write_text(
        'default_provider: ollama\n'
        'providers:\n'
        '  ollama:\n'
        '    label: ollama\n'
        '    category: lan\n'
        '    type: openai\n'
        '    litellm_provider: ollama_chat\n'
        '    provider_url: http://127.0.0.1:11434\n'
        '    api_key: ""\n'
        '    default_model: chat\n'
        '    timeout: 1800\n'
        '    proxy_num_retries: 0\n'
        '    models: [chat, qwen3:14b]\n'
        '  claude_litellm:\n'
        '    label: claude cli\n'
        '    category: executor\n'
        '    type: claude_cli\n'
        '    litellm_provider: anthropic\n'
        '    default_model: chat\n'
        '    models: [chat, qwen3:14b]\n'
        '    api_key: unit-test-key\n',
        encoding="utf-8",
    )
    return p
