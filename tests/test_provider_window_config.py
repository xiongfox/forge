"""LLM 配置页的「窗口大小 / 输出上限」可配置性。

第九轮事实源搬家：原来本文件测的是 `LLMClient.update_provider()` 写 providers.yaml
的块内替换；现在写路径已收口到 `provider_service`（写 `providers` 表），yaml 降级为
导出产物。每条用例逐一保留原断言语义：

- 「保存写裸整数」→ 库字段是 int（不是 str），且导出 yaml 仍是裸整数；
- 「清零删字段」→ 0 写 None（未配置），重新装载读不到预算；
- 「只改其它字段不抹掉预算」→ 同旧语义；
- 「新增可带预算 / 非正数拒绝」→ 同旧语义，只是改走服务层；
- 「执行器 max_output_tokens 与自研 max_tokens 互不干扰」→ 同旧语义。

这里用内存 DB 替身（不连 SurrealDB），SQL 契约由 test_db_providers.py 单独守。
"""
import re

import pytest

from forge import provider_service
from forge.store.db_providers import PROVIDER_FIELDS

MINIMAL = {
    "demo": {
        "name": "demo", "label": "Demo", "category": "lan", "type": "openai",
        "provider_url": "http://127.0.0.1:9000/v1", "api_key": "",
        "default_model": "chat", "context_limit": 32768, "max_tokens": 9000,
        "model_aliases": {}, "models": ["chat"],
    },
}

CLI_MINIMAL = {
    "claude_litellm": {
        "name": "claude_litellm", "label": "Claude CLI（执行器后端）",
        "category": "executor", "type": "claude_cli",
        "api_key": "${FORGE_LLM_KEY}", "default_model": "chat",
        "context_limit": 262144, "max_output_tokens": 16000,
        "model_aliases": {}, "models": ["chat"],
    },
}


class MemDB:
    """最小仓储替身：只实现 provider_service 用到的接口。"""

    def __init__(self, seed=None):
        self.rows = {k: {kk: vv for kk, vv in v.items() if kk in PROVIDER_FIELDS}
                     for k, v in (seed or {}).items()}
        self.settings = {"default_provider": next(iter(seed or {}), "")}
        self.templates = []
        self.customs = []

    async def count_providers(self):
        return len(self.rows)

    async def list_providers(self):
        return [dict(v) for v in self.rows.values()]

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


def _db(seed=None):
    return MemDB(seed or MINIMAL)


async def test_list_providers_exposes_window():
    db = _db()
    p = (await provider_service.list_providers(db))["providers"][0]
    assert p["context_limit"] == 32768
    assert p["max_tokens"] == 9000
    # 管理端只暴露「有没有 key」，不返回值（值是引用也不回显）
    assert "api_key" not in p


async def test_update_window_writes_plain_int():
    db = _db()
    await provider_service.update_provider(
        db, "demo", context_limit=262144, max_tokens=32000)
    row = await db.get_provider("demo")
    # 库里必须是 int。写成 "262144" 会让 yaml.safe_load 返回字符串，预检的 int 比较会失准。
    assert row["context_limit"] == 262144 and isinstance(row["context_limit"], int)
    assert row["max_tokens"] == 32000 and isinstance(row["max_tokens"], int)
    # 导出产物（providers.yaml 现在的身份）仍是裸整数，语义等价于旧用例读文件文本
    text = provider_service.dump_yaml(await provider_service.config_view(db))
    assert "context_limit: 262144\n" in text
    assert "max_tokens: 32000\n" in text
    assert 'context_limit: "' not in text
    # 重新装载（模拟服务重启）仍读得到
    reg = await provider_service.load_registry(db)
    assert reg["demo"]["context_limit"] == 262144


async def test_update_window_zero_clears_field():
    """清空输入框 → 传 0 → 字段写 None（回到未配置 / 不启用预检）。"""
    db = _db()
    await provider_service.update_provider(db, "demo", context_limit=0, max_tokens=0)
    row = await db.get_provider("demo")
    assert row.get("context_limit") is None
    assert row.get("max_tokens") is None
    reg = await provider_service.load_registry(db)
    assert reg["demo"].get("context_limit") is None
    assert reg["demo"].get("max_tokens") is None


async def test_update_window_none_keeps_existing():
    """只改其它字段时不得顺手抹掉窗口配置。"""
    db = _db()
    await provider_service.update_provider(db, "demo", label="改名")
    row = await db.get_provider("demo")
    assert row["label"] == "改名"
    assert row["context_limit"] == 32768


