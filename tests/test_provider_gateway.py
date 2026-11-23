"""服务端统一网关：热替换 / 投影源切换 / 显式开关两种模式 / 密钥不外泄。

守四条边界：
1. `apply_providers()` 整体替换（与 apply_roles 同款），空注册表不把整机清空；
2. LiteLLM 投影源可换成服务层的无密钥视图，且与 yaml 种子投影等价；
3. 默认开放模式 general_settings 与历史完全一致；FORGE_PROXY_MASTER_KEY 非空才
   进入严格模式（关掉请求级动态路由与 base_url 直达），master_key 不落配置；
4. 投影幂等，且日志/配置里都不出现密钥明文。
"""
import asyncio
import time
from pathlib import Path

import pytest
import yaml

from forge import litellm_config_builder as builder
from forge import proxy_runtime_service as svc
from forge.llm_client import LLMClient, normalize_provider

VIEW = {
    "default_provider": "demo",
    "providers": {
        "demo": {
            "name": "demo", "label": "Demo", "category": "lan", "type": "openai",
            "litellm_provider": "openai", "provider_url": "http://127.0.0.1:9000/v1",
            "api_key": "${FORGE_LLM_KEY}", "default_model": "chat",
            "models": ["chat"], "model_aliases": {"chat": "qwen3:14b"},
            "timeout": 1800, "proxy_num_retries": 0,
        },
    },
}

LOCAL = """\
default_provider: demo
providers:
  demo:
    label: "Demo"
    category: lan
    type: openai
    provider_url: "http://127.0.0.1:9000/v1"
    api_key: "${FORGE_LLM_KEY}"
    default_model: chat
    timeout: 1800
    proxy_num_retries: 0
    models: [chat]
    model_aliases:
      chat: qwen3:14b
"""


def _client(tmp_path):
    p = tmp_path / "providers.yaml"
    p.write_text(LOCAL, encoding="utf-8")
    return LLMClient(providers_path=str(p))


def test_apply_providers_replaces_whole_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_LLM_KEY", "resolved-key")
    c = _client(tmp_path)
    new = {"new": normalize_provider("new", VIEW["providers"]["demo"])}
    assert c.apply_providers(new, "new") == 1
    assert list(c.providers) == ["new"]
    assert c.default_provider == "new"
    # 空视图按「未下发」处理，不能把整机变成无供应商
    before = dict(c.providers)
    assert c.apply_providers({}) == 0
    assert c.providers == before


def test_apply_providers_metadata_still_secret_free(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_LLM_KEY", "resolved-key")
    c = _client(tmp_path)
    c.apply_providers({"demo": normalize_provider("demo", VIEW["providers"]["demo"])}, "demo")
    meta = c.provider_metadata()
    assert "resolved-key" not in str(meta)
    assert "api_key" not in meta["providers"]["demo"]


def test_providers_view_projection_equals_yaml_projection(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    p = tmp_path / "providers.yaml"
    p.write_text(LOCAL, encoding="utf-8")
    from_yaml = builder.build_config(providers_path=p)
    from_view = builder.build_config(providers_view=VIEW)
    assert from_yaml["model_list"] == from_view["model_list"]
    assert "unit-test-key" not in str(from_view["general_settings"])


def test_open_mode_general_settings_unchanged(monkeypatch):
    monkeypatch.delenv("FORGE_PROXY_MASTER_KEY", raising=False)
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    cfg = builder.build_config(providers_view=VIEW)
    gs = cfg["general_settings"]
    assert gs["dangerously_permit_weak_or_unset_master_key"] is True
    assert gs["allow_requests_on_base_url"] is True
    assert gs["allow_client_side_credentials"] is True
    assert "master_key" not in gs


def test_strict_mode_disables_bypass_routes_and_never_writes_key(monkeypatch):
    monkeypatch.setenv("FORGE_PROXY_MASTER_KEY", "unit-test-master-key")
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    cfg = builder.build_config(providers_view=VIEW)
    gs = cfg["general_settings"]
    # 严格模式：master_key 只经环境变量注入，不落配置；两个绕过 /v1 的口子必须关
    assert "master_key" not in gs
    assert "dangerously_permit_weak_or_unset_master_key" not in gs
    assert gs["allow_requests_on_base_url"] is False
    assert gs["allow_client_side_credentials"] is False
    assert "unit-test-master-key" not in str(cfg)


def test_sync_runtime_config_with_view_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "RUNTIME_CONFIG_PATH", tmp_path / "generated.yaml")
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    r1 = asyncio.run(svc.sync_runtime_config(providers_view=VIEW))
    p = tmp_path / "generated.yaml"
    m1 = p.stat().st_mtime_ns
    time.sleep(0.02)
    asyncio.run(svc.sync_runtime_config(providers_view=VIEW))
    m2 = p.stat().st_mtime_ns
    assert m1 == m2
    assert r1["routes"] > 0
    # 生成文件权限 600，且不含 master_key 明文（虚拟密钥由网关管理 API 签发）
    assert p.stat().st_mode & 0o777 == 0o600
    assert "unit-test-key" in p.read_text(encoding="utf-8")  # 上游 key 只在 model_list 里
