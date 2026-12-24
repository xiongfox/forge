"""指针对账（reconcile_pointer_lag）：apply_result 两写崩溃兜底。

背景：写回顺序是「先 append_stage_revision 写版本链、再 upsert_stage_state 写指针」，
db_core._exec 的重试只覆盖单次操作——两个 await 之间进程崩溃会留下「有版本、没状态」：
产出在界面彻底消失、pending / 门禁按没跑过算。对账以版本链为唯一历史把指针补齐。
"""

import pytest

from datetime import datetime, timedelta

from forge.store.backend import stage_state_rid
from forge.store.db_revisions import reconcile_pointer_lag

REQ = "requirements:req1"


class _RidObj(str):
    """与真实 db._rid_obj 同形：对账只透传给 _q，字符串即可。"""


class FakeReconDB:
    """只实现对账触碰到的四个原语（_q / _rid_obj / get_stage_state / 真实 MERGE 语义）。"""

    def __init__(self, revisions, states):
        # revisions: stage_doc_revisions 行（dict）；states: rid -> dict
        self.revisions = revisions
        self.states = dict(states)
        self.queries = []

    def _rid_obj(self, rid):
        return _RidObj(rid)

    async def get_stage_state(self, rid):
        return self.states.get(str(rid))

    async def _q(self, query, params=None):
        self.queries.append((query, params or {}))
        if "FROM stage_doc_revisions" in query:
            return [{"result": [dict(r) for r in self.revisions]}]
        q = query.strip()
        if q.startswith("UPDATE"):
            rid = str(params["rid"])
            self.states[rid] = {**(self.states.get(rid) or {}),
                                **(params.get("patch") or {})}
            return {"result": []}
        if q.startswith("UPSERT"):
            rid = str(params["rid"])
            self.states[rid] = dict(params.get("data") or {})
            return {"result": []}
        raise AssertionError(f"对账不应发起其它查询：{query[:80]}")


def _rev(sid, rev_no, *, content="正文", cb="", execution_id="1", created_at=None):
    return {
        "requirement_id": REQ, "stage_id": sid, "codebase_id": cb,
        "revision_no": rev_no, "status": "current", "content": content,
        "content_hash": f"h{rev_no}", "actor_user": "users:alice",
        "actor_label": "爱丽丝", "actor_node": "node-1", "node_label": "机器一",
        "model": "chat", "execution_id": execution_id,
        # 默认取「1 小时前」而不是硬编码日期：对账窗口是 created_at > now-24h，
        # 硬编码日期会随真实时间流逝掉出窗口（2026-12-06 写的用例 12-09 就开始全红）。
        "created_at": created_at or (datetime.now() - timedelta(hours=1)).isoformat(),
    }


@pytest.mark.asyncio
async def test_pointer_lag_is_replayed_from_revision_chain():
    """有版本、没状态 → 从版本链重建状态指针（署名随版本回放）。"""
    rev = _rev("plan", 3)
    db = FakeReconDB([rev], {})
    fixed = await reconcile_pointer_lag(db)
    assert fixed == 1
    rid = stage_state_rid(REQ, "plan", None)
    st = db.states[rid]
    assert st["draft_content"] == "正文"
    assert st["last_revision_no"] == 3
    assert st["last_run_id"] == "1"
    assert st["status"] == "draft"
    assert st["last_actor"] == "users:alice"


@pytest.mark.asyncio
async def test_pointer_ahead_is_skipped_and_stale_pointer_merged():
    """指针已跟上 → 跳过；指针落后（旧 r1）→ MERGE 只动指针字段不覆盖其余。"""
    sid = "design"
    rid = stage_state_rid(REQ, sid, None)
    old_state = {"status": "draft", "draft_content": "旧正文",
                 "last_revision_no": 1, "reflection": {"keep": True}}
    db = FakeReconDB([_rev(sid, 2)], {rid: dict(old_state)})
    fixed = await reconcile_pointer_lag(db)
    assert fixed == 1
    st = db.states[rid]
    assert st["last_revision_no"] == 2
    assert st["draft_content"] == "正文"      # 内容随版本链更新
    assert st["reflection"] == {"keep": True}  # 非指针字段不被覆盖


@pytest.mark.asyncio
async def test_stale_and_noncurrent_revisions_are_ignored():
    """超出窗口 / 非 current / 无 execution_id 的版本一律不回放。"""
    revs = [
        _rev("a", 1, created_at="2020-01-01T00:00:00"),   # 超窗
        _rev("b", 1, execution_id=None),                   # 人工编辑路径
    ]
    conflict = _rev("c", 2)
    conflict["status"] = "conflict"
    revs.append(conflict)
    db = FakeReconDB(revs, {})
    assert await reconcile_pointer_lag(db) == 0
    assert not db.states
