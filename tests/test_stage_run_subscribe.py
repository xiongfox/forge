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
    assert [e["content"] for e in got] == ["b"]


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
    assert [e["content"] for e in got] == ["x"]
    assert session._subscribers == {}
