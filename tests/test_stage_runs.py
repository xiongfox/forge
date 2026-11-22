"""P0-4 / M1-2：stage_runs 统计口径与双后端读写回归。

锁定报告第 4.1 节 P0-4 的核心口径：
- failure_reason 恰好 10 值；
- 失败率分母排除 cancelled / ctx_exceeded / eta_exceed / blocked / running；
- 被拦截率按 reason 分流，单列；
- 拦截后 30min 同 (需求,阶段,系统) 换配置重跑成功 → 正向指标；
- 文件后端按 attempt_no 覆盖写三次，终态字段齐全。
"""

import pytest

from forge.store.runs_store import (
    StageRunStore, compute_run_stats, new_attempt_no,
    FAILURE_REASONS, INTERCEPT_REASONS, PENDING_FIELDS,
)


def test_failure_reason_vocabulary_is_exactly_ten():
    assert len(FAILURE_REASONS) == 10
    assert INTERCEPT_REASONS <= FAILURE_REASONS
    assert {"ctx_exceeded", "eta_exceed"} == INTERCEPT_REASONS


def test_pending_fields_are_explicit_not_fabricated():
    # 预算字段数据源在 P0-5/6/8，本轮必须显式标注，不许悄悄填 0。
    assert "served_by.actual" in PENDING_FIELDS
    assert "prompt_budget" in PENDING_FIELDS


def test_failure_rate_excludes_cancel_intercept_and_nonterminal():
    runs = [
        {"outcome": "success", "status": "done"},
        {"outcome": "failed", "status": "error", "failure_reason": "timeout"},
        {"outcome": "partial", "status": "done"},
        {"outcome": "cancelled", "status": "done", "failure_reason": "cancelled"},
        {"outcome": "failed", "status": "error", "failure_reason": "ctx_exceeded"},
        {"outcome": "blocked", "status": "blocked"},
        {"outcome": "running", "status": "running"},
    ]
    s = compute_run_stats(runs)
    # 分母只有 success+partial+failed(非拦截) = 3；cancel/intercept/running 全排除
    assert s["failure_rate"] == round(1 / 3, 4), s
    assert s["intercepted"] == 2
    assert s["executed"] == 4
    assert s["cancelled"] == 1
    assert s["failure_reason_breakdown"]["ctx_exceeded"] == 1


def test_failure_rate_is_none_when_no_denominator():
    # 全是拦截 → 分母为 0，不许返回 0.0（会伪装成「没有失败」）
    s = compute_run_stats([
        {"outcome": "blocked", "status": "blocked"},
        {"outcome": "running", "status": "running"},
    ])
    assert s["failure_rate"] is None
    assert s["intercept_rate"] is not None


def test_intercept_rate_uses_executed_not_total():
    runs = [
        {"outcome": "blocked", "status": "blocked"},
        {"outcome": "success", "status": "done"},
        {"outcome": "success", "status": "done"},
        {"outcome": "running", "status": "running"},  # 探活/在途，不污染分母
        {"outcome": "running", "status": "running"},
    ]
    s = compute_run_stats(runs)
    # 拦截 1 / (拦截 1 + 执行 2) = 1/3，而非 1/5
    assert s["intercept_rate"] == round(1 / 3, 4), s


def test_rerun_after_intercept_positive_metric():
    base = {
        "requirement_id": "r1", "stage_id": "research", "codebase_id": "",
        "failure_reason": "ctx_exceeded", "outcome": "failed", "status": "error",
        "started_at": "2026-01-01T00:00:00", "finished_at": "2026-01-01T00:05:00",
        "planned_provider": "vllm", "planned_model": "chat",
    }
    rerun = {
        **base, "attempt_no": "b", "outcome": "success", "status": "done",
        "failure_reason": None,  # 重跑成功，不能继承 base 的拦截 reason
        "started_at": "2026-01-01T00:20:00", "finished_at": "2026-01-01T00:30:00",
        "planned_provider": "vllm", "planned_model": "chat-nothink",  # 换配置
    }
    s = compute_run_stats([base, rerun])
    assert s["rerun_after_intercept_rate"] == 1.0, s


def test_rerun_outside_window_does_not_count():
    base = {
        "requirement_id": "r1", "stage_id": "research",
        "failure_reason": "eta_exceed", "outcome": "failed", "status": "error",
        "started_at": "2026-01-01T00:00:00", "finished_at": "2026-01-01T00:05:00",
        "planned_provider": "vllm", "planned_model": "chat",
    }
    late = {
        **base, "attempt_no": "b", "outcome": "success", "status": "done",
        "started_at": "2026-01-01T02:00:00",  # 超过 30min
        "planned_provider": "vllm", "planned_model": "chat-nothink",
    }
    s = compute_run_stats([base, late])
    assert s["rerun_after_intercept_rate"] == 0.0, s


@pytest.mark.asyncio
async def test_file_backend_overwrite_three_times_by_attempt_no(tmp_path):
    store = StageRunStore(state_dir=str(tmp_path))
    attempt = new_attempt_no()
    common = {
        "attempt_no": attempt, "requirement_id": "requirements:r1",
        "stage_id": "research", "codebase_id": "",
    }
    # 三次覆盖写：running → failed → 终态
    await store.upsert_run({**common, "status": "running", "outcome": None,
                            "planned_provider": "vllm", "planned_model": "chat"})
    await store.upsert_run({**common, "status": "failed", "outcome": "failed",
                            "failure_reason": "ctx_exceeded"})
    await store.upsert_run({**common, "status": "done", "outcome": "success",
                            "failure_reason": None, "served_by": {"actual": None}})
    got = await store.get_run(attempt)
    assert got["status"] == "done"
    assert got["outcome"] == "success"
    # 只落一行（按 attempt_no 覆盖，不是追加）
    assert len(list(tmp_path.glob("*.json"))) == 1
    rows = await store.list_runs("r1", "research")
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_stats_via_store_filters_by_requirement(tmp_path):
    store = StageRunStore(state_dir=str(tmp_path))
    for attempt, req, outcome in [
        (new_attempt_no(), "r1", "success"),
        (new_attempt_no(), "r1", "failed"),
        (new_attempt_no(), "r2", "success"),
    ]:
        await store.upsert_run({
            "attempt_no": attempt, "requirement_id": f"requirements:{req}",
            "stage_id": "plan", "status": "done" if outcome == "success" else "error",
            "outcome": outcome, "started_at": "2026-01-01T00:00:00",
        })
    s = await store.stats("r1")
    assert s["succeeded"] == 1 and s["failed"] == 1
    assert s["failure_rate"] == 0.5  # 1 failed / (1 success + 1 failed)
