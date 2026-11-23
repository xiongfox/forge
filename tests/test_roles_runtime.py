"""角色注册表的运行时接管：谁读库、谁不读、读失败怎么办。

这是 M4 最容易被写错的一处，故单独立文件守三条：

1. **节点侧永不读库**（B3：执行节点没有 DB 凭据）。快照带了 roles 就必须冻结，
   任何一次 sync 都是空操作——否则节点会在第一次 sync 时抛 PermissionError，
   或者更糟：悄悄拿到一份与快照不同的角色。
2. **控制面每次写库后必须能重新装载**。「已同步过」不是「不许再同步」；把两者
   混成一个标志，管理员改完人格就永远不生效（实测踩过）。
3. **装载失败不换空**。空注册表会让所有角色变空人格裸跑，比沿用旧副本更糟。
"""

import pytest

from forge.llm_client import LLMClient
from forge.stage_orchestrator import StageOrchestrator
from tests.conftest import FakeRolesDB, RolesOnlyLLM, make_orchestrator
from forge import role_service


class _BoomDB:
    """任何属性访问即失败：用来证明「节点侧一次都没碰库」。"""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        raise AssertionError(f"执行节点不应访问数据访问层：{name}")


def _control_plane_orch(db) -> StageOrchestrator:
    orch = make_orchestrator()
    orch.forge_db = db
    orch._roles_from_snapshot = False
    return orch


@pytest.fixture
def db():
    d = FakeRolesDB()
    d.roles = {
        "general_doc_writer": {
            "role_id": "general_doc_writer", "label": "通用文档",
            "system_prompt": "库里的文档人格", "allowed_tools": [],
            "version": 4, "builtin": True,
        },
        "dev_engineer": {
            "role_id": "dev_engineer", "label": "开发",
            "system_prompt": "", "allowed_tools": ["Bash"],
            "version": 1, "builtin": True,
        },
    }
    return d


def test_apply_roles_replaces_whole_registry():
    """整体替换而不是合并：删掉的角色必须真的消失，否则它还在被使用。"""
    llm = LLMClient()
    n = llm.apply_roles({"only_role": {"label": "唯一", "system_prompt": "我是唯一"}})
    assert n == 1
    assert set(llm.config) == {"only_role"}
    assert llm._system_prompt("only_role") == "我是唯一"
    assert llm._system_prompt("general_doc_writer") == ""  # 已被移除，不再回落到旧值
    # override 优先级不变
    assert llm._system_prompt("only_role", "覆盖") == "覆盖"


def test_snapshot_role_source_never_touches_db():
    orch = make_orchestrator()
    orch.forge_db = _BoomDB()
    orch._roles_from_snapshot = True
    orch.llm = RolesOnlyLLM(orch.agents_config)
    orch.llm.apply_roles({"r": {"system_prompt": "快照带来的"}})
    # 不抛：读库路径根本没进
    import asyncio
    assert asyncio.run(orch.sync_roles()) == 1
    assert orch.llm._system_prompt("r") == "快照带来的"


def test_control_plane_sync_loads_from_db(db):
    import asyncio
    orch = _control_plane_orch(db)
    assert asyncio.run(orch.sync_roles()) == 2
    assert orch.llm._system_prompt("general_doc_writer") == "库里的文档人格"
    assert orch.role_ids() == {"general_doc_writer", "dev_engineer"}


def test_control_plane_resync_picks_up_later_changes(db):
    """回归：把「已同步」当「不许再同步」，管理员改完人格就永远不生效。"""
    import asyncio
    orch = _control_plane_orch(db)
    asyncio.run(orch.sync_roles())
    db.roles["general_doc_writer"]["system_prompt"] = "改过的人格"
    db.roles["general_doc_writer"]["version"] = 5
    asyncio.run(orch.sync_roles())
    assert orch.llm._system_prompt("general_doc_writer") == "改过的人格"


def test_empty_registry_keeps_current_roles(db):
    """空注册表不换：换成空等于把全部角色变「无系统消息裸跑」。"""
    import asyncio
    orch = _control_plane_orch(db)
    asyncio.run(orch.sync_roles())
    before = dict(orch.llm.config)
    db.roles.clear()
    asyncio.run(orch.sync_roles())
    assert orch.llm.config == before


def test_db_failure_keeps_current_roles():
    import asyncio

    class BrokenDB:
        async def count_roles(self):
            raise RuntimeError("db down")

        async def list_roles(self):
            raise RuntimeError("db down")

    orch = make_orchestrator()
    orch.forge_db = BrokenDB()
    orch._roles_from_snapshot = False
    before = dict(orch.llm.config)
    assert asyncio.run(orch.sync_roles(seed=True)) == len(before)
    assert orch.llm.config == before  # 沿用种子文件，不抛也不清空


def test_seed_then_load_roundtrip(db):
    """seed=True 时先播种：空表 + 种子文件 → 一次 sync 就能拿到真实角色。"""
    import asyncio
    empty = FakeRolesDB()
    orch = _control_plane_orch(empty)
    assert asyncio.run(orch.sync_roles(seed=True)) == len(role_service.load_roles())
    assert orch.role_ids() >= {"general_doc_writer", "dev_engineer"}
