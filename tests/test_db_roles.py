"""`store/db_roles.py` 的 SQL 契约：参数绑定 / 白名单 / 幂等语句。

服务语义（播种、版本、引用拦截）在 `tests/test_roles_api.py` 用内存替身覆盖；
这里只守住「跟 SurrealDB 说话的方式」——两件事不能混在一处断言，否则一次失败
分不清是业务错还是查询错。

做法：把 `_q` 换成「记录 + 回放」的桩，直接看它收到了什么。
"""

import pytest

from forge.store.db_roles import RolesRepoMixin


class _RecRepo(RolesRepoMixin):
    """只记录查询、按脚本回放的仓储替身（不连 SurrealDB）。"""

    def __init__(self, responses=None):
        self.queries = []
        self._responses = list(responses or [])

    async def _q(self, query, params=None):
        self.queries.append((query, params))
        return self._responses.pop(0) if self._responses else []

    @staticmethod
    def _rid_obj(rid):
        return f"RID<{rid}>"


# ---------------------------------------------------------------------------
# id 白名单：角色 id 会拼进记录 id，必须挡住一切 SurrealQL 元字符
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [
    "", "   ", "Admin", "a-b", "a b", "roles:admin", "a;DELETE roles",
    "1abc", "_x", "角色", "a" * 65, None,
])
def test_role_rid_rejects_illegal(bad):
    with pytest.raises(ValueError):
        RolesRepoMixin.role_rid(bad)


@pytest.mark.parametrize("good", ["a", "admin", "general_doc_writer", "r1", "a" * 64])
def test_role_rid_accepts_ident(good):
    assert RolesRepoMixin.role_rid(good) == f"roles:{good}"


@pytest.mark.parametrize("bad", ["", "v 1", "v/1", "a" * 65, "../etc"])
def test_config_snapshot_rid_rejects_illegal(bad):
    with pytest.raises(ValueError):
        RolesRepoMixin.config_snapshot_rid(bad)


# ---------------------------------------------------------------------------
# 写入：UPSERT 一句话完成新建与更新；只接受闭集字段
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_save_role_upserts_and_whitelists_fields():
    repo = _RecRepo()
    await repo.save_role("general_doc_writer", {
        "label": "通用文档", "system_prompt": "你是…", "allowed_tools": ["Bash"],
        "version": 3,
        # 下面两个都不该进库：id 由 rid 决定，payload 由调用方拼进来就是越权写
        "id": "roles:hacked", "hacked": True,
    })
    query, params = repo.queries[0]
    # 用 UPSERT 而不是「先 SELECT 再决定 CREATE/UPDATE」：中间态不会被另一个写者插进来
    assert query.startswith("UPSERT $rid CONTENT $data")
    assert params["rid"] == "RID<roles:general_doc_writer>"
    data = params["data"]
    assert data["role_id"] == "general_doc_writer"
    assert data["version"] == 3
    assert "id" not in data and "hacked" not in data


@pytest.mark.asyncio
async def test_get_role_binds_record_id_as_param():
    repo = _RecRepo([[{"role_id": "admin"}]])
    rec = await repo.get_role("admin")
    assert rec == {"role_id": "admin"}
    query, params = repo.queries[0]
    # id 走参数绑定而不是拼进 SQL 文本：注入面从机制上消失
    assert "admin" not in query
    assert params["rid"] == "RID<roles:admin>"


@pytest.mark.asyncio
async def test_delete_role_missing_returns_false_without_delete():
    repo = _RecRepo([[]])  # get_role → 查无
    assert await repo.delete_role("ghost") is False
    assert len(repo.queries) == 1  # 没发出 DELETE


@pytest.mark.asyncio
async def test_delete_role_existing_issues_delete():
    repo = _RecRepo([[{"role_id": "qa"}]])
    assert await repo.delete_role("qa") is True
    assert repo.queries[-1][0].startswith("DELETE $rid")


# ---------------------------------------------------------------------------
# 配置快照：同 version 只认第一次写入（历史版本不能被后来的重取抹掉）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_config_snapshot_first_write_wins():
    repo = _RecRepo([[]])  # 第一次 get → 不存在
    assert await repo.save_config_snapshot("abc123", {"roles": {}}) is True
    assert repo.queries[-1][0].startswith("CREATE $rid CONTENT $data")

    repo2 = _RecRepo([[{"version": "abc123"}]])  # 已存在
    assert await repo2.save_config_snapshot("abc123", {"roles": {"x": 1}}) is False
    # 只查了一条，没有覆盖写：同一 version 的配置理应是同一份内容
    assert len(repo2.queries) == 1


@pytest.mark.asyncio
async def test_config_snapshot_skips_empty_version():
    repo = _RecRepo()
    assert await repo.save_config_snapshot("", {"roles": {}}) is False
    assert repo.queries == []
