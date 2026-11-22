"""A6：SSE 订阅去重 + 多订阅者并发（只测 run_manager，不触发 api.state 构造）。

覆盖：
- 同一 client_id 重连时替换旧流，旧流收尾不会误删新登记；
- 不同 client_id 互不干扰且都能收到事件（follow 的 yield 必须在 _cond 锁外）；
- 不传 client_id 时保持原有「多订阅者各自独立」行为；
- cursor 补发语义不因重构改变。
"""
import asyncio

import pytest

from forge.stage_run_manager import RunSession, StageRunManager


def test_begin_subscribe_replaces_previous():
    mgr = StageRunManager()
    session = RunSession("r1", "research")

    c1 = mgr.begin_subscribe(session, "tab-A")
    c2 = mgr.begin_subscribe(session, "tab-A")
    assert c1.is_set()
    assert not c2.is_set()
    assert session._subscribers["tab-A"] is c2

    # 旧订阅断开时不得把替代自己的新登记删掉
    mgr.end_subscribe(session, "tab-A", c1)
    assert session._subscribers["tab-A"] is c2
    mgr.end_subscribe(session, "tab-A", c2)
    assert "tab-A" not in session._subscribers

    # 不传 client_id = 向后兼容，不登记任何订阅
    assert mgr.begin_subscribe(session, None) is None
    assert session._subscribers == {}


@pytest.mark.asyncio
async def test_follow_cursor_replays_only_after_cursor():
    session = RunSession("r1", "research")
    session.emit({"content": "a"})
    session.emit({"content": "b"})
    session.status = "done"
    got = [ev async for ev in session.follow(1)]
    # 只补发 cursor 之后的正文；终态由兜底补发（会话已终态但缓冲里没有 done 事件）
    assert [e["content"] for e in got if e["content"]] == ["b"]
    assert got[-1].get("done") is True


@pytest.mark.asyncio
async def test_same_client_replaces_old_subscription():
    mgr = StageRunManager()
    session = RunSession("r1", "research")
    session.emit({"content": "first"})

    first = mgr.follow_subscription(session, 0, "tab-A")
    assert (await asyncio.wait_for(first.__anext__(), 1))["content"] == "first"

    second = mgr.follow_subscription(session, 0, "tab-A")
    assert (await asyncio.wait_for(second.__anext__(), 1))["content"] == "first"

    # 旧流被替换信号终止，不再推送事件
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(first.__anext__(), 1)
    assert "tab-A" in session._subscribers

    await second.aclose()
    assert "tab-A" not in session._subscribers


@pytest.mark.asyncio
async def test_two_clients_both_receive_without_deadlock():
    mgr = StageRunManager()
    session = RunSession("r1", "research")
    a = mgr.follow_subscription(session, 0, "A")
    b = mgr.follow_subscription(session, 0, "B")

    t1 = asyncio.create_task(a.__anext__())
    t2 = asyncio.create_task(b.__anext__())
    await asyncio.sleep(0)          # 让两条流都进入 _cond.wait()
    session.emit({"content": "hello"})

    r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), 1)
    assert r1["content"] == r2["content"] == "hello"
    await a.aclose()
    await b.aclose()


@pytest.mark.asyncio
async def test_no_client_id_keeps_legacy_behavior():
    mgr = StageRunManager()
    session = RunSession("r1", "research")
    session.emit({"content": "x"})
    session.status = "done"

    got = [ev async for ev in mgr.follow_subscription(session, 0, None)]
    assert [e["content"] for e in got if e["content"]] == ["x"]
    assert session._subscribers == {}


# ---------------------------------------------------------------------------
# 事件缓冲截断后的「终态必达」：阶段跑完必须让前端拿到收尾信号
#
# 前端只在收到 done / error 时刷新阶段总览与产出。缓冲上限（默认 5000 条）在真实场景
# 会被打穿——推理模型（qwen3 等）的 thought + content 是双流，70 秒就能超过；截断后
# 旧实现用绝对序号当下标，越界即判「取尽」并静默结束，done 永不送达，表现为「阶段跑完了，
# 但看板还停在旧状态、文档区还是空的，必须手工刷新页面」。
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_terminal_event_survives_buffer_truncation():
    """事件数远超缓冲上限且 done 已入缓冲尾部 → 订阅者仍必须收到 done。"""
    session = RunSession("r1", "research", max_events=5)
    for k in range(20):
        session.emit({"content": f"c{k}"})
    session.emit({"content": "", "done": True})
    session.status = "done"

    got = [ev async for ev in session.follow(0)]
    assert got[-1].get("done") is True


@pytest.mark.asyncio
async def test_stale_cursor_skips_dropped_content_but_still_gets_done():
    """前端 cursor 落在已丢弃区间且运行中 → 不重复推既有正文，但结束时仍收到 done。"""
    session = RunSession("r1", "research", max_events=5)
    for k in range(20):
        session.emit({"content": f"c{k}"})

    agen = session.follow(3)          # 已消费到第 3 条，早已被截断丢弃
    head = [await asyncio.wait_for(agen.__anext__(), 1) for _ in range(5)]
    assert all(e.get("content") for e in head)   # 补的是现存尾部，不是从头重放
    assert len({e["content"] for e in head}) == 5   # 无重复内容

    session.emit({"content": "", "done": True})
    session.status = "done"
    tail = [ev async for ev in agen]
    assert tail[-1].get("done") is True


@pytest.mark.asyncio
async def test_terminal_session_without_done_event_still_signals_completion():
    """会话已终态、缓冲取尽但没有 done 事件（被截断）→ 合成一条终态，不静默结束。"""
    session = RunSession("r1", "research", max_events=3)
    for k in range(10):
        session.emit({"content": f"c{k}"})
    session.status = "done"           # 模拟 done 事件已从缓冲丢失

    got = [ev async for ev in session.follow(0)]
    assert got[-1].get("done") is True


@pytest.mark.asyncio
async def test_terminal_error_session_reports_error_not_done():
    """error 终态补发 error 事件（前端据此提示失败），不能伪装成 done。"""
    session = RunSession("r1", "research")
    session.status = "error"
    session.error = "预算超限"

    got = [ev async for ev in session.follow(0)]
    assert got == [{"stage": "research", "error": "预算超限"}]
