"""P0-4 / M1-2：stage_runs 统计口径与双后端读写回归。

锁定报告第 4.1 节 P0-4 的核心口径：
- failure_reason 恰好 10 值；
- 失败率分母排除 cancelled / ctx_exceeded / eta_exceed / blocked / running；
- 被拦截率按 reason 分流，单列；
- 拦截后按 blocked_type 分桶判命中（2026-12-01 口径修正）：
  budget 换配置 30min / pending 重跑 24h / env 重跑 30min；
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


def _blocked(blocked_type: str, started: str, finished: str) -> dict:
    return {
        "requirement_id": "r1", "stage_id": "research", "codebase_id": "",
        "outcome": "blocked", "status": "blocked", "blocked_type": blocked_type,
        "started_at": started, "finished_at": finished,
        "planned_provider": "vllm", "planned_model": "chat",
    }


def _rerun(started: str, provider: str = "vllm", model: str = "chat") -> dict:
    """重跑记录：默认原样配置（同 provider/model）。"""
    return {
        "requirement_id": "r1", "stage_id": "research", "codebase_id": "",
        "outcome": "success", "status": "done",
        "started_at": started, "finished_at": started,
        "planned_provider": provider, "planned_model": model,
    }


def test_env_bucket_counts_same_config_rerun():
    """binding_untrusted：正确响应 = 信任绑定后原样重跑，不换配置也算命中。

    旧口径只认换配置，把这类正确响应系统性漏计（诊断：11 条环境拦截全被漏）。
    """
    s = compute_run_stats([
        _blocked("binding_untrusted", "2026-01-01T12:00:00", "2026-01-01T12:01:00"),
        _rerun("2026-01-01T12:10:00"),  # 原样配置，10min 后成功
    ])
    assert s["rerun_after_intercept_rate"] == 1.0, s
    env = s["rerun_after_intercept_buckets"]["env"]
    assert env["total"] == 1 and env["ok"] == 1 and env["rate"] == 1.0
    assert env["require_config_change"] is False


def test_budget_bucket_still_requires_config_change():
    """ctx_exceeded：预算类的正确响应是换配置降载，原样重跑成功不算命中。"""
    base = {
        "requirement_id": "r1", "stage_id": "research", "codebase_id": "",
        "failure_reason": "ctx_exceeded", "outcome": "failed", "status": "error",
        "started_at": "2026-01-01T12:00:00", "finished_at": "2026-01-01T12:01:00",
        "planned_provider": "vllm", "planned_model": "chat",
    }
    s = compute_run_stats([base, _rerun("2026-01-01T12:10:00")])  # 原样配置 → 不算
    assert s["rerun_after_intercept_rate"] == 0.0, s
    budget = s["rerun_after_intercept_buckets"]["budget"]
    assert budget["total"] == 1 and budget["ok"] == 0
    assert budget["require_config_change"] is True


def test_pending_bucket_window_is_24h():
    """own_pending_blocked：人工处理慢，观察窗放宽到 24h；原样重跑成功算命中。"""
    base = _blocked("own_pending_blocked", "2026-01-01T12:00:00", "2026-01-01T12:01:00")
    within = compute_run_stats([base, _rerun("2026-01-01T18:00:00")])  # 6h 后
    assert within["rerun_after_intercept_rate"] == 1.0, within
    pending = within["rerun_after_intercept_buckets"]["pending"]
    assert pending["window_minutes"] == 24 * 60
    assert pending["ok"] == 1
    beyond = compute_run_stats([base, _rerun("2026-01-02T13:30:00")])  # 25.5h 后
    assert beyond["rerun_after_intercept_rate"] == 0.0, beyond


def test_pending_bucket_hit_does_not_claim_confirmation():
    """pending 桶命中只代表重跑成功，不代表确认门真被处理——字段语义不能混。"""
    s = compute_run_stats([
        _blocked("own_pending_blocked", "2026-01-01T12:00:00", "2026-01-01T12:01:00"),
        _rerun("2026-01-01T13:00:00"),
    ])
    pending = s["rerun_after_intercept_buckets"]["pending"]
    assert pending["ok"] == 1  # 命中照计
    # 语义边界写死在结构里：下游（effect_metrics）必须自己声明这一局限
    assert s["rerun_after_intercept_buckets"]["pending"]["require_config_change"] is False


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


@pytest.mark.asyncio
async def test_since_filter_only_counts_runs_started_after_baseline(tmp_path):
    """基线对比的数据源：started_at >= since，且拦截/重跑来自同一批记录。"""
    store = StageRunStore(state_dir=str(tmp_path))
    for attempt, started, outcome in [
        (new_attempt_no(), "2026-01-01T00:00:00", "success"),          # 基线前
        (new_attempt_no(), "2026-02-01T00:00:00", "success"),          # 基线后
        (new_attempt_no(), "2026-02-01T00:10:00", "blocked"),          # 基线后拦截
    ]:
        await store.upsert_run({
            "attempt_no": attempt, "requirement_id": "requirements:r1",
            "stage_id": "research", "status": "done" if outcome == "success" else "blocked",
            "outcome": outcome, "started_at": started,
        })
    since = "2026-02-01T00:00:00"
    rows = await store.list_runs("r1", since=since)
    assert len(rows) == 2
    all_stats = await store.stats("r1")
    since_stats = await store.stats("r1", since=since)
    assert all_stats["executed"] == 2 and all_stats["intercepted"] == 1
    assert since_stats["executed"] == 1 and since_stats["intercepted"] == 1
    assert "rerun_after_intercept_ok" in since_stats, \
        "基线对比要从原始命中计数算，不能用 round 过的 rate 反推"
