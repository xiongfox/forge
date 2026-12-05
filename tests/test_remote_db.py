"""RemoteForgeDB：执行期「读快照 / 写缓冲 / 不出网」的契约测试。

为什么这些用例重要：执行链（runners / build_sandbox / ledger / repo_state）一行不改，
全靠这个适配器的行为与 `ForgeDB` 对齐。一旦「读 miss 静默回落」或「写直接出网」，
故障不会在本地炸，而会在服务端表现为「同一次运行产出由两版配置拼成」这种事后
无法解释的现象。
"""

import pytest

from forge.remote_db import RemoteForgeDB, RemoteRunStore, SnapshotMiss
from forge.stage_store import StageStateStore
from forge.store.backend import stage_state_rid
from forge.store.common import review_findings_rid, review_scope_rid

REQ = "requirements:req1"
CB = "requirement_codebases:cb1"


def _snapshot(**over) -> dict:
    snap = {
        "execution_id": "exec1",
        "requirement_id": REQ,
        "config_version": "v-abc",
        "requirement": {"id": REQ, "name": "需求一", "content": "正文"},
        "bindings": [{"id": CB, "name": "订单系统", "git_url": "g", "branch": "main"}],
        "states": [
            {"stage_id": "requirement_research", "codebase_id": "",
             "state": {"stage_id": "requirement_research", "status": "confirmed",
                       "confirmed_content": "调研结论"}},
            {"stage_id": "product_design", "codebase_id": "cb1",
             "state": {"stage_id": "product_design", "status": "draft",
                       "draft_content": "设计草稿", "codebase_id": "cb1"}},
        ],
        "overrides": {"product_design": {"provider": "p1"}},
        "custom_stages": [{"id": "diag_probe", "label": "探针"}],
        "templates": {"product_design": {"stage_id": "product_design"}},
        "review": {
            "findings": {review_findings_rid(REQ): {
                "content_hash": "h1",
                "findings": [{"id": "f1", "severity": "high", "fix_status": None}]}},
            "scope": {review_scope_rid(REQ, None): {"confirmed": True}},
        },
        "params": {},
    }
    snap.update(over)
    return snap


@pytest.fixture
def remote():
    return RemoteForgeDB(_snapshot(), local_paths={"cb1": "/Users/me/work/oms"})


# ---------------------------------------------------------------------------
# 读：命中快照
# ---------------------------------------------------------------------------
async def test_media_reads_snapshot_and_never_writes_back():
    """素材清单随快照下发：节点只读，save 返回 None 让调用方跳过。

    抓取与落库都在控制面完成（`/api/media/<id>` 先查 `media_assets` 再读文件），
    节点自己抓的图既没有入库记录、前端也取不到。
    """
    db = RemoteForgeDB(_snapshot(media=[{"asset_id": "a1", "width": 800, "height": 600}]))
    assert [m["asset_id"] for m in await db.list_media(REQ)] == ["a1"]
    assert await db.save_media({"asset_id": "a2"}) is None
    # 写不落库，也不污染只读清单
    assert [m["asset_id"] for m in await db.list_media(REQ)] == ["a1"]


async def test_reads_hit_snapshot(remote):
    req = await remote.get_requirement(REQ)
    assert req["name"] == "需求一"

    binds = await remote.list_codebase_bindings(REQ)
    assert len(binds) == 1
    # 本地路径由节点注入，快照本身不含（B4）
    assert binds[0]["local_path"] == "/Users/me/work/oms"

    assert (await remote.list_stage_overrides(REQ))["product_design"]["provider"] == "p1"
    assert (await remote.get_stage_override(REQ, "product_design"))["provider"] == "p1"
    assert (await remote.get_stage_override(REQ, "nope")) is None
    assert [c["id"] for c in await remote.list_custom_stages(REQ)] == ["diag_probe"]
    assert (await remote.get_stage_template("product_design"))["stage_id"] == "product_design"


