"""供应商密钥 `.env` 托管工具（`forge/secret_store.py`，历史兼容）的行为守卫。

2026-12-22 起 LLM 配置页粘贴的明文直接存 `providers` 表，不再写 `.env` 转引用；
本模块保留用于兼容 / 清理旧版 `${FORGE_PROVIDER_KEY_<NAME>}` 记录：
- 明文写入工程根 `.env`（权限 600，已被 `.gitignore` 排除）——仅 `save_provider_key` 本身；
- 同一变量重复保存覆盖原行，其它行与注释保留（不能破坏用户已有 .env）；
- 删除供应商 / 改值时清理旧自动托管变量，不残留旧密钥；
- 特殊字符值经单引号转义，保证 `start.sh` 的 bash `source` 不会炸开。
"""
import os
import stat

import pytest

from forge import secret_store as store


def test_provider_key_env_name_is_deterministic_and_validated():
    assert store.provider_key_env_name("deepseek") == "FORGE_PROVIDER_KEY_DEEPSEEK"
    assert store.provider_key_env_name("my_vllm") == "FORGE_PROVIDER_KEY_MY_VLLM"
    with pytest.raises(ValueError):
        store.provider_key_env_name("bad-name")


def test_save_writes_env_600_preserving_other_lines(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# header\nFORGE_LLM_KEY=keepme\nOTHER=1\n", encoding="utf-8")
    ref = store.save_provider_key("deepseek", "sk-real-secret", env_file=env)
    assert ref == "${FORGE_PROVIDER_KEY_DEEPSEEK}"
    text = env.read_text(encoding="utf-8")
    assert "# header" in text and "FORGE_LLM_KEY=keepme" in text and "OTHER=1" in text
    assert "FORGE_PROVIDER_KEY_DEEPSEEK=sk-real-secret" in text
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    # 当前进程立即生效，env_expand 可直接解析
    from forge.env_expand import expand_env
    assert expand_env(ref) == "sk-real-secret"
    try:
        # 覆盖写：同名行替换而非追加，旧密钥不留
        store.save_provider_key("deepseek", "sk-second-secret", env_file=env)
        text2 = env.read_text(encoding="utf-8")
        assert text2.count("FORGE_PROVIDER_KEY_DEEPSEEK=") == 1
        assert "sk-real-secret" not in text2 and "sk-second-secret" in text2
        assert "FORGE_LLM_KEY=keepme" in text2
    finally:
        os.environ.pop("FORGE_PROVIDER_KEY_DEEPSEEK", None)


def test_save_quotes_special_characters_and_rejects_newlines(tmp_path):
    env = tmp_path / ".env"
    store.save_provider_key("demo", "sk-a'b$c#d e", env_file=env)
    line = env.read_text(encoding="utf-8").strip()
    # 单引号转义后交给 bash source 是安全的单行赋值
    assert line == "FORGE_PROVIDER_KEY_DEMO='sk-a'\\''b$c#d e'"
    assert os.environ.get("FORGE_PROVIDER_KEY_DEMO") == "sk-a'b$c#d e"
    try:
        with pytest.raises(ValueError, match="换行"):
            store.save_provider_key("demo", "sk-x\nEVIL=1", env_file=env)
        assert store.save_provider_key("demo", "   ", env_file=env) is None
    finally:
        os.environ.pop("FORGE_PROVIDER_KEY_DEMO", None)


def test_remove_deletes_only_managed_line(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nFORGE_PROVIDER_KEY_DEMO=sk-old\nB=2\n", encoding="utf-8")
    os.environ["FORGE_PROVIDER_KEY_DEMO"] = "sk-old"
    assert store.remove_provider_key("demo", env_file=env) is True
    text = env.read_text(encoding="utf-8")
    assert text == "A=1\nB=2\n"
    assert "FORGE_PROVIDER_KEY_DEMO" not in os.environ
    assert store.remove_provider_key("demo", env_file=env) is False


def test_service_plaintext_stored_directly_and_legacy_managed_secret_cleaned(tmp_path, monkeypatch):
    """明文直接存库不写 .env；旧版自动托管引用在删除供应商时清理 .env 对应行。"""
    import asyncio

    from forge import provider_service as svc

    env = tmp_path / ".env"
    monkeypatch.setenv("FORGE_ENV_FILE", str(env))
    monkeypatch.delenv("FORGE_LLM_PROVIDER", raising=False)

    class MemDB:
        def __init__(self):
            self.rows = {
                "a": {"name": "a", "api_key": "", "default_model": "chat", "category": "lan"},
                "b": {"name": "b", "api_key": "", "default_model": "chat", "category": "lan"},
            }
            self.settings = {"default_provider": "b"}

        async def count_providers(self):
            return len(self.rows)

        async def list_providers(self):
            return [dict(v) for v in self.rows.values()]

        async def get_provider(self, name):
            v = self.rows.get(str(name))
            return dict(v) if v else None

        async def save_provider(self, name, data):
            self.rows[str(name)] = {**data, "name": str(name)}

        async def delete_provider(self, name):
            return self.rows.pop(str(name), None) is not None

        async def get_provider_setting(self, key):
            return self.settings.get(key)

        async def list_stage_templates(self):
            return []

        async def list_all_custom_stages(self):
            return []

    db = MemDB()

    async def run():
        await svc.update_provider(db, "a", api_key="sk-secret-a")
        await svc.update_provider(db, "b", api_key="${MANUAL_KEY}")
        # 2026-12-22 起：明文直接存库，不写 .env、不转引用
        assert (await db.get_provider("a"))["api_key"] == "sk-secret-a"
        assert (await db.get_provider("b"))["api_key"] == "${MANUAL_KEY}"
        assert not env.exists()
        # 旧记录：库中仍是自动托管引用，删除时清理 .env 对应行与进程环境
        env.write_text("FORGE_PROVIDER_KEY_LEGACY=sk-old\n", encoding="utf-8")
        os.environ["FORGE_PROVIDER_KEY_LEGACY"] = "sk-old"
        db.rows["legacy"] = {"name": "legacy", "api_key": "${FORGE_PROVIDER_KEY_LEGACY}",
                             "default_model": "chat", "category": "lan"}
        await svc.delete_provider(db, "legacy")
        assert (await db.get_provider("legacy")) is None

    try:
        asyncio.run(run())
        assert "FORGE_PROVIDER_KEY_LEGACY" not in env.read_text(encoding="utf-8")
        assert "FORGE_PROVIDER_KEY_LEGACY" not in os.environ
        assert "sk-old" not in env.read_text(encoding="utf-8")
    finally:
        os.environ.pop("FORGE_PROVIDER_KEY_A", None)
        os.environ.pop("FORGE_PROVIDER_KEY_LEGACY", None)
