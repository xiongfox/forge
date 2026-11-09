"""G13 StorageBackend 契约测试：文件 / SurrealDB 两实现行为一致。

锁住：save→get round-trip、list 复合键、历史「无系统」共享记录回落、
delete 跳过虚拟阶段、Surreal 的 fail-closed（DB 失败上抛而非静默落文件）、
schema 一次性初始化缓存（多次 I/O 只跑一次 ensure_schema）。
"""

import asyncio
import pytest

from forge.store.backend import FileStorageBackend, SurrealStorageBackend
from forge.store.common import norm_mid
from forge.store.db_core import ForgeDBCore


class FakeForgeDB:
    """最小 SurrealDB 替身：按 rid 存记录，支持 list / delete / ensure_schema 计数。"""

    def __init__(self):
        self.records = {}
        self.schema_called = 0
        self.deletes = []

    async def ensure_schema(self):
        self.schema_called += 1

    async def upsert_stage_state(self, rid, data):
        self.records[rid] = dict(data)

    async def get_stage_state(self, rid):
        return self.records.get(rid)

    async def list_stage_states(self, requirement_id):
        mid = norm_mid(requirement_id)
        out = {}
        for _rid, rec in self.records.items():
            if rec.get("requirement_id") == mid:
                out[(rec.get("stage_id"), rec.get("codebase_id") or "")] = rec
        return out

    def _rid_obj(self, rid):
        return rid

    async def _q(self, query, params=None):
        self.deletes.append((query, params or {}))
        return []


class FailingForgeDB:
    """ensure_schema 必失败的替身，用于验证 fail-closed。"""

    async def ensure_schema(self):
        raise ConnectionError("SurrealDB unreachable")


def _state(status="draft", stage="plan", cb=""):
    return {
        "status": status,
        "draft_content": "# x",
        "requirement_id": "requirements:abc",
        "stage_id": stage,
        "codebase_id": cb,
    }


# ---- FileStorageBackend ----
def test_file_roundtrip_and_list(tmp_path):
    b = FileStorageBackend(state_dir=str(tmp_path))
    asyncio.run(b.save_stage_state("abc", "plan", _state()))
    got = asyncio.run(b.get_stage_state("abc", "plan"))
    assert got["draft_content"] == "# x"
    alls = asyncio.run(b.list_stage_states("abc"))
    assert ("plan", "") in alls


def test_file_legacy_nosystem_fallback(tmp_path):
    b = FileStorageBackend(state_dir=str(tmp_path))
    asyncio.run(b.save_stage_state("abc", "research", _state(stage="research")))
    # 以某系统视角读取，应回落到历史无系统共享记录
    got = asyncio.run(b.get_stage_state("abc", "research", "requirement_codebases:cb1"))
    assert got is not None


def test_file_delete_except_keeps_virtual(tmp_path):
    b = FileStorageBackend(state_dir=str(tmp_path))
    for sid in ("research", "plan", "interaction_ledger"):
        asyncio.run(b.save_stage_state("abc", sid, _state(stage=sid, cb="")))
    removed = asyncio.run(b.delete_stage_states("abc", ("interaction_ledger",)))
    assert removed == 2  # research + plan 删除，虚拟阶段 interaction_ledger 保留
    assert asyncio.run(b.get_stage_state("abc", "interaction_ledger")) is not None


# ---- SurrealStorageBackend ----
def test_surreal_roundtrip_and_list():
    db = FakeForgeDB()
    b = SurrealStorageBackend(db)
    asyncio.run(b.save_stage_state("abc", "plan", _state()))
    got = asyncio.run(b.get_stage_state("abc", "plan"))
    assert got["draft_content"] == "# x"
    alls = asyncio.run(b.list_stage_states("abc"))
    assert ("plan", "") in alls


def test_forge_db_schema_cache_short_circuits():
    """ForgeDBCore.ensure_schema 已就绪时直接返回，不重连（G13 下沉的缓存）。"""
    db = ForgeDBCore()
    db._schema_ready = True
    # 不抛连接错误（不真正连 DB），直接返回 —— 锁住缓存短路
    asyncio.run(db.ensure_schema())


def test_surreal_legacy_nosystem_fallback():
    db = FakeForgeDB()
    b = SurrealStorageBackend(db)
    asyncio.run(b.save_stage_state("abc", "research", _state(stage="research")))
    got = asyncio.run(b.get_stage_state("abc", "research", "requirement_codebases:cb1"))
    assert got is not None


def test_surreal_delete_except_keeps_virtual():
    db = FakeForgeDB()
    b = SurrealStorageBackend(db)
    for sid in ("research", "plan", "interaction_ledger"):
        asyncio.run(b.save_stage_state("abc", sid, _state(stage=sid, cb="")))
    removed = asyncio.run(b.delete_stage_states("abc", ("interaction_ledger",)))
    assert removed == 2
    assert len(db.deletes) == 1  # 一次 DELETE 语句


def test_surreal_fail_closed_on_db_error():
    db = FailingForgeDB()
    b = SurrealStorageBackend(db)
    with pytest.raises(RuntimeError):
        asyncio.run(b.get_stage_state("abc", "plan"))
