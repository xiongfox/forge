"""阶段状态落库的「归类字段」回归：requirement_id / stage_id 必须由唯一写入口补齐。

背景（本轮真机冒烟发现）：`PUT /api/stage/draft/{stage}` 这类「先读后写」入口在某系统
首次落库时，state 从空字典起步（只有 status / draft_content），早期 `_persist` 只补
codebase_id，于是记录虽写入成功却成了「孤儿」——`list_states` 的
`WHERE requirement_id = $mid` 过滤不到它，导致 stale 传导 / 系统胶囊进度 / 门禁判断漏算。

这两个用例锁住：
1. `_persist` 无论调用方传什么，都补齐 requirement_id（归一化）/ stage_id / codebase_id；
2. `repair_orphan_states` 能从 record id 反推回填历史孤儿记录，且幂等（只处理缺字段的）。
"""

import asyncio

from forge.stage_store import StageStateStore


class FakeForgeDB:
    """只实现 StageStateStore 用到的三个方法，避免依赖真实 SurrealDB。"""

    def __init__(self, orphan_rows=None):
        self.orphan_rows = orphan_rows or []
        self.upserts = {}
        self.updates = []

    async def ensure_schema(self):
        return None

    async def upsert_stage_state(self, rid, data):
        self.upserts[rid] = data

    def _rid_obj(self, rid):
        return rid

    async def _q(self, query, params=None):
        if query.strip().upper().startswith("SELECT"):
            return [
                {"id": r["id"], "requirement_id": None, "stage_id": None,
                 "codebase_id": r.get("codebase_id")}
                for r in self.orphan_rows
            ]
        self.updates.append((query, params or {}))
        return []


def test_persist_stamps_owner_fields(tmp_path):
    """_persist 补齐归类字段：空 state 起步也不产生孤儿记录。"""
    db = FakeForgeDB()
    store = StageStateStore(forge_db=db, state_dir=str(tmp_path))

    # 模拟 update_draft：get_state 返回空 → 只带业务字段的 state
    async def _run():
        await store._persist(
            "abc12345", "plan",
            {"status": "draft", "draft_content": "# 规划"},
            "requirement_codebases:deadbeef",
        )

    asyncio.run(_run())

    rid = "stage_states:abc12345_plan_deadbeef"
    assert rid in db.upserts
    rec = db.upserts[rid]
    assert rec["requirement_id"] == "requirements:abc12345"  # 归一化带前缀
    assert rec["stage_id"] == "plan"
    assert rec["codebase_id"] == "requirement_codebases:deadbeef"
    assert rec["draft_content"] == "# 规划"


def test_persist_keeps_shared_record_unowned(tmp_path):
    """不传 codebase_id 时写「无系统」共享记录：codebase_id 为空串，仍带归类字段。"""
    db = FakeForgeDB()
    store = StageStateStore(forge_db=db, state_dir=str(tmp_path))

    asyncio.run(store._persist("abc12345", "research", {"status": "draft"}, None))

    rec = db.upserts["stage_states:abc12345_research"]
    assert rec["codebase_id"] == ""
    assert rec["requirement_id"] == "requirements:abc12345"
    assert rec["stage_id"] == "research"


def test_repair_orphan_states_backfills_from_record_id(tmp_path):
    """孤儿记录按 record id 反推 requirement_id / stage_id 回填，且不改其它字段。"""
    db = FakeForgeDB(orphan_rows=[
        {"id": "stage_states:abc12345_plan_deadbeef",
         "codebase_id": "requirement_codebases:deadbeef"},
    ])
    store = StageStateStore(forge_db=db, state_dir=str(tmp_path))

    fixed = asyncio.run(store.repair_orphan_states(["research", "plan", "design"]))

    assert fixed == 1
    assert len(db.updates) == 1
    _sql, params = db.updates[0]
    assert params["mid"] == "requirements:abc12345"
    assert params["sid"] == "plan"
    assert params["rid"] == "stage_states:abc12345_plan_deadbeef"


def test_repair_orphan_states_skips_unknown_stage(tmp_path):
    """record id 拆出的阶段名不在允许集合内 → 跳过（不猜），不产生写操作。"""
    db = FakeForgeDB(orphan_rows=[
        {"id": "stage_states:abc12345_weird_thing", "codebase_id": ""},
    ])
    store = StageStateStore(forge_db=db, state_dir=str(tmp_path))

    fixed = asyncio.run(store.repair_orphan_states(["research", "plan"]))

    assert fixed == 0
    assert db.updates == []


def test_repair_orphan_states_no_db_is_noop(tmp_path):
    """未配置 DB（文件兜底模式）时不做事，返回 0。"""
    store = StageStateStore(forge_db=None, state_dir=str(tmp_path))

    assert asyncio.run(store.repair_orphan_states(["plan"])) == 0
