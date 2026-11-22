"""内置管理员种子：`ensure_admin` 只在该库「一个用户都没有」时创建 admin / admin123。

为什么单独锁：这是开源版首次启动唯一的登录入口——种子写错（默认值被改、非空库也建、
用户名/口令没落到 create_user）都会让新部署直接登不进去，而其他测试全绿也发现不了。

不连真实 SurrealDB：`ensure_admin` 只依赖 `count_users` / `create_user` 两个方法，
用混入的子类覆盖它们即可覆盖全部分支（库层查询由 test_store_* 单独覆盖）。
"""

import inspect

import pytest

from forge.store.db_users import UsersRepoMixin


class _Repo(UsersRepoMixin):
    """只覆盖 ensure_admin 依赖的两个方法，其余走 Mixin 原实现（不会被调用）。"""

    def __init__(self, existing: int = 0):
        self._existing = existing
        self.created = []

    async def count_users(self) -> int:
        return self._existing

    async def create_user(self, username, password, display_name="", role="member"):
        self.created.append({
            "username": username, "password": password,
            "display_name": display_name, "role": role,
        })
        return {"username": username, "role": role}


@pytest.mark.asyncio
async def test_seeds_admin_when_no_users():
    """空库：创建 admin / admin123，角色必须是 admin（否则登录后没有管理权限）。"""
    repo = _Repo(existing=0)
    assert await repo.ensure_admin() is True
    assert repo.created == [{
        "username": "admin", "password": "admin123",
        "display_name": "管理员", "role": "admin",
    }]


@pytest.mark.asyncio
async def test_skips_when_any_user_exists():
    """非空库：返回 False 且不建号——绝不覆盖已部署环境的管理员。"""
    repo = _Repo(existing=3)
    assert await repo.ensure_admin() is False
    assert repo.created == []


@pytest.mark.asyncio
async def test_honors_custom_credentials():
    """FORGE_ADMIN_USER / FORGE_ADMIN_PASSWORD 覆盖时按传入值建号，角色仍为 admin。"""
    repo = _Repo(existing=0)
    assert await repo.ensure_admin("ops", "s3cret-pass") is True
    assert repo.created[0]["username"] == "ops"
    assert repo.created[0]["password"] == "s3cret-pass"
    assert repo.created[0]["role"] == "admin"


def test_default_credentials_are_admin_admin123():
    """默认形参是开源文档承诺的 admin / admin123，改动此处必须同步 README 与 .env.example。"""
    sig = inspect.signature(UsersRepoMixin.ensure_admin)
    assert sig.parameters["username"].default == "admin"
    assert sig.parameters["password"].default == "admin123"
