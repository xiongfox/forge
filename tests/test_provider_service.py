"""供应商注册表服务：播种 / 三视图分离 / 导出 / 删除引用拦截。

用内存 DB 替身，SQL 契约在 test_db_providers.py。这里守的是「事实源搬家」后
最容易出错的语义：
- 播种只用空表触发，api_key 明文 / `${VAR}` 引用都原样落库；
- 投影视图无密钥，运行时注册表才有插值后的 key（且只活在内存）；
- 导出 yaml 可读回、保留 api_key 原值（明文或引用）；
- 删供应商必须拦默认 + 三个引用来源（否则离故障很远处才炸）。
"""
import re

import pytest
import yaml

from forge import provider_service as svc
from forge.store.db_providers import PROVIDER_FIELDS

SEED = {
    "default_provider": "demo",
    "providers": {
        "demo": {
            "label": "Demo", "category": "lan", "type": "openai",
            "provider_url": "http://127.0.0.1:9000/v1", "api_key": "${FORGE_LLM_KEY}",
            "default_model": "chat", "models": ["chat"],
            "model_aliases": {"chat": "qwen3:14b"}, "context_limit": 32768,
        },
        "cloud": {
            "label": "Cloud", "category": "cloud", "type": "openai",
            "provider_url": "https://api.example.com/v1", "api_key": "${CLOUD_KEY}",
            "default_model": "m", "models": ["m"],
        },
    },
}


class MemDB:
    def __init__(self, rows=None, settings=None):
        self.rows = {}
        for k, v in (rows or {}).items():
            rec = {kk: vv for kk, vv in v.items() if kk in PROVIDER_FIELDS}
            rec["name"] = k  # 真实仓储的 save_provider 会写 name，替身也要写
            self.rows[k] = rec
        self.settings = dict(settings or {})
        self.templates = []
        self.customs = []

    async def count_providers(self):
        return len(self.rows)

    async def list_providers(self):
        # 故意带一个 RecordID 风格的 id，验证 config_view 会过滤掉非白名单字段
        return [{**dict(v), "id": f"providers:{k}"} for k, v in self.rows.items()]

    async def get_provider(self, name):
        v = self.rows.get(str(name))
        return dict(v) if v else None

    async def save_provider(self, name, data):
        patch = {k: v for k, v in data.items() if k in PROVIDER_FIELDS}
        key = patch.get("api_key", "")
        if key and ("\n" in str(key) or "\r" in str(key)):
            raise ValueError("api_key 不能包含换行符")
        patch["name"] = str(name)
        self.rows[str(name)] = patch
        return dict(patch)

    async def delete_provider(self, name):
        return self.rows.pop(str(name), None) is not None

    async def get_provider_setting(self, key):
        return self.settings.get(key)

    async def set_provider_setting(self, key, value):
        self.settings[key] = value

    async def list_stage_templates(self):
        return self.templates

    async def list_all_custom_stages(self):
        return self.customs


async def test_seed_if_empty_uses_seed_and_sets_default(monkeypatch):
    db = MemDB()
    monkeypatch.setattr(svc, "load_seed", lambda: SEED)
    assert await svc.seed_if_empty(db) == 2
    # 密钥落库仍是引用字面量（没有插值成真实值）
    assert (await db.get_provider("demo"))["api_key"] == "${FORGE_LLM_KEY}"
    assert await db.get_provider_setting("default_provider") == "demo"
    # 非空表不再播种（否则管理员删掉的供应商会在重启时复活）
    assert await svc.seed_if_empty(db) == 0


async def test_seed_accepts_plaintext_and_env_ref(monkeypatch):
    """种子文件里的 api_key 明文与 ${VAR} 引用都原样落库（不再拦明文）。"""
    db = MemDB()
    seed = {"default_provider": "x", "providers": {
        "x": {"default_model": "chat", "api_key": "sk-plaintext-in-seed"},
        "y": {"default_model": "chat", "api_key": "${FORGE_LLM_KEY}"},
    }}
    monkeypatch.setattr(svc, "load_seed", lambda: seed)
    assert await svc.seed_if_empty(db) == 2
    assert (await db.get_provider("x"))["api_key"] == "sk-plaintext-in-seed"
    assert (await db.get_provider("y"))["api_key"] == "${FORGE_LLM_KEY}"


