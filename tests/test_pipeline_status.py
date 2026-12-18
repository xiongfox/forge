"""编排面板流程图节点的进度配色：`pipeline` 视图按阶段聚合运行 / 确认状态。

用户口径：看图即知进度——已完成绿、运行中蓝、待确认黄、需重跑红、未开始灰。
图上的颜色必须与后端真实状态一致，因此状态聚合放在 `_pipeline_view` 里做，而不是
前端按 `has_draft` 自己猜。

聚合口径（跨系统）：running > stale > draft > confirmed > pending。
只影响展示，门禁与依赖推进仍按 (阶段, 系统) 精确判定。
"""

import pytest

from conftest import REQ
from test_pipeline_customization import make_orch

import forge.api.pipeline as pl


class FakeState:
    """替身：list_states 的 key 是 (stage_id, codebase_id)，与真实 store 一致。"""

    def __init__(self, records):
        self.records = records

    async def list_states(self, requirement_id):
        return self.records


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch()

    def install(records, running=()):
        # 运行态唯一数据源 = Agent 任务表：用内存行模拟进行中的 stage_run 任务
        rows = [{"type": "stage_run", "stage": sid, "status": "running",
                 "requirement_id": REQ} for sid in running]

        async def _list_agent_tasks(requirement_id=None):
            return [dict(r) for r in rows if r["requirement_id"] == requirement_id]

        pdb.list_agent_tasks = _list_agent_tasks
        monkeypatch.setattr(pl, "db", pdb)
        monkeypatch.setattr(pl, "orchestrator", orch)
        monkeypatch.setattr(pl, "state", FakeState(records))
        return orch, pdb

    return install


async def statuses():
    view = await pl._pipeline_view(REQ)
    return {s["id"]: s["status"] for s in view["stages"]}


async def test_confirmed_stage_is_marked_confirmed(wired):
    wired({
        ("research", ""): {"status": "confirmed", "confirmed_content": "调研结论"},
    })
    got = await statuses()
    assert got["research"] == "confirmed"
    assert got["plan"] == "pending"


async def test_draft_wins_over_confirmed(wired):
    """同一阶段有系统确认、另一个系统还在草稿 → 整体仍需处理，标 draft。"""
    wired({
        ("plan", "codebases:a"): {"status": "confirmed", "confirmed_content": "已确认"},
        ("plan", "codebases:b"): {"status": "draft", "draft_content": "待确认草稿"},
    })
    got = await statuses()
    assert got["plan"] == "draft"


async def test_stale_wins_over_draft(wired):
    """上游变了要重跑，比「有草稿」更该提醒，故 stale 优先。"""
    wired({
        ("design", ""): {
            "status": "draft", "draft_content": "旧草稿", "stale": True,
        },
    })
    got = await statuses()
    assert got["design"] == "stale"


async def test_running_wins_over_everything(wired):
    wired(
        {("build", ""): {"status": "draft", "draft_content": "半成品"}},
        running={"build"},
    )
    got = await statuses()
    assert got["build"] == "running"


async def test_running_stage_without_state_still_marked(wired):
    """刚开始跑、还没落库的阶段也要显示运行中（否则图上一片灰看不出在跑）。"""
    wired({}, running={"review"})
    got = await statuses()
    assert got["review"] == "running"


async def test_confirmed_without_content_is_pending(wired):
    """status=confirmed 但没正文（历史脏数据）不算完成，避免图上虚报。"""
    wired({("test", ""): {"status": "confirmed", "confirmed_content": ""}})
    got = await statuses()
    assert got["test"] == "pending"


async def test_disabled_stage_keeps_status(wired, monkeypatch):
    """停用阶段也回显历史进度：重新启用后一眼看出它跑到哪。"""
    orch, _ = wired({("build", ""): {"status": "confirmed", "confirmed_content": "x"}})
    await orch.forge_db.save_stage_override(REQ, "build", {"enabled": False})
    view = await pl._pipeline_view(REQ)
    row = [s for s in view["stages"] if s["id"] == "build"][0]
    assert row["enabled"] is False
    assert row["status"] == "confirmed"


async def test_state_read_failure_does_not_break_view(wired, monkeypatch):
    """状态读不出来时面板仍要能打开（只是不上色），不能整体 500。"""
    class Boom:
        async def list_states(self, requirement_id):
            raise RuntimeError("surreal down")

    orch, _ = wired({})
    monkeypatch.setattr(pl, "state", Boom())
    view = await pl._pipeline_view(REQ)
    assert [s["id"] for s in view["stages"]]
    assert all(s["status"] == "pending" for s in view["stages"])
