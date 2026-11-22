"""执行快照构建：一致性 / 不泄漏路径 / 版本指纹。

快照是「一次运行看到的世界」的唯一副本。这里守三件事：
1. `local_path` 绝不出现（B4：路径不上行）；
2. 同一任务多次取快照得到**同一个** execution_id（否则重试会变成两次执行）；
3. 配置读不到时 config_version 为 None，而不是编一个「看起来正常」的值。
"""

from pathlib import Path

import pytest

from forge.agent_snapshot import build_snapshot, compute_config_version, execution_id_for
from forge.store.common import review_scope_rid

REQ = "requirements:req1"
CB = "requirement_codebases:cb1"


class FakeDB:
    def __init__(self):
        self.states = {
            ("requirement_research", ""): {
                "stage_id": "requirement_research", "status": "confirmed",
                "confirmed_content": "调研结论", "requirement_id": REQ},
            ("product_design", "cb1"): {
                "stage_id": "product_design", "status": "draft",
                "draft_content": "草稿", "requirement_id": REQ, "codebase_id": "cb1"},
        }
        self.scope_reads = []

    async def get_requirement(self, rid):
        if rid != REQ:
            return None
        return {"id": REQ, "name": "需求一", "content": "正文"}

    async def list_codebase_bindings(self, rid):
        return [{"id": CB, "name": "订单系统", "git_url": "g", "branch": "main",
                 "local_path": "/Users/me/work/oms"}]

    async def list_stage_overrides(self, rid):
        return {"product_design": {"provider": "p1"}}

    async def list_custom_stages(self, rid):
        return [{"id": "diag_probe"}]

    async def list_stage_templates(self):
        return [{"stage_id": "product_design", "prompt": "x"}]

    async def list_stage_states(self, rid):
        return dict(self.states)

    async def get_review_findings(self, rid):
        return {"content_hash": "h1", "findings": [{"id": "f1"}]}

    async def get_review_scope_state(self, rid, codebase_id=None):
        self.scope_reads.append(codebase_id)
        return {"confirmed": True} if codebase_id is None else None


async def test_snapshot_shape_and_path_stripping():
    db = FakeDB()
    task = {"task_id": "t1", "type": "stage_run", "requirement_id": REQ,
            "stage": "product_design", "codebase_id": "cb1", "attempt_no": "a1"}

    snap = await build_snapshot(db, task)

    assert snap["execution_id"] == "a1"
    assert snap["requirement_id"] == REQ
    assert snap["stage"] == "product_design"
    assert snap["codebase_id"] == "cb1"
    # 路径不上行：整个快照序列化后不应出现本机目录
    assert "/Users/" not in str(snap)
    # 状态以列表下发（JSON 不能有 tuple key），且两条都在
    assert {s["stage_id"] for s in snap["states"]} == {"requirement_research", "product_design"}
    assert snap["inputs"]["confirmed_stages"] == ["requirement_research"]
    assert snap["inputs"]["state_count"] == 2
    assert snap["overrides"]["product_design"]["provider"] == "p1"
    assert snap["templates"]["product_design"]["stage_id"] == "product_design"
    # 评审范围：无系统 + 每个已绑定系统各取一次（否则本地会误判「范围未确认」）
    assert set(db.scope_reads) == {None, CB}
    assert review_scope_rid(REQ, None) in snap["review"]["scope"]


async def test_execution_id_is_stable_across_calls():
    db = FakeDB()
    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    a = await build_snapshot(db, task)
    b = await build_snapshot(db, task)
    assert a["execution_id"] == b["execution_id"] == execution_id_for(task)
    # 快照时间会变，这正是「同一执行、不同时刻取快照」该有的样子
    assert a["snapshot_at"] <= b["snapshot_at"]


async def test_missing_requirement_raises():
    db = FakeDB()
    with pytest.raises(ValueError):
        await build_snapshot(db, {"task_id": "t", "requirement_id": "requirements:ghost",
                                  "attempt_no": "a"})
    with pytest.raises(ValueError):
        await build_snapshot(db, {"task_id": "t", "attempt_no": "a"})


def test_config_version_is_stable_and_sensitive():
    root = Path(__file__).resolve().parents[1] / "config"
    v1 = compute_config_version(root, {"a": 1}, [], {})
    v2 = compute_config_version(root, {"a": 1}, [], {})
    v3 = compute_config_version(root, {"a": 2}, [], {})
    assert v1 == v2 and v1 != v3
    assert v1 and len(v1) == 16


def test_config_version_none_when_config_missing(tmp_path):
    """读不到配置就返回 None——不编版本号。编了会让审计误以为已核对过。"""
    assert compute_config_version(tmp_path, {}, [], {}) is None


def test_config_version_counts_overrides_and_custom_stages():
    """DB 侧的覆盖 / 自定义阶段 / 模板决定提示词正文，必须进指纹。"""
    root = Path(__file__).resolve().parents[1] / "config"
    base = compute_config_version(root, {}, [], {})
    assert compute_config_version(root, {}, [{"id": "x"}], {}) != base
    assert compute_config_version(root, {}, [], {"s": {"p": "1"}}) != base


async def test_snapshot_is_json_serializable_with_record_ids():
    """真实故障回归：SurrealDB 返回的 `id` 是 RecordID 对象，直接进快照会让
    快照接口 500 —— 而快照是开跑的前置，等于整次运行起不来。"""
    import json

    from surrealdb import RecordID

    class RidDB(FakeDB):
        async def list_stage_overrides(self, rid):
            return {"product_design": {"id": RecordID("requirement_stage_overrides", "x"),
                                       "provider": "p1"}}

        async def list_custom_stages(self, rid):
            return [{"id": RecordID("requirement_custom_stages", "y"), "label": "自定义"}]

    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    snap = await build_snapshot(RidDB(), task)
    # 不抛 TypeError，且 RecordID 归一化为 'table:id' 字符串
    json.dumps(snap, ensure_ascii=False)
    assert snap["overrides"]["product_design"]["id"] == "requirement_stage_overrides:x"
    assert snap["custom_stages"][0]["id"] == "requirement_custom_stages:y"
