"""确认单项待确认事项：反思局部重验必须「有界等待 + 超时转后台」。

历史缺陷（表现为「采纳 / 确认按钮失效」）：
    confirm_pending_item 已把确认结论落库，但接口随后同步 await 一次真实 LLM
    「局部重验」（默认读超时 180s），HTTP 几十秒乃至数分钟不返回。用户点完按钮
    界面纹丝不动（前端状态更新排在 await 之后），而数据库其实早已写入成功。

修复后的契约：
    1. 重验很快完成 → 原样返回真实结果，行为与修复前完全一致；
    2. 重验超过等待上限 → 立即返回 reason="async"，后台任务继续跑完并自行落库；
    3. 重验抛异常 → 消化成 reason="error"，绝不向上抛、绝不影响已落库的确认；
    4. 后台任务被模块级集合持有强引用，done 后自动移除，不会被事件循环 GC。
"""

import asyncio

import pytest

from forge.api.confirm import _reval_background, _run_bounded_revalidation


@pytest.fixture(autouse=True)
async def _drain_background():
    """每条用例结束前等后台任务收敛，避免跨用例残留 task 干扰计数断言。"""
    yield
    if _reval_background:
        await asyncio.gather(*list(_reval_background), return_exceptions=True)
        # gather 后 done_callback 可能尚未执行，给事件循环一个调度机会
        await asyncio.sleep(0)


async def test_fast_path_returns_real_result_unchanged():
    """重验在等待窗口内完成 → 返回真实结论（不套 async 外壳），行为与修复前一致。"""
    async def fast():
        return {"revalidated": True, "turned_met": 2, "after_unmet": 0, "reason": ""}

    res = await _run_bounded_revalidation(fast(), wait_seconds=1)
    assert res == {"revalidated": True, "turned_met": 2, "after_unmet": 0, "reason": ""}
    assert res["reason"] != "async"


async def test_slow_revalidation_returns_async_without_waiting():
    """重验是慢 LLM 调用 → 响应立即返回 async，等待时间远小于重验耗时。"""
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow():
        started.set()
        await asyncio.sleep(0.3)
        finished.set()
        return {"revalidated": True, "turned_met": 1}

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    res = await _run_bounded_revalidation(slow(), wait_seconds=0.02)
    elapsed = loop.time() - t0

    assert res["revalidated"] is False
    assert res["reason"] == "async"
    assert "后台" in res["detail"]
    assert elapsed < 0.2, f"确认响应被重验拖住了 {elapsed:.3f}s"
    assert started.is_set(), "后台任务必须已经开始执行"
    assert not finished.is_set(), "返回 async 时重验仍在后台，尚未结束"


async def test_background_task_survives_timeout_and_finishes():
    """shield 保证超时只取消「等待」，后台重验本身不被取消，最终会跑完。"""
    done = asyncio.Event()

    async def slow():
        await asyncio.sleep(0.05)
        done.set()
        return {"revalidated": True}

    res = await _run_bounded_revalidation(slow(), wait_seconds=0.01)
    assert res["reason"] == "async"

    await asyncio.wait_for(done.wait(), timeout=1)
    assert done.is_set(), "后台重验被误取消，用户刷新阶段也等不到新结论"


async def test_background_task_is_released_after_completion():
    """强引用只保活到任务结束，done 后自动从集合中移除，不泄漏。"""
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return {"revalidated": False, "reason": "no_unmet"}

    res = await _run_bounded_revalidation(slow(), wait_seconds=0.01)
    assert res["reason"] == "async"
    assert len(_reval_background) == 1, "后台任务必须被强引用持有，否则可能被 GC 掉"

    gate.set()
    await asyncio.sleep(0.02)  # 让 task 结束 + done_callback 执行
    assert len(_reval_background) == 0, "任务结束后应释放强引用"


async def test_exception_is_swallowed_into_reason_error():
    """重验内部抛异常 → 返回 reason=error，绝不向上抛影响已落库的确认结果。"""
    async def boom():
        raise RuntimeError("LiteLLM 连接失败")

    res = await _run_bounded_revalidation(boom(), wait_seconds=1)
    assert res["revalidated"] is False
    assert res["reason"] == "error"
    assert "LiteLLM 连接失败" in res["error"]


async def test_delayed_exception_in_background_does_not_raise():
    """超时转后台后任务才失败：异常仍被消化，不产生未检索的 task exception。"""
    async def late_boom():
        await asyncio.sleep(0.02)
        raise ValueError("后台重验失败")

    res = await _run_bounded_revalidation(late_boom(), wait_seconds=0.01)
    assert res["reason"] == "async"
    await asyncio.sleep(0.05)
    assert len(_reval_background) == 0
