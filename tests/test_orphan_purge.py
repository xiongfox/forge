"""悬空需求级记录的清理 + 裸 id 归一化回归。

两处历史缺口：
1. 需求删除时只删主体，阶段状态 / 代码库绑定 / 覆盖层 / 评审记录留在库里。需求 id
   是这些子表唯一的归属入口，主体一消失就再没有查询能命中它们 → 永久垃圾
   （本机曾积下 77 条 stage_states）。
2. `ForgeDB.delete_requirement` / `update_requirement` 直接把入参当 record id 用，
   而前置鉴权走 `get_requirement`（内部已 norm_mid）——裸 id 能通过鉴权、却在写路径
   被 safe_rid 判非法，表现为「读得到、删不掉/改不了」。

用例锁住：级联清理只在「归属需求已不存在（或就是目标需求）」时删、需求集合异常为空
时必须整体放弃（安全阀）、裸 id 在写路径被补全为 `requirements:<id>`。
"""

import asyncio

from forge.stage_store import ForgeDB, StageStateStore


class FakeForgeDB:
    """只实现清理路径用到的方法，行为贴近 SurrealDB 2.x 的返回形态。"""

    def __init__(self, requirements=None, tables=None):
        # requirements: ["requirements:alive01"]
        self.requirements = list(requirements or [])
        # tables: {表名: [(record_id, requirement_id 或 None)]}
        self.tables = {k: list(v) for k, v in (tables or {}).items()}
        self.deleted = []
        self.updates = []
        self.rid_requests = []

    async def ensure_schema(self):
        return None

    def _rid_obj(self, rid):
        self.rid_requests.append(rid)
        return rid

    async def _q(self, query, params=None):
        params = params or {}
        q = query.strip()
        if q.startswith("SELECT id FROM requirements"):
            return [{"id": r} for r in self.requirements]
        if q.startswith("SELECT id, requirement_id FROM type::table"):
            table = params["t"]
            return [
                {"id": rid, "requirement_id": owner}
                for rid, owner in self.tables.get(table, [])
            ]
        if q.startswith("SELECT * FROM $rid"):
            rid = params.get("rid")
            return [{"id": rid, "name": rid}] if rid in self.requirements else []
        if q.startswith("UPDATE"):
            self.updates.append((q, params))
            return []
        if q.startswith("DELETE"):
            rid = params.get("rid")
            self.deleted.append(rid)
            for table, rows in self.tables.items():
                self.tables[table] = [(r, o) for (r, o) in rows if r != rid]
            return []
        return []


def _store(db):
    return StageStateStore(forge_db=db)


def test_purge_removes_only_dangling_records():
    """归属需求已不存在 → 删；归属需求仍在 → 保留；无归属字段按 record id 反推。"""
    db = FakeForgeDB(
        requirements=["requirements:alive01"],
        tables={
            "stage_states": [
                ("stage_states:alive01_plan", "requirements:alive01"),
                ("stage_states:gone001_plan", "requirements:gone001"),
                # 字段缺失：从 record id 反推 mid=gone002 → 悬空
                ("stage_states:gone002_design_cb01", None),
            ],
            "requirement_codebases": [
                ("requirement_codebases:gone003_a", "requirements:gone003"),
            ],
            "review_findings": [
                ("review_findings:gone004", "gone004"),  # 早期裸 id 口径
            ],
        },
    )

    removed = asyncio.run(_store(db).purge_orphan_requirement_records())

    assert removed == {
        "stage_states": 2,
        "requirement_codebases": 1,
        "review_findings": 1,
    }
    assert sorted(db.deleted) == [
        "requirement_codebases:gone003_a",
        "review_findings:gone004",
        "stage_states:gone001_plan",
        "stage_states:gone002_design_cb01",
    ]


def test_purge_aborts_when_no_requirements():
    """安全阀：需求表异常为空时不得清理（否则全部阶段产出会被一次删光）。"""
    db = FakeForgeDB(
        requirements=[],
        tables={"stage_states": [("stage_states:any001_plan", "requirements:any001")]},
    )

    assert asyncio.run(_store(db).purge_orphan_requirement_records()) == {}
    assert db.deleted == []


def test_purge_target_requirement_removes_all_of_it():
    """指定需求 → 删该需求的全部需求级记录，即使该需求仍然存在（需求删除级联）。"""
    db = FakeForgeDB(
        requirements=["requirements:alive01", "requirements:alive02"],
        tables={
            "stage_states": [
                ("stage_states:alive01_plan", "requirements:alive01"),
                ("stage_states:alive02_plan", "requirements:alive02"),
            ],
        },
    )

    removed = asyncio.run(_store(db).purge_orphan_requirement_records("alive01"))

    assert removed == {"stage_states": 1}
    assert db.deleted == ["stage_states:alive01_plan"]


def test_purge_no_db_is_noop(tmp_path):
    """文件兜底模式不做事：数据按需求目录隔离，删需求不会留下可枚举的孤儿。"""
    store = StageStateStore(forge_db=None, state_dir=str(tmp_path))

    assert asyncio.run(store.purge_orphan_requirement_records()) == {}


def test_delete_requirement_normalizes_bare_id():
    """裸 id（无 requirements: 前缀）在删除路径被补全，不再被 safe_rid 判非法。"""
    db = FakeForgeDB()
    # 把真实写路径方法绑到假对象上：既走真实 norm_mid 逻辑，又不碰真实数据库
    db.delete_requirement = ForgeDB.delete_requirement.__get__(db)

    asyncio.run(db.delete_requirement("abc12345"))

    assert db.rid_requests == ["requirements:abc12345"]
    assert db.deleted == ["requirements:abc12345"]


def test_update_requirement_normalizes_bare_id():
    """更新路径同理：裸 id 能查到（get_requirement 内部归一化）就必须也能写。"""
    db = FakeForgeDB(requirements=["requirements:abc12345"])
    db.update_requirement = ForgeDB.update_requirement.__get__(db)
    db.get_requirement = ForgeDB.get_requirement.__get__(db)

    rec = asyncio.run(db.update_requirement("abc12345", title="新标题"))

    assert rec["id"] == "requirements:abc12345"
    assert db.rid_requests[0] == "requirements:abc12345"
    assert db.updates[0][1]["rid"] == "requirements:abc12345"


def test_forge_db_rid_obj_rejects_malformed_id():
    """对照：未归一化的畸形 id 仍应被 safe_rid 拦住（归一化不是放开校验）。"""
    try:
        ForgeDB._rid_obj("abc12345")
    except ValueError as e:
        assert "非法的 record id" in str(e)
    else:  # pragma: no cover - 防御性断言
        raise AssertionError("裸 id 未经 norm_mid 时不应通过 safe_rid")