async def test_add_provider_with_window():
    db = _db()
    await provider_service.add_provider(db, "other", {
        "label": "Other", "category": "lan", "type": "openai",
        "provider_url": "http://127.0.0.1:9001/v1", "api_key": "",
        "default_model": "chat", "models": ["chat"],
        "context_limit": 131072, "max_tokens": 8000,
    })
    reg = await provider_service.load_registry(db)
    assert reg["other"]["context_limit"] == 131072
    assert reg["other"]["max_tokens"] == 8000


async def test_add_provider_rejects_nonpositive_window():
    db = _db()
    with pytest.raises(ValueError):
        await provider_service.add_provider(
            db, "bad", {"default_model": "chat", "context_limit": 0})


# ---- 执行器后端（claude_cli）的 max_output_tokens 写回 ----
async def test_update_max_output_tokens_writes_plain_int():
    db = _db(CLI_MINIMAL)
    await provider_service.update_provider(
        db, "claude_litellm", context_limit=131072, max_output_tokens=8000)
    row = await db.get_provider("claude_litellm")
    assert row["context_limit"] == 131072
    assert row["max_output_tokens"] == 8000
    text = provider_service.dump_yaml(await provider_service.config_view(db))
    assert "context_limit: 131072\n" in text
    assert "max_output_tokens: 8000\n" in text
    assert 'max_output_tokens: "' not in text
    reg = await provider_service.load_registry(db)
    assert reg["claude_litellm"]["max_output_tokens"] == 8000


async def test_update_max_output_tokens_zero_clears_field():
    db = _db(CLI_MINIMAL)
    await provider_service.update_provider(db, "claude_litellm", max_output_tokens=0)
    row = await db.get_provider("claude_litellm")
    assert row.get("max_output_tokens") is None
    # 清输出上限不得误伤窗口
    assert row["context_limit"] == 262144


async def test_update_self_budget_leaves_exec_output_intact():
    """只改自研路径的 max_tokens 时，不得动执行器的 max_output_tokens。"""
    db = _db(CLI_MINIMAL)
    await provider_service.update_provider(db, "claude_litellm", max_tokens=32000)
    row = await db.get_provider("claude_litellm")
    assert row["max_tokens"] == 32000
    assert row["max_output_tokens"] == 16000


# ---- 新增：密钥不外泄（事实源入库后最重要的边界）----
async def test_api_key_plaintext_stored_directly_and_env_ref_compat(tmp_path, monkeypatch):
    """配置页直接粘贴明文：原样存库（读取侧脱敏），不再写本地 .env；${VAR} 引用仍兼容。"""
    env_file = tmp_path / ".env"
    monkeypatch.setenv("FORGE_ENV_FILE", str(env_file))
    db = _db()
    await provider_service.update_provider(db, "demo", api_key="sk-plaintext-now-allowed")
    row = await db.get_provider("demo")
    # 明文原样落库，不转成 ${FORGE_PROVIDER_KEY_*} 引用，也不偷偷写 .env
    assert row["api_key"] == "sk-plaintext-now-allowed"
    assert not env_file.exists(), "明文直接存库后不应再写本地 .env"
    # 运行时注册表拿到原值（明文原样保留）
    reg = await provider_service.load_registry(db)
    assert reg["demo"]["api_key"] == "sk-plaintext-now-allowed"
    # 导出产物保留原值（明文或引用），便于新环境首启
    exported = provider_service.dump_yaml(await provider_service.config_view(db))
    assert "sk-plaintext-now-allowed" in exported

    # 新增供应商同样直接存明文
    await provider_service.add_provider(
        db, "cloud2", {"default_model": "m", "api_key": "sk-cloud2-secret"})
    assert (await db.get_provider("cloud2"))["api_key"] == "sk-cloud2-secret"

    # 改成 ${VAR} 引用：原样保存，由 env_expand 在运行时插值
    await provider_service.update_provider(db, "demo", api_key="${VLLM_API_KEY}")
    assert (await db.get_provider("demo"))["api_key"] == "${VLLM_API_KEY}"
    assert not env_file.exists()

    # 旧版自动托管引用：改成别的值时顺手清理 .env 里的旧行
    env_file.write_text("FORGE_PROVIDER_KEY_LEGACY=sk-old\n", encoding="utf-8")
    db.rows["legacy"] = {"name": "legacy", "default_model": "chat", "category": "lan",
                         "api_key": "${FORGE_PROVIDER_KEY_LEGACY}"}
    await provider_service.update_provider(db, "legacy", api_key="sk-legacy-new")
    assert (await db.get_provider("legacy"))["api_key"] == "sk-legacy-new"
    assert "FORGE_PROVIDER_KEY_LEGACY" not in env_file.read_text(encoding="utf-8")
