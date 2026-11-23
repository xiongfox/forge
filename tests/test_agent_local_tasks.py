"""节点侧三类本地操作（review_collect / ledger_recheck / reference_refresh）。

这三条以前只在服务端进程内跑：节点拿到任务直接回 failed。锁住三件事：

1. **分派真的发生**：三类任务不再落「尚未接入」兜底；
2. **结果有去处**：返回值走 `writes.task_results`，落到任务的 `result_payload`，
   引用快照还要落回 `requirements.references[].snapshot`（否则界面永远显示旧日期）；
3. **失败不假装成功**：本机操作抛错 → outcome=failed + upstream_error，不写假结果。
"""

import pytest

from forge.agent_result import apply_result
from forge.remote_db import WRITE_SECTIONS, RemoteForgeDB
from forge_agent.runner import run_task
from forge_agent.config import NodeConfig
from tests.test_agent_result import FakeDB, _task

REQ = "requirements:req1"


# ---------------------------------------------------------------------------
# 结果缓冲
# ---------------------------------------------------------------------------
def test_task_results_is_a_declared_write_section():
    assert "task_results" in WRITE_SECTIONS


def test_remote_db_buffers_task_results():
    remote = RemoteForgeDB({"execution_id": "a1", "requirement_id": REQ,
                            "bindings": [], "states": []})
    remote.save_task_result("review_collect", {"ok": True})
    remote.save_task_result("reference_snapshot:ref1", {"status": "ok"})
    assert remote.collect()["task_results"] == {
        "review_collect": {"ok": True},
        "reference_snapshot:ref1": {"status": "ok"},
    }


class LocalFakeDB(FakeDB):
    def __init__(self):
        super().__init__()
        self.reference_snapshots = []

    async def update_reference_snapshot(self, requirement_id, ref_id, snapshot):
        self.reference_snapshots.append((requirement_id, ref_id, snapshot))


@pytest.mark.asyncio
async def test_task_results_land_on_task_payload():
    db = LocalFakeDB()
    db.tasks["t1"] = _task()
    payload = {
        "execution_id": "a1", "outcome": "success",
        "writes": {"task_results": {"review_collect": {"repos": [{"name": "oms"}]}}},
    }
    out = await apply_result(db, _task(), payload)
    assert out["ok"] is True
    assert db.tasks["t1"]["result_payload"] == {"review_collect": {"repos": [{"name": "oms"}]}}
    assert out["applied"]["task_results"] == 1


@pytest.mark.asyncio
async def test_reference_snapshot_is_written_back_to_requirement():
    db = LocalFakeDB()
    db.tasks["t1"] = _task()
    snap = {"status": "ok", "content": "正文", "fetched_at": "2026-11-23T00:00:00"}
    payload = {
        "execution_id": "a1", "outcome": "success",
        "writes": {"task_results": {"reference_snapshot:ref1": snap}},
    }
    await apply_result(db, _task(), payload)
    assert db.reference_snapshots == [(REQ, "ref1", snap)]


@pytest.mark.asyncio
async def test_no_results_clears_stale_payload():
    """重跑失败后不能残留上一次的结果——那会让人以为新操作也成功了。"""
    db = LocalFakeDB()
    db.tasks["t1"] = _task()
    await apply_result(db, _task(), {
        "execution_id": "a1", "outcome": "failed", "writes": {}})
    assert db.tasks["t1"]["result_payload"] is None


# ---------------------------------------------------------------------------
# 节点分派
# ---------------------------------------------------------------------------
class FakeClient:
    def __init__(self):
        self.events_sent = []

    async def events(self, task_id, payload):
        self.events_sent.append(payload)

    async def snapshot(self, task_id):
        raise AssertionError("已在调用方预取快照，不应重复拉取")


def _cfg():
    return NodeConfig(node_id="node_1", server="http://127.0.0.1:8011", token="t",
                      repos={})


def _task_for(kind, **params):
    return {"task_id": "t1", "attempt_no": "a1", "type": kind,
            "requirement_id": REQ, "params": params}


def _snapshot():
    return {"execution_id": "a1", "requirement_id": REQ, "bindings": [], "states": []}


class FakeOrchestrator:
    """只提供三类本地操作 + 构造签名；判据本身由各自的测试文件守护。"""

    collect_pairs = [({"id": "cb1"}, {"ok": True, "commit_count": 2,
                                       "repo": "/tmp/oms", "files": ["a.py"]})]
    recheck_summary = {"enabled": True, "total": 1, "changed": []}

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def collect_review_scope(self, requirement_id, with_diff=False, codebase_id=None):
        return self.collect_pairs

    async def rejudge_interaction_ledger(self, requirement_id, dry_run=False, propagate=True):
        self.last_recheck = {"dry_run": dry_run, "propagate": propagate}
        return self.recheck_summary


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["review_collect", "ledger_recheck", "reference_refresh"])
async def test_all_three_types_are_dispatched(monkeypatch, kind):
    monkeypatch.setattr("forge_agent.runner.StageOrchestrator", FakeOrchestrator)
    if kind == "reference_refresh":
        monkeypatch.setattr(
            "forge.url_snapshot.fetch_snapshot",
            lambda url: _fake_fetch(url),
        )
    params = {"ref_id": "ref1", "url": "https://example.com/a"}
    result = await run_task(
        _cfg(), FakeClient(), _task_for(kind, **params), _snapshot())
    assert result["outcome"] == "success", result
    assert result["writes"]["task_results"]
    assert result["failure_reason"] is None


async def _fake_fetch(url):
    return {"status": "ok", "content": "正文", "url": url, "fetched_at": "2026-11-23"}


@pytest.mark.asyncio
async def test_review_collect_drops_full_diff(monkeypatch):
    """完整 diff 可达数 MB，不进结果（与既有 API 预览的口径一致）。"""
    pairs = [({"id": "cb1"}, {"ok": True, "repo": "/tmp/oms", "commit_count": 1,
                               "diff": "x" * 100000})]
    monkeypatch.setattr("forge_agent.runner.StageOrchestrator", FakeOrchestrator)
    monkeypatch.setattr(FakeOrchestrator, "collect_pairs", pairs)
    result = await run_task(_cfg(), FakeClient(), _task_for("review_collect"), _snapshot())
    blob = result["writes"]["task_results"]["review_collect"]
    assert "diff" not in blob["repos"][0]
    assert blob["total_commit_count"] == 1


@pytest.mark.asyncio
async def test_recheck_honors_dry_run(monkeypatch):
    monkeypatch.setattr("forge_agent.runner.StageOrchestrator", FakeOrchestrator)
    result = await run_task(_cfg(), FakeClient(),
                            _task_for("ledger_recheck", dry_run=True), _snapshot())
    assert result["outcome"] == "success"
    assert result["writes"]["task_results"]["ledger_recheck"] == FakeOrchestrator.recheck_summary


@pytest.mark.asyncio
async def test_local_task_failure_is_not_success(monkeypatch):
    class Broken(FakeOrchestrator):
        async def collect_review_scope(self, *a, **kw):
            raise RuntimeError("git 不在 PATH")

    monkeypatch.setattr("forge_agent.runner.StageOrchestrator", Broken)
    result = await run_task(_cfg(), FakeClient(), _task_for("review_collect"), _snapshot())
    assert result["outcome"] == "failed"
    assert result["failure_reason"] == "upstream_error"
    assert "git 不在 PATH" in result["reason_detail"]
    assert result["writes"]["task_results"] == {}
