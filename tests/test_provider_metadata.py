"""供应商元数据的「出（下发给节点）」与「入（节点接管）」。

控制面/执行面分开之后，模型配置一旦两边各读各的 `providers.yaml`，就会出现
「界面写 chat、节点实际跑另一个模型」——不报错、不告警，只有产出莫名不同。
方案 §5.3 的起步策略是**只下发元数据**：别名映射 / 模型清单 / 真实后端地址
以服务端为准，密钥与网关地址留在本机。

这里守四条边界：
1. 下发的元数据里**没有** api_key / base_url / proxy_url（白名单，不是黑名单）；
2. 节点接管后，本机 api_key 不被覆盖（密钥不上行也不回灌）；
3. 本机缺这家供应商时按元数据补齐，但密钥留空并告警——不静默忽略；
4. 任务显式选了供应商时，不被「服务端默认」冲掉。
"""

import pytest

from forge.llm_client import PROVIDER_METADATA_FIELDS, LLMClient
from forge.stage_orchestrator import StageOrchestrator

LOCAL = """\
default_provider: demo
providers:
  demo:
    label: "本地那份"
    category: lan
    type: openai
    provider_url: "http://127.0.0.1:9000/v1"
    api_key: "sk-local-only"
    default_model: chat
    model_aliases:
      chat: local-7b
    models:
      - local-7b
    context_limit: 32768
"""


def _client(tmp_path):
    p = tmp_path / "providers.yaml"
    p.write_text(LOCAL, encoding="utf-8")
    return LLMClient(providers_path=str(p))


def test_metadata_excludes_secrets_and_gateway_address():
    """白名单之外的东西一个都不下发：密钥、网关地址、派生字段。"""
    assert "api_key" not in PROVIDER_METADATA_FIELDS
    assert "base_url" not in PROVIDER_METADATA_FIELDS
    assert "proxy_url" not in PROVIDER_METADATA_FIELDS
    # route 是 normalize 的派生物，不是配置
    assert "route" not in PROVIDER_METADATA_FIELDS


def test_metadata_shape_from_local_registry(tmp_path):
    c = _client(tmp_path)
    meta = c.provider_metadata()
    assert meta["default_provider"] == "demo"
    p = meta["providers"]["demo"]
    assert p["model_aliases"] == {"chat": "local-7b"}
    assert p["provider_url"] == "http://127.0.0.1:9000/v1"
    assert "api_key" not in p
    assert "localhost" in str(p) or "127.0.0.1" in str(p)  # 真实后端地址属于路由元数据


def test_apply_keeps_local_key_and_takes_remote_routing(tmp_path):
    """节点接管：别名/模型清单/后端地址跟服务端，密钥仍是本机的。"""
    c = _client(tmp_path)
    meta = {
        "default_provider": "demo",
        "providers": {"demo": {
            "label": "服务端那份",
            "category": "lan", "type": "openai", "litellm_provider": "ollama_chat",
            "provider_url": "http://10.0.0.9:11434",
            "default_model": "qwen3:14b",
            "model_aliases": {"chat": "qwen3:14b"},
            "models": ["qwen3:14b"],
            "context_limit": 135000,
        }},
    }
    assert c.apply_provider_metadata(meta) == 1
    p = c.get_provider("demo")
    assert p["model_aliases"] == {"chat": "qwen3:14b"}
    assert p["default_model"] == "qwen3:14b"
    assert p["provider_url"] == "http://10.0.0.9:11434"
    assert p["litellm_provider"] == "ollama_chat"
    assert p["context_limit"] == 135000
    # 密钥与网关地址没被动
    assert p["api_key"] == "sk-local-only"
    from forge.llm_client import DEFAULT_PROXY_URL
    assert p["proxy_url"] == DEFAULT_PROXY_URL


def test_apply_adds_unknown_provider_with_empty_key(tmp_path, caplog):
    """本机没配这家：按元数据补齐（密钥留空），并告警——静默忽略等于悄悄换模型。"""
    c = _client(tmp_path)
    meta = {"default_provider": "demo", "providers": {"cloud": {
        "label": "云端", "type": "openai", "litellm_provider": "openai",
        "provider_url": "https://api.example.com/v1",
        "default_model": "large", "models": ["large"], "model_aliases": {}}}}
    with caplog.at_level("WARNING"):
        c.apply_provider_metadata(meta)
    assert "cloud" in c.providers
    assert c.get_provider("cloud")["api_key"] == ""
    assert any("cloud" in r.message for r in caplog.records)


def test_apply_empty_metadata_is_noop(tmp_path):
    """未下发（None / {}）不得把本机注册表清空：那会让整机无供应商可用。"""
    c = _client(tmp_path)
    before = dict(c.providers)
    assert c.apply_provider_metadata(None) == 0
    assert c.apply_provider_metadata({}) == 0
    assert c.providers == before
    assert c.default_provider == "demo"


def test_server_default_provider_wins(tmp_path):
    c = _client(tmp_path)
    c.apply_provider_metadata({
        "default_provider": "demo", "providers": {"demo": {"label": "x"}}})
    meta = {"default_provider": "other", "providers": {
        "other": {"label": "另一家", "provider_url": "http://10.0.0.9:8000",
                  "default_model": "m", "models": ["m"], "model_aliases": {}}}}
    c.apply_provider_metadata(meta)
    assert c.default_provider == "other"


def test_orchestrator_keeps_task_provider_over_server_default(tmp_path, monkeypatch):
    """任务显式指定了供应商 = 用户当场选的，不该被「服务端默认」覆盖。"""
    p = tmp_path / "providers.yaml"
    p.write_text(LOCAL, encoding="utf-8")

    import forge.llm_client as lc

    # 只替换供应商路径，不绕开真实实现（角色仍从种子文件起步）
    orig_init = lc.LLMClient.__init__

    def _init(self, config_path=None, providers_path=None, **kw):
        return orig_init(self, config_path=config_path,
                         providers_path=str(p), **kw)

    monkeypatch.setattr(lc.LLMClient, "__init__", _init)
    meta = {"default_provider": "other", "providers": {
        "other": {"label": "另一家", "provider_url": "http://10.0.0.9:8000",
                  "default_model": "m", "models": ["m"], "model_aliases": {}}}}
    orch = StageOrchestrator(provider="demo", providers=meta,
                            forge_db=object())
    assert orch.llm.default_provider == "demo"
