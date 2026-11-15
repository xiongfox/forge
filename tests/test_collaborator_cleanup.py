"""协作人「写入规范化 / 删除账号级联清理」回归测试。

修复的缺陷：账号删除后（或历史脏数据里）需求 collaborators 会残留无效 id，
前端协作人多选框只按 users 表渲染按钮，这类 id 既看不见也点不掉 →「无法删除协作人员」。
"""
import forge.api.requirements as req_mod
from forge.store.db_requirements import RequirementsRepoMixin


class FakeUserDB:
    def __init__(self, users):
        self.users = users

    async def list_users(self):
        return [dict(u) for u in self.users]

    async def get_user_by_username(self, username):
        return next((dict(u) for u in self.users if u["username"] == username), None)


class NoUsersDB:
    """没有 list_users 的测试替身：helper 应降级为原样写入，不阻断创建 / 保存。"""


async def test_sanitize_keeps_valid_resolves_bare_username_drops_deleted(monkeypatch):
    monkeypatch.setattr(req_mod, "db", FakeUserDB([
        {"id": "users:alice", "username": "alice"},
        {"id": "users:admin", "username": "admin"},
    ]))
    out = await req_mod._sanitize_collaborators(
        ["users:alice", "admin", "users:deleted", "users:alice", "  "])
    # 裸用户名自愈为 record id；已删除账号被丢弃；重复项去重；顺序保持
    assert out == ["users:alice", "users:admin"]


async def test_sanitize_empty_list_stays_empty(monkeypatch):
    """移除全部协作人必须能落库为空数组，不能被当成「不更新」。"""
    monkeypatch.setattr(req_mod, "db", FakeUserDB([{"id": "users:alice", "username": "alice"}]))
    assert await req_mod._sanitize_collaborators([]) == []
    assert await req_mod._sanitize_collaborators(None) is None


async def test_sanitize_degrades_without_user_list(monkeypatch):
    monkeypatch.setattr(req_mod, "db", NoUsersDB())
    assert await req_mod._sanitize_collaborators(["users:x", "admin"]) == ["users:x", "admin"]


class FakeStore(RequirementsRepoMixin):
    def __init__(self, records):
        self.records = records
        self.updates = []

    async def _q(self, query, params=None):
        if query.startswith("SELECT"):
            return [dict(r) for r in self.records]
        self.updates.append((query, params))
        return []

    def _rid_obj(self, rid):
        return rid


async def test_remove_collaborator_everywhere_cleans_both_id_forms():
    store = FakeStore([
        {"id": "requirements:r1", "collaborators": ["users:gone", "users:keep"]},
        {"id": "requirements:r2", "collaborators": ["gone"]},          # 历史裸 id
        {"id": "requirements:r3", "collaborators": ["users:keep"]},    # 不受影响
    ])
    assert await store.remove_collaborator_everywhere("users:gone") == 2
    assert [u[1]["next"] for u in store.updates] == [["users:keep"], []]
