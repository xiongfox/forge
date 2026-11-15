"""代理路由生成：真实地址投影 + 占位地址告警（两条执行器共用这张 model_list）。

背景：开源脱敏曾把 lan_gateway 的真实网关地址替换成 <UPSTREAM_GATEWAY_HOST>。
代理照常登记路由，直到执行器调用时才抛 DNS 500 —— 自研路径与 Claude CLI 路径
共用同一张表，因此两个执行器同时失败，且报错里完全看不出根因。
开发草稿的 providers.yaml 直接写真实地址；只有同步到开源基线时才用 ${ENV} 占位。
"""
from forge.litellm_config_builder import build_config, validate_api_bases


def test_draft_provider_url_is_projected_to_all_aliases(monkeypatch):
    """草稿版直接写真实地址；自研 / CLI 裸别名 / 档位别名必须一起命中同一后端。"""
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    cfg = build_config()
    by_name = {m["model_name"]: m["litellm_params"] for m in cfg["model_list"]}
    base = by_name["ollama/chat"]["api_base"]

    assert base.startswith("http://") and "<" not in base, "草稿配置不得残留脱敏占位符"
    assert by_name["chat"]["api_base"] == base       # Claude CLI 裸别名
    assert by_name["sonnet"]["api_base"] == base     # 档位别名
    assert not [w for w in cfg["_warnings"] if "ollama/chat" in w]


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
