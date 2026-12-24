"""`store/db_providers.py` 的 SQL 契约：record id 白名单 / UPSERT / 字段闭集 / 密钥归一。

与 test_db_roles.py 同款：只看「跟 SurrealDB 说话的方式」，服务语义在
test_provider_service.py 用内存替身覆盖。
"""
import pytest

from forge.store.db_providers import ProvidersRepoMixin


class _RecRepo(ProvidersRepoMixin):
    def __init__(self, responses=None):
        self.queries = []
        self._responses = list(responses or [])

    async def _q(self, query, params=None):
        self.queries.append((query, params))
        return self._responses.pop(0) if self._responses else []

    @staticmethod
    def _rid_obj(rid):
        return f"RID<{rid}>"


@pytest.mark.parametrize("bad", [
    "", "   ", "a-b", "a b", "providers:x", "a;DELETE providers",
    "角色", "a" * 65, None,
])
def test_provider_rid_rejects_illegal(bad):
    with pytest.raises(ValueError):
        ProvidersRepoMixin.provider_rid(bad)


@pytest.mark.parametrize("good", ["a", "ollama", "claude_litellm", "v2", "a" * 64])
def test_provider_rid_accepts_ident(good):
    assert ProvidersRepoMixin.provider_rid(good) == f"providers:{good}"


def test_setting_rid_rejects_illegal():
    with pytest.raises(ValueError):
        ProvidersRepoMixin.setting_rid("Default_Provider")
    assert ProvidersRepoMixin.setting_rid("default_provider") == \
        "provider_settings:default_provider"


@pytest.mark.asyncio
async def test_save_provider_upserts_whitelists_and_accepts_plaintext_key():
    repo = _RecRepo()
    await repo.save_provider("demo", {
        "name": "hacked", "label": "Demo", "api_key": "${FORGE_LLM_KEY}",
        "base_url": "http://should-not-be-stored", "route": "proxy", "hacked": True,
    })
    query, params = repo.queries[0]
    assert query.startswith("UPSERT $rid CONTENT $data")
    assert params["rid"] == "RID<providers:demo>"
    data = params["data"]
    assert data["name"] == "demo"                 # 由 rid 决定，不信任 payload
    assert data["api_key"] == "${FORGE_LLM_KEY}"  # 引用字面量可存
    assert "base_url" not in data and "route" not in data and "hacked" not in data

    # 明文密钥可直接落库（2026-12-22 放宽）；只拦换行符
    repo2 = _RecRepo()
    await repo2.save_provider("demo", {"api_key": "sk-plaintext-now-allowed"})
    assert repo2.queries[0][1]["data"]["api_key"] == "sk-plaintext-now-allowed"
    repo3 = _RecRepo()
    with pytest.raises(ValueError, match="换行"):
        await repo3.save_provider("demo", {"api_key": "sk-a\nEVIL=1"})
    assert repo3.queries == []  # 拒绝发生在拼 SQL 之前


@pytest.mark.asyncio
async def test_get_provider_binds_record_id_as_param():
    repo = _RecRepo([[{"name": "vllm"}]])
    assert await repo.get_provider("vllm") == {"name": "vllm"}
    query, params = repo.queries[0]
    assert "vllm" not in query
    assert params["rid"] == "RID<providers:vllm>"


@pytest.mark.asyncio
async def test_delete_provider_missing_returns_false_without_delete():
    repo = _RecRepo([[]])
    assert await repo.delete_provider("ghost") is False
    assert len(repo.queries) == 1


@pytest.mark.asyncio
async def test_delete_provider_existing_issues_delete():
    repo = _RecRepo([[{"name": "qa"}]])
    assert await repo.delete_provider("qa") is True
    assert repo.queries[-1][0].startswith("DELETE $rid")


@pytest.mark.asyncio
async def test_count_providers_uses_simple_select():
    repo = _RecRepo([[{"name": "a"}, {"name": "b"}]])
    assert await repo.count_providers() == 2
    assert repo.queries[0][0] == "SELECT * FROM providers ORDER BY name ASC"


@pytest.mark.asyncio
async def test_settings_upsert_and_get():
    repo = _RecRepo([[], [{"key": "default_provider", "value": "vllm"}]])
    await repo.set_provider_setting("default_provider", "vllm")
    q, p = repo.queries[0]
    assert q.startswith("UPSERT $rid CONTENT $data")
    assert p["rid"] == "RID<provider_settings:default_provider>"
    assert await repo.get_provider_setting("default_provider") == "vllm"
