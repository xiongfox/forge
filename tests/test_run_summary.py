"""P0：运行结果（失败 / 中断 / 被拦截）落地到阶段总览。

背景：后端 stage_runs 一直有事实（attempt_no / failure_reason / interrupted / 起止时间），
但此前只有 /api/run-metrics 用它，阶段总览不带任何运行结果 → 前端运行失败只剩一枚
3 秒 toast，事后无法回答「为什么失败 / 试了几次 / 是不是被打断了」。

本文件锁住三条线：
1. 归一化：summarize_run 把 (status, outcome) 收敛成单一 result，中断**不走** failure_reason；
2. 下发：GET /api/stages 按阶段带 last_run（失败原因 / 次数 / 耗时 / 时间）；
3. 口径纪律：没有运行历史就是 null，**不编**；读不到存储也只是缺字段，不 500。
"""

import pytest
from starlette.requests import Request

from conftest import REQ
from test_pipeline_customization import make_orch

import forge.api.deps as deps
import forge.api.stages as stage_api
from forge.store.runs_store import summarize_run


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "query_string": b"",
        "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


class FakeRunStore:
    """最小 store 替身：只实现 list_runs（API 只用它读运行历史）"""

    def __init__(self, rows):
        self.rows = rows

    async def list_runs(self, requirement_id=None, stage=None, limit=0):
        rows = list(self.rows)
        if requirement_id:
            rows = [r for r in rows if r.get("requirement_id") == requirement_id]
        if stage:
            rows = [r for r in rows if r.get("stage_id") == stage]
        rows.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        return rows[:limit] if limit else rows


@pytest.fixture
def wired(monkeypatch):
    orch, pdb = make_orch()
    monkeypatch.setattr(stage_api, "db", pdb)
    monkeypatch.setattr(stage_api, "state", orch.state)
    monkeypatch.setattr(stage_api, "orchestrator", orch)
    # 访问校验走 deps 层的 db（真实库），测试里必须一并换成假库
    monkeypatch.setattr(deps, "db", pdb)
    return orch, pdb


def run_row(stage_id: str, **kw):
    row = {
        "attempt_no": f"a-{stage_id}",
        "requirement_id": REQ,
        "stage_id": stage_id,
        "codebase_id": "",
        "started_at": "2026-11-18T12:00:00",
        "finished_at": "2026-11-18T12:02:14",
    }
    row.update(kw)
    return row


# ---------------------------------------------------------------------------
# 归一化：唯一事实源
# ---------------------------------------------------------------------------
def test_summarize_failed_run_keeps_reason_and_computes_duration():
    s = summarize_run(run_row("research", status="error", outcome="failed",
                              failure_reason="timeout", reason_detail="等待上游超时"))
    assert s["result"] == "failed"
    assert s["failure_reason"] == "timeout"
    assert s["duration_ms"] == 134_000
    assert s["reason_detail"] == "等待上游超时"


def test_summarize_interrupted_does_not_pollute_failure_reason():
    """中断是独立状态（10 值闭集不可污染），归因走 reason_detail。"""
    s = summarize_run(run_row("plan", status="interrupted", outcome="interrupted",
                              reason_detail="进程重启：运行任务已随进程结束"))
    assert s["result"] == "interrupted"
    assert s["failure_reason"] is None


def test_summarize_maps_terminal_outcomes():
    assert summarize_run({"status": "done", "outcome": "success"})["result"] == "success"
    assert summarize_run({"status": "done", "outcome": "partial"})["result"] == "partial"
    assert summarize_run({"status": "done", "outcome": "degraded"})["result"] == "degraded"
    assert summarize_run({"status": "blocked", "outcome": "blocked"})["result"] == "blocked"
    assert summarize_run({"status": "cancelled", "outcome": "cancelled"})["result"] == "cancelled"
    assert summarize_run({"status": "running", "outcome": None})["result"] == "running"
    assert summarize_run({})["result"] == "unknown"


def test_summarize_duration_is_none_when_timestamps_missing():
    """缺时间就不给耗时——不猜、不填 0（0 会被读成「瞬间完成」）。"""
    s = summarize_run({"status": "error", "outcome": "failed",
                       "failure_reason": "zero_output", "started_at": "2026-11-18T12:00:00"})
    assert s["duration_ms"] is None
    assert s["result"] == "failed"


# ---------------------------------------------------------------------------
# 下发：阶段总览带 last_run
# ---------------------------------------------------------------------------
async def test_list_stages_exposes_last_run(wired, monkeypatch):
    orch, pdb = wired
    monkeypatch.setattr(stage_api.run_manager, "run_store", FakeRunStore([
        run_row("research", status="error", outcome="failed", failure_reason="timeout"),
    ]))
    data = await stage_api.list_stages(admin_request(), requirement_id=REQ)
    rows = {s["id"]: s for s in data["stages"]}
    lr = rows["research"]["last_run"]
    assert lr["result"] == "failed"
    assert lr["failure_reason"] == "timeout"
    assert lr["attempts"] == 1
    # 没有运行记录的阶段 → null（不编造）
    assert rows["plan"]["last_run"] is None


async def test_list_stages_counts_attempts_per_stage(wired, monkeypatch):
    """同一阶段跑过多次 → attempts 反映尝试次数（去重 attempt_no）。"""
    orch, pdb = wired
    monkeypatch.setattr(stage_api.run_manager, "run_store", FakeRunStore([
        run_row("research", attempt_no="a1", status="error", outcome="failed",
                failure_reason="timeout", started_at="2026-11-18T11:00:00"),
        run_row("research", attempt_no="a2", status="error", outcome="failed",
                failure_reason="timeout", started_at="2026-11-18T12:00:00"),
        run_row("plan", attempt_no="b1", status="done", outcome="success"),
    ]))
    data = await stage_api.list_stages(admin_request(), requirement_id=REQ)
    rows = {s["id"]: s for s in data["stages"]}
    assert rows["research"]["last_run"]["attempts"] == 2
    assert rows["research"]["last_run"]["result"] == "failed"
    # 成功阶段不带失败留痕（前端据此不上失败徽标）
    assert rows["plan"]["last_run"]["result"] == "success"


async def test_list_stages_survives_unavailable_run_store(wired, monkeypatch):
    """读不到运行存储 → 只是缺字段，绝不 500（观测手段不能拖垮主链路）。"""
    orch, pdb = wired

    class BrokenStore:
        async def list_runs(self, **kw):
            raise RuntimeError("db down")

    monkeypatch.setattr(stage_api.run_manager, "run_store", BrokenStore())
    data = await stage_api.list_stages(admin_request(), requirement_id=REQ)
    assert all(s["last_run"] is None for s in data["stages"])
