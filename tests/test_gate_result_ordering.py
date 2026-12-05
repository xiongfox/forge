"""门禁结论的「迟到包不覆盖新结论」。

`gate_results` 按 (需求, 阶段, 系统) 只有一个 slot，UPSERT 无条件覆盖。两个执行体
先后收尾时，先跑完但后上报的那个会把新结论冲掉——确认侧有输入指纹兜底（不会错放行），
但界面上会平白出现一排红色阻塞。

这条判据一旦写错方向（全部拒绝），界面会永远停在「环境未验证」，所以纯函数单独测。
"""

import pytest

from forge.store.db_agent import AgentRepoMixin, _gate_write_allowed

REQ = "requirements:req1"


class FakeGateStore:
    """只实现 save_gate_result 用到的三件事：读旧记录、写、rid 转换。"""

    _gate_rid = staticmethod(AgentRepoMixin._gate_rid)

    def __init__(self):
        self.rows = {}
        self.writes = []

    def _rid_obj(self, rid):
        return rid

    async def get_gate_result(self, requirement_id, stage, codebase_id=None):
        return self.rows.get(self._gate_rid(requirement_id, stage, codebase_id))

    async def _q(self, query, params):
        self.writes.append(dict(params["data"]))
        self.rows[params["rid"]] = dict(params["data"])
        return []


FakeGateStore.save_gate_result = AgentRepoMixin.save_gate_result


async def _save(store, *, ts, eid=None, passed=True, blockers=None, stage="plan"):
    return await store.save_gate_result(
        REQ, stage, "", passed, blockers or [],
        ts, "node-1", execution_id=eid)


# ---------------------------------------------------------------------------
# 纯判据
# ---------------------------------------------------------------------------

def test_same_execution_allowed():
    """重传 / outbox 补发：同一次执行怎么写都算数。"""
    prev = {"execution_id": "e1", "evaluated_at": "2026-11-28T10:00:00"}
    assert _gate_write_allowed(prev, "2026-11-28T09:00:00", "e1") is True


def test_newer_allowed():
    prev = {"execution_id": "e1", "evaluated_at": "2026-11-28T10:00:00"}
    assert _gate_write_allowed(prev, "2026-11-28T10:00:01", "e2") is True


def test_equal_timestamp_allowed():
    """同一秒收尾的两次执行：按「不早于」放行，避免把同秒的正常写入挡掉。"""
    prev = {"execution_id": "e1", "evaluated_at": "2026-11-28T10:00:00"}
    assert _gate_write_allowed(prev, "2026-11-28T10:00:00", "e2") is True


def test_older_rejected():
    prev = {"execution_id": "e1", "evaluated_at": "2026-11-28T10:00:00"}
    assert _gate_write_allowed(prev, "2026-11-28T09:59:59", "e2") is False


def test_prev_without_timestamp_allowed():
    """升级前的记录没有 evaluated_at：无从比较，不能因此永久锁死。"""
    prev = {"execution_id": "", "evaluated_at": None}
    assert _gate_write_allowed(prev, "2026-11-28T09:00:00", "e2") is True


def test_new_without_timestamp_rejected_when_prev_has_one():
    prev = {"execution_id": "e1", "evaluated_at": "2026-11-28T10:00:00"}
    assert _gate_write_allowed(prev, "", "e2") is False


# ---------------------------------------------------------------------------
# 落库行为
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_first_write_lands():
    store = FakeGateStore()
    out = await _save(store, ts="2026-11-28T10:00:00", eid="e1")
    assert "discarded" not in out
    assert store.rows[FakeGateStore._gate_rid(REQ, "plan", "")]["passed"] is True


@pytest.mark.asyncio
async def test_late_stale_package_discarded():
    """先跑完后上报的旧结论：丢弃，库里保留新结论。"""
    store = FakeGateStore()
    await _save(store, ts="2026-11-28T10:00:10", eid="new", passed=True)
    out = await _save(store, ts="2026-11-28T10:00:00", eid="old",
                      passed=False, blockers=[{"text": "旧阻塞"}])
    assert out["discarded"] is True
    # 丢弃时返回的是**库里那条**，不是本次上报的内容
    assert out["passed"] is True
    assert store.rows[FakeGateStore._gate_rid(REQ, "plan", "")]["passed"] is True
    assert len(store.writes) == 1, "被丢弃的上报不该产生写操作"


@pytest.mark.asyncio
async def test_execution_id_persisted():
    store = FakeGateStore()
    await _save(store, ts="2026-11-28T10:00:00", eid="exec-abc")
    row = store.rows[FakeGateStore._gate_rid(REQ, "plan", "")]
    assert row["execution_id"] == "exec-abc"


@pytest.mark.asyncio
async def test_retransmit_same_execution_overwrites():
    store = FakeGateStore()
    await _save(store, ts="2026-11-28T10:00:00", eid="e1", passed=False)
    out = await _save(store, ts="2026-11-28T10:00:00", eid="e1", passed=True)
    assert "discarded" not in out
    assert store.rows[FakeGateStore._gate_rid(REQ, "plan", "")]["passed"] is True