async def test_config_view_is_secret_free_and_recordid_free(monkeypatch):
    monkeypatch.setenv("FORGE_LLM_KEY", "resolved-real-key")
    db = MemDB({k: v for k, v in SEED["providers"].items()},
               {"default_provider": "demo"})
    view = await svc.config_view(db)
    assert view["default_provider"] == "demo"
    # api_key 仍是引用，没被插值；RecordID 被白名单过滤掉
    assert view["providers"]["demo"]["api_key"] == "${FORGE_LLM_KEY}"
    assert "id" not in view["providers"]["demo"]
    assert "resolved-real-key" not in str(view)


async def test_load_registry_interpolates_for_runtime_only(monkeypatch):
    monkeypatch.setenv("FORGE_LLM_KEY", "resolved-real-key")
    db = MemDB({k: v for k, v in SEED["providers"].items()},
               {"default_provider": "demo"})
    reg = await svc.load_registry(db)
    # 运行时注册表才有真实 key 与派生字段，结构与 LLMClient.providers 一致
    assert reg["demo"]["api_key"] == "resolved-real-key"
    assert reg["demo"]["base_url"] == svc.DEFAULT_PROXY_URL
    assert reg["demo"]["route"] == "proxy"
    assert reg["demo"]["model_aliases"] == {"chat": "qwen3:14b"}
    # 但「下发元数据」白名单里没有它
    from forge.llm_client import PROVIDER_METADATA_FIELDS
    assert "api_key" not in PROVIDER_METADATA_FIELDS


async def test_export_yaml_readback_has_no_plaintext_key(monkeypatch):
    monkeypatch.setenv("FORGE_LLM_KEY", "resolved-real-key")
    db = MemDB({k: v for k, v in SEED["providers"].items()},
               {"default_provider": "demo"})
    exported = await svc.export_yaml(db)
    text = exported["yaml"]
    assert "resolved-real-key" not in text
    assert "${FORGE_LLM_KEY}" in text
    parsed = yaml.safe_load(text)
    assert parsed["default_provider"] == "demo"
    assert parsed["providers"]["demo"]["api_key"] == "${FORGE_LLM_KEY}"
    # 幂等：同内容再导出是同一份文本（导出不会无意义刷新文件）
    assert (await svc.export_yaml(db))["yaml"] == text


async def test_delete_provider_guards():
    db = MemDB({k: v for k, v in SEED["providers"].items()},
               {"default_provider": "demo"})
    # 默认供应商不能删
    with pytest.raises(ValueError, match="默认供应商"):
        await svc.delete_provider(db, "demo")
    # sdlc.yaml 里没引用 demo/cloud；用模板与自定义阶段造一个被引用者
    db.templates = [{"stage_id": "plan", "provider": "cloud"}]
    with pytest.raises(ValueError, match="模板:plan"):
        await svc.delete_provider(db, "cloud")
    db.templates = []
    db.customs = [{"id": "requirement_custom_stages:x", "provider": "cloud"}]
    with pytest.raises(ValueError, match="自定义:x"):
        await svc.delete_provider(db, "cloud")
    db.customs = []
    # 最后一家不能删（默认指向别处，确保先命中「至少保留一个」这条）
    db.rows = {"cloud": dict(db.rows["cloud"])}
    db.settings["default_provider"] = "demo"
    with pytest.raises(ValueError, match="至少"):
        await svc.delete_provider(db, "cloud")
    # 默认指向 demo（settings 已在构造时给定），cloud 可删
    db.rows["demo"] = dict(SEED["providers"]["demo"], name="demo")
    res = await svc.delete_provider(db, "cloud")
    assert res["deleted"] == "cloud" and res["remaining"] == ["demo"]


async def test_delete_blocks_sdlc_referenced_provider():
    """sdlc.yaml 的内置阶段引用也必须拦（与角色的三个来源同款）。

    引用哪个供应商从 sdlc.yaml 现取而不是写死 vllm：阶段配置可随部署切换供应商，
    写死会让用例在配置切换后变成「测了一个没被引用的名字」，看似通过实则失守。
    """
    from pathlib import Path

    from forge.stage_config import resolve_sdlc_config

    root = Path(__file__).resolve().parent.parent
    stages = resolve_sdlc_config(root / "config" / "sdlc.yaml")["stages"]
    referenced = next(str(s.get("provider") or "") for s in stages.values()
                      if s.get("provider") and str(s.get("provider")) != "demo")
    db = MemDB({referenced: dict(SEED["providers"]["demo"], name=referenced),
                "demo": dict(SEED["providers"]["demo"])},
               {"default_provider": "demo"})
    with pytest.raises(ValueError, match="阶段:"):
        await svc.delete_provider(db, referenced)
