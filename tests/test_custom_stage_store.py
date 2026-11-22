"""自定义阶段存储层：SurrealDB 保留字段 `id` 的写入 / 读取契约。

真实故障：流程编排页「新建阶段」保存 500 —— `save_custom_stage` 把业务阶段 id
（`diag_probe`）塞进 CONTENT 的 `id` 字段，而记录身份已由 `$rid` 指定，SurrealDB
报 `Found 'diag_probe' for the id field, but a specific record has been specified`。

通用内存桩（tests/conftest.py::MemoryForgeDB）直接保存传入 dict，不会模拟这个约束，
所以既有 pipeline 用例全绿、真实链路必挂。本文件在 `_q` 出口上断言落库参数，
守住「写不带 id / 读回填 id」这条契约。
"""

import pytest

from forge.store.db_core import ForgeDBCore
from forge.store.db_prompts import PromptsRepoMixin

REQ = "requirements:4747aada"
STAGE = "diag_probe"
RID = f"requirement_custom_stages:4747aada_{STAGE}"


class _FakeDB:
    """最小的 db.query 替身：按记录列表回放。"""

    def __init__(self, records):
        self.records = records

    async def query(self, query, params=None):
        return [{"result": self.records}]


class _CaptureRepo(PromptsRepoMixin):
    """只捕获查询参数，不连 DB；_rid_obj 走真实白名单校验。"""

    _rid_obj = staticmethod(ForgeDBCore._rid_obj)

    def __init__(self, records=None):
        self.calls = []
        self.records = records or []

    async def _q(self, query, params=None):
        self.calls.append((query, params or {}))
        # SDK 对 `SELECT * FROM $rid` 返回扁平列表；多语句 query 才包 result
        if query.startswith("SELECT"):
            return list(self.records)
        return []

    async def _exec(self, fn):
        return await fn(_FakeDB(self.records))


@pytest.mark.asyncio
async def test_save_custom_stage_strips_reserved_id_field():
    """写库参数里不得出现 `id`；阶段 id 只落 stage_id，返回给调用方时回填。"""
    repo = _CaptureRepo()
    saved = await repo.save_custom_stage(
        REQ, {"id": STAGE, "name": "诊断探针", "acceptance": ["至少一条"]})

    query, params = repo.calls[-1]
    assert query == "UPSERT $rid CONTENT $data"
    assert "id" not in params["data"], "SurrealDB 的 id 是保留字段，不能随 CONTENT 写入"
    assert params["data"]["stage_id"] == STAGE
    assert params["data"]["requirement_id"] == REQ
    assert str(params["rid"].id).endswith(STAGE)
    # 返回值是给上层用的视图，仍带业务 id
    assert saved["id"] == STAGE
    assert saved["stage_id"] == STAGE


@pytest.mark.asyncio
async def test_read_paths_restore_business_id_from_stage_id():
    """SELECT 回来的 id 是 RecordID 对象，三个读口都要还原成业务阶段 id。"""
    record = {
        "id": RID,
        "stage_id": STAGE,
        "name": "诊断探针",
        "requirement_id": REQ,
    }
    repo = _CaptureRepo([record])

    one = await repo.get_custom_stage(REQ, STAGE)
    assert one["id"] == STAGE
    assert isinstance(one["id"], str)

    by_req = await repo.list_custom_stages(REQ)
    assert [d["id"] for d in by_req] == [STAGE]

    all_stages = await repo.list_all_custom_stages()
    assert [d["id"] for d in all_stages] == [STAGE]

    # 原记录未被就地改写（DB 结果可能被多处复用）
    assert record["id"] == RID


@pytest.mark.asyncio
async def test_roundtrip_of_save_then_read_keeps_stage_id():
    """保存后的记录形态（无 id 字段 + stage_id）读回来仍能被上层当阶段用。"""
    repo = _CaptureRepo()
    saved = await repo.save_custom_stage(REQ, {"id": STAGE, "name": "诊断探针"})
    # 模拟 SurrealDB：CONTENT 里没有 id → 只回 RecordID 形式的 id
    repo.records = [{
        "id": RID,
        **{k: v for k, v in saved.items() if k != "id"},
    }]
    got = await repo.get_custom_stage(REQ, STAGE)
    assert got["id"] == STAGE
    assert got["name"] == "诊断探针"