async def test_state_reads_by_rid_and_by_composite_key(remote):
    rid = stage_state_rid(REQ, "requirement_research", None)
    rec = await remote.get_stage_state(rid)
    assert rec["confirmed_content"] == "调研结论"

    # 未跑过的阶段返回 None（「还没跑」是正常态，不是快照缺失）
    assert await remote.get_stage_state(stage_state_rid(REQ, "review", None)) is None

    states = await remote.list_stage_states(REQ)
    assert set(states) == {("requirement_research", ""), ("product_design", "cb1")}


async def test_reads_are_copies(remote):
    """读出来的对象被调用方改动，不能污染快照（否则一次运行会读到上一步的脏数据）。"""
    rec = await remote.get_requirement(REQ)
    rec["name"] = "改坏了"
    assert (await remote.get_requirement(REQ))["name"] == "需求一"


async def test_missing_requirement_raises(remote):
    with pytest.raises(SnapshotMiss):
        await remote.get_requirement("requirements:other")


async def test_bindings_scoped_to_requirement(remote):
    assert await remote.list_codebase_bindings("requirements:other") == []


# ---------------------------------------------------------------------------
# 写：全部进缓冲，collect 一次交出
# ---------------------------------------------------------------------------
async def test_writes_are_buffered_until_collect(remote):
    assert remote.has_writes() is False
    rid = stage_state_rid(REQ, "product_design", "cb1")
    await remote.upsert_stage_state(rid, {"stage_id": "product_design",
                                         "codebase_id": "cb1",
                                         "requirement_id": REQ,
                                         "status": "draft",
                                         "draft_content": "新一轮草稿"})
    assert remote.has_writes() is True
    writes = remote.collect()
    assert list(writes["stage_states"]) == [rid]
    assert writes["stage_states"][rid]["draft_content"] == "新一轮草稿"


async def test_run_records_deduped_by_attempt(remote):
    store = RemoteRunStore(remote)
    await store.upsert_run({"attempt_no": "a1", "status": "running"})
    await store.upsert_run({"attempt_no": "a1", "status": "done", "outcome": "success"})
    runs = remote.collect()["runs"]
    assert len(runs) == 1 and runs[0]["status"] == "done"


async def test_review_findings_patch_roundtrip(remote):
    await remote.patch_review_finding(REQ, "f1", {"fix_status": "fixed"})
    doc = await remote.get_review_findings(REQ)
    assert doc["findings"][0]["fix_status"] == "fixed"
    assert remote.collect()["review_findings"][review_findings_rid(REQ)]["content_hash"] == "h1"


async def test_review_scope_delete_is_recorded_as_tombstone(remote):
    await remote.delete_review_scope_state(REQ, None)
    rows = remote.collect()["review_scope"]
    assert len(rows) == 1 and rows[0]["data"] is None


# ---------------------------------------------------------------------------
# 管理面：Agent 侧不可达
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["create_user", "delete_requirement",
                                  "save_stage_template", "add_codebase_binding"])
async def test_management_methods_denied(remote, name):
    fn = getattr(remote, name)
    with pytest.raises(PermissionError):
        await fn("x")


async def test_private_attribute_still_attributeerror(remote):
    # __getattr__ 不能把 _xxx 也变成「拒绝调用」，否则 hasattr 探测会骗人
    with pytest.raises(AttributeError):
        remote._not_exist


# ---------------------------------------------------------------------------
# 与 StageStateStore 的接线：状态层逻辑原样复用
# ---------------------------------------------------------------------------
async def test_state_store_save_draft_lands_in_buffer(remote):
    store = StageStateStore(forge_db=remote)
    await store.save_draft(REQ, "product_design", "新草稿", codebase_id="cb1")

    writes = remote.collect()["stage_states"]
    rid = stage_state_rid(REQ, "product_design", "cb1")
    assert rid in writes
    rec = writes[rid]
    assert rec["draft_content"] == "新草稿"
    # 归类字段由 _persist 唯一补齐，缺了会导致服务端按需求列举时查不到
    assert rec["requirement_id"] == REQ
    assert rec["codebase_id"] == "cb1"


async def test_state_store_reads_snapshot_state(remote):
    store = StageStateStore(forge_db=remote)
    st = await store.get_state(REQ, "requirement_research")
    assert st["status"] == "confirmed"
