"""需求生命周期回归：关闭 ≠ 归档、软删可恢复、主列表/摘要过滤归档。

背景：一次产品改进把 `DELETE /api/requirements/{id}` 从物理删除改成默认软删
（status=archived），并加了回收站与重开入口。这类改动最容易出现三种回归：
1. 列表 SQL / API 忘记过滤归档 → "已删除"需求仍在主列表；
2. 关闭复用归档路径 → 关闭后需求消失，且无法重开；
3. 恢复只改状态、不清关闭原因 → 回收站文案残留，用户误以为还没恢复。

本文件分两层锁定：API 层（行为契约）+ Repo 层（真正写进 SurrealDB 的 MERGE 内容）。
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import forge.api.requirements as req_mod
from forge.store.db_requirements import RequirementsRepoMixin


RID = "requirements:life1"


def _request(role="admin"):
    r = Request({
        "type": "http", "method": "DELETE", "path": "/", "scheme": "http",
        "headers": [], "query_string": b"", "server": ("test", 80),
        "client": ("test", 123),
    })
    r.state.user = {"id": "users:tester", "role": role}
    return r


class FakeDB:
    """内存替身：与真实 Repo 的归档/恢复语义保持一致。"""

    def __init__(self):
        self.records = {
            RID: {
                "id": RID, "name": "原始标题", "content": "原始正文",
                "collaborators": [], "status": "open",
                "closed_reason": None, "closed_at": None,
            }
        }
        self.deleted = []

    async def get_requirement(self, rid):
        rec = self.records.get(rid)
        return dict(rec) if rec else None

    async def list_requirements(self):
        return [dict(r) for r in self.records.values()
                if r.get("status") != "archived"]

    async def list_archived_requirements(self):
        return [dict(r) for r in self.records.values()
                if r.get("status") == "archived"]

    async def archive_requirement(self, rid, reason=None):
        rec = self.records[rid]
        rec.update({"status": "archived", "closed_reason": reason,
                    "closed_at": "now", "updated_at": "now"})
        return dict(rec)

    async def update_requirement(self, rid, **kwargs):
        rec = self.records[rid]
        for k, v in kwargs.items():
            if v is not None:
                rec[k] = v
        if kwargs.get("status") == "open":
            rec["closed_reason"] = None
            rec["closed_at"] = None
        return dict(rec)

    async def delete_requirement(self, rid):
        self.deleted.append(rid)
        self.records.pop(rid, None)
        return True


async def _allow(*args, **kwargs):
    return None


@pytest.fixture
def fake_db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(req_mod, "db", fake)
    # 访问权在这个文件里单独测；此处只锁生命周期行为本身
    monkeypatch.setattr(req_mod, "_require_requirement_access", _allow)
    monkeypatch.setattr(req_mod, "_require_admin", lambda *a, **k: None)
    monkeypatch.setattr(
        req_mod.state, "purge_orphan_requirement_records", _purged, raising=False)

    async def _no_custom_stages():
        return None

    monkeypatch.setattr(req_mod.orchestrator, "refresh_custom_stages",
                        _no_custom_stages, raising=False)
    return fake


async def _purged(rid):
    return {"stages": 1}


async def test_delete_default_soft_archives_and_hides_from_main_list(fake_db):
    res = await req_mod.delete_requirement(RID, _request(), permanent=False, reason="不再需要")
    assert res["success"] is True and res["archived"] is True
    assert res["status"] == "archived"
    assert res["closed_reason"] == "不再需要"
    assert fake_db.deleted == [], "默认删除必须软删，不能物理删"
    assert await fake_db.list_requirements() == [], "归档后主列表必须不可见"
    archived = await fake_db.list_archived_requirements()
    assert [r["id"] for r in archived] == [RID]
    assert archived[0]["closed_reason"] == "不再需要"


async def test_restore_brings_back_and_clears_reason(fake_db):
    await req_mod.delete_requirement(RID, _request(), permanent=False, reason="误删")
    res = await req_mod.restore_requirement(RID, _request())
    assert res["restored"] is True and res["status"] == "open"
    rec = await fake_db.get_requirement(RID)
    assert rec["closed_reason"] is None, "恢复后不能残留归档原因"
    assert len(await fake_db.list_requirements()) == 1
    assert await fake_db.list_archived_requirements() == []


async def test_close_keeps_title_content_and_reopen_clears_reason(fake_db):
    closed = await req_mod.update_requirement(
        RID, req_mod.UpdateRequirementReq(status="closed", closed_reason="已上线"),
        _request())
    req = closed["requirement"]
    assert req["name"] == "原始标题" and req["content"] == "原始正文", \
        "关闭只改状态，不能把列表里没带的标题/正文清空"
    assert req["status"] == "closed" and req["closed_reason"] == "已上线"
    assert len(await fake_db.list_requirements()) == 1, "关闭的需求仍在主列表"

    reopened = await req_mod.update_requirement(
        RID, req_mod.UpdateRequirementReq(status="open"), _request())
    assert reopened["requirement"]["status"] == "open"
    assert reopened["requirement"]["closed_reason"] is None


async def test_permanent_delete_requires_admin(monkeypatch, fake_db):
    # 恢复真实的管理员守卫：非 admin 不得物理删除
    from forge.api import deps
    monkeypatch.setattr(req_mod, "_require_admin", deps._require_admin)
    with pytest.raises(HTTPException) as e:
        await req_mod.delete_requirement(RID, _request(role="member"), permanent=True)
    assert e.value.status_code in (403, 401)
    assert fake_db.deleted == [], "越权请求不能碰数据"


async def test_permanent_delete_as_admin_removes_record(fake_db):
    res = await req_mod.delete_requirement(RID, _request(), permanent=True)
    assert res["archived"] is False and res["purged"]
    assert fake_db.deleted == [RID]
    assert await fake_db.get_requirement(RID) is None


async def test_summary_excludes_archived(monkeypatch, fake_db):
    async def fake_list_states(rid):
        return {}

    async def fake_pipeline(rid):
        return {"order": [], "custom": [], "disabled": [], "stages": {}}

    monkeypatch.setattr(req_mod.state, "list_states", fake_list_states, raising=False)
    monkeypatch.setattr(req_mod.orchestrator, "effective_pipeline", fake_pipeline, raising=False)
    await req_mod.delete_requirement(RID, _request(), permanent=False, reason="归档")
    out = await req_mod.requirements_summary(_request())
    assert out["summaries"] == [], "归档需求不能进侧栏进度汇总"


def test_archived_route_registered_before_dynamic_id():
    paths = [getattr(r, "path", None) for r in req_mod.router.routes]
    assert "/api/requirements/archived" in paths
    assert paths.index("/api/requirements/archived") < paths.index(
        "/api/requirements/{requirement_id}"
    ), "静态 archived 路由必须排在动态 id 前，否则 'archived' 会被当 id 捕获"


# ---- Repo 层：真正写入 SurrealDB 的内容 ----------------------------------

class _QueryRecorder:
    def query(self, sql):
        return sql


class RecordingRepo(RequirementsRepoMixin):
    """只记录写库语句，不连 DB。get_requirement 由子类给返回值。"""

    def __init__(self):
        self.calls = []

    async def _exec(self, fn):
        sql = fn(_QueryRecorder())
        self.calls.append((sql, {}))
        return []

    async def _q(self, sql, params=None):
        self.calls.append((sql, params or {}))
        return []

    @staticmethod
    def _rid_obj(rid):
        return rid

    async def get_requirement(self, requirement_id):
        return {"id": requirement_id, "name": "原始标题", "status": "open"}


@pytest.mark.asyncio
async def test_repo_close_reopen_controls_reason_and_timestamp():
    repo = RecordingRepo()
    await repo.update_requirement(RID, status="closed", closed_reason="完成")
    data = repo.calls[-1][1]["data"]
    assert data["status"] == "closed" and data["closed_reason"] == "完成"
    assert data["closed_at"], "关闭要记时间"

    repo.calls.clear()
    await repo.update_requirement(RID, status="open")
    data = repo.calls[-1][1]["data"]
    assert data["closed_reason"] is None and data["closed_at"] is None, \
        "重开必须清掉关闭痕迹，不能让 UI 继续显示旧原因"


@pytest.mark.asyncio
async def test_repo_archive_does_not_delete_and_keeps_reason():
    repo = RecordingRepo()
    await repo.archive_requirement(RID, reason="误建")
    sql, params = repo.calls[-1]
    assert "UPDATE" in sql and "MERGE" in sql and "DELETE" not in sql
    data = params["data"]
    assert data["status"] == "archived"
    assert data["closed_reason"] == "误建" and data["archived_at"]


@pytest.mark.asyncio
async def test_repo_list_filters_archived_at_sql_level():
    repo = RecordingRepo()
    await repo.list_requirements()
    sql = repo.calls[-1][0]
    assert "status != 'archived'" in sql, \
        "过滤必须下推到 SQL，不能只靠 API 层过滤（其它消费方会漏）"

    repo.calls.clear()
    await repo.list_archived_requirements()
    sql = repo.calls[-1][0]
    assert "status = 'archived'" in sql
