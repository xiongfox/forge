"""运行态出内存：进程重启后的孤儿收敛与统计口径。

锁定三件事：
1. `mark_interrupted_runs` 只收敛 `running`，幂等，不动终态记录；
2. `compute_run_stats` 把 interrupted 单列——既不算成功，也不进失败率分母
   （那是进程生命周期问题，不是运行质量问题）；
3. `reconcile_orphans` 同时清空内存会话 / 锁表，且无 store 时 no-op。
"""

import pytest

from forge.stage_run_manager import StageRunManager
from forge.store.runs_store import (
    INTERRUPTED_STATUS,
    StageRunStore,
    compute_run_stats,
)


@pytest.mark.asyncio
async def test_mark_interrupted_only_touches_running(tmp_path):
    store = StageRunStore(state_dir=str(tmp_path))
    await store.upsert_run({
        "attempt_no": "a1", "status": "running", "requirement_id": "r", "stage_id": "s",
    })
    await store.upsert_run({
        "attempt_no": "a2", "status": "done", "outcome": "success",
        "requirement_id": "r", "stage_id": "s",
    })

    assert await store.mark_interrupted_runs() == 1

    a1 = await store.get_run("a1")
    assert a1["status"] == INTERRUPTED_STATUS
    assert a1["outcome"] == INTERRUPTED_STATUS
    assert a1["finished_at"]
    # 终态记录不受影响
    assert (await store.get_run("a2"))["status"] == "done"
    # 幂等：再跑一次不会重复标记
    assert await store.mark_interrupted_runs() == 0


def test_interrupted_is_neither_success_nor_failure():
    runs = [
        {"status": INTERRUPTED_STATUS, "outcome": INTERRUPTED_STATUS},
        {"status": "done", "outcome": "success"},
        {"status": "error", "outcome": "failed", "failure_reason": "timeout"},
    ]
    s = compute_run_stats(runs)
    assert s["interrupted"] == 1
    assert s["succeeded"] == 1
    # 分母只有 success + failed = 2，被中断那条不进分母
    assert s["failure_rate"] == round(1 / 2, 4)


@pytest.mark.asyncio
async def test_reconcile_orphans_clears_memory_tables(tmp_path):
    store = StageRunStore(state_dir=str(tmp_path))
    await store.upsert_run({
        "attempt_no": "x", "status": "running", "requirement_id": "r", "stage_id": "s",
    })
    mgr = StageRunManager()
    mgr.run_store = store
    mgr._locks["r::s::"] = object()

    assert await mgr.reconcile_orphans() == 1
    assert mgr.sessions == {}
    assert mgr._locks == {}


@pytest.mark.asyncio
async def test_reconcile_without_store_is_noop():
    mgr = StageRunManager()
    assert await mgr.reconcile_orphans() == 0
