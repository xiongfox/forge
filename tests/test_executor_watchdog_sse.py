"""执行器看门狗与 SSE 保活的回归测试。

这两处都属于「静默失效」类缺陷：没有异常、没有日志、界面也不报错，只是把 30 分钟的
额度耗在一个已经卡死的进程上，或者让代理在 60s 后掐断一条其实还在工作的流。
所以测试必须打在判据本身，而不是「有没有抛异常」。
"""

import asyncio
import time

import pytest

from forge.runners.watchdog import REASON_IDLE, REASON_WALL, ExecWatchdog
from forge.sse import PING_FRAME, frame, should_ping, sse_headers, with_heartbeat


# ----------------------------- 看门狗 -----------------------------


def test_verdict_none_when_fresh():
    wd = ExecWatchdog(exec_timeout=60, idle_timeout=30)
    assert wd.verdict() is None


def test_verdict_idle_when_no_output():
    clock = {"t": 100.0}
    wd = ExecWatchdog(exec_timeout=600, idle_timeout=30,
                      clock=lambda: clock["t"])
    clock["t"] += 29
    assert wd.verdict() is None
    clock["t"] += 2          # 静默 31s，未到总时长
    assert wd.verdict() == REASON_IDLE


def test_verdict_wall_beats_idle():
    """两个判据同时命中时报总时长：那才是「任务太大」的可执行结论。"""
    clock = {"t": 0.0}
    wd = ExecWatchdog(exec_timeout=60, idle_timeout=10, clock=lambda: clock["t"])
    clock["t"] = 61
    assert wd.verdict() == REASON_WALL


def test_touch_resets_idle_only():
    clock = {"t": 0.0}
    wd = ExecWatchdog(exec_timeout=60, idle_timeout=10, clock=lambda: clock["t"])
    clock["t"] = 9
    wd.touch()
    clock["t"] = 18          # 距上次 touch 9s，距启动 18s
    assert wd.verdict() is None
    clock["t"] = 61          # 总时长仍会兜住
    assert wd.verdict() == REASON_WALL


@pytest.mark.asyncio
async def test_run_stops_on_idle_and_records_reason():
    calls = []

    async def on_stop(why):
        calls.append(why)

    wd = ExecWatchdog(exec_timeout=60, idle_timeout=0.05, on_stop=on_stop,
                      is_alive=lambda: True, tick=0.01)
    task = asyncio.ensure_future(wd.run())
    await asyncio.sleep(0.15)
    assert task.done(), "静默超阈值后看门狗应结束自身循环"
    assert calls == [REASON_IDLE]
    assert wd.reason == REASON_IDLE


@pytest.mark.asyncio
async def test_run_keeps_quiet_when_touched():
    calls = []

    async def on_stop(why):
        calls.append(why)

    wd = ExecWatchdog(exec_timeout=60, idle_timeout=0.08, on_stop=on_stop,
                      is_alive=lambda: True, tick=0.01)
    task = asyncio.ensure_future(wd.run())
    deadline = time.monotonic() + 0.25
    while time.monotonic() < deadline:
        wd.touch()           # 模拟持续有 stdout
        await asyncio.sleep(0.02)
    assert calls == []
    assert wd.reason is None
    task.cancel()


@pytest.mark.asyncio
async def test_run_exits_when_process_already_dead():
    """进程已退出就不该再判超时（否则会把正常结束误报成被终止）。"""
    calls = []

    async def on_stop(why):
        calls.append(why)

    wd = ExecWatchdog(exec_timeout=0.01, idle_timeout=0.01, on_stop=on_stop,
                      is_alive=lambda: False, tick=0.01)
    await asyncio.wait_for(wd.run(), timeout=1)
    assert calls == []
    assert wd.reason is None


# ----------------------------- SSE -----------------------------


def test_sse_headers_disable_proxy_buffering():
    h = sse_headers()
    # 缺这个头，nginx 会把事件攒在缓冲区，表现为「跑得很热闹但页面不动」
    assert h["X-Accel-Buffering"] == "no"
    assert h["Cache-Control"] == "no-store"


def test_frame_does_not_double_encode_strings():
    assert frame("已序列化") == "data: 已序列化\n\n"
    # 对象走 json.dumps，中文不转义
    assert frame({"stage": "调研"}) == 'data: {"stage": "调研"}\n\n'


def test_should_ping_uses_interval():
    assert should_ping(0.0, 14.9, interval=15) is False
    assert should_ping(0.0, 15.0, interval=15) is True


@pytest.mark.asyncio
async def test_with_heartbeat_emits_ping_without_killing_source():
    """关键回归：心跳不能中断事件源。

    用 wait_for 实现时，超时会取消底层 __anext__，源就此死掉——表现为「第一次静默
    之后整条流再没有事件」。这里断言静默期发了 ping，且之后仍能收到新事件。
    """
    produced = []

    async def source():
        produced.append("start")
        await asyncio.sleep(0.12)     # 第一个静默窗口，应触发 heartbeat
        yield "first"
        await asyncio.sleep(0.12)     # 第二个静默窗口
        yield "second"

    chunks = []
    async for c in with_heartbeat(source(), interval=0.03):
        chunks.append(c)

    pings = [c for c in chunks if c == PING_FRAME]
    events = [c for c in chunks if c != PING_FRAME]
    assert len(pings) >= 2, f"静默期应发心跳，实际 chunks={chunks}"
    assert events == ["first", "second"], "心跳不得吞掉或终止源事件"


@pytest.mark.asyncio
async def test_with_heartbeat_passes_through_without_idle():
    async def source():
        for i in range(3):
            yield i

    chunks = [c async for c in with_heartbeat(source(), interval=5)]
    assert chunks == [0, 1, 2]


@pytest.mark.asyncio
async def test_with_heartbeat_closes_source_on_early_exit():
    """消费方提前退出（前端 abort）时必须收掉预取中的读取，否则留下悬挂 task。"""
    closed = {"v": False}

    async def source():
        try:
            await asyncio.sleep(10)
            yield "never"
        finally:
            closed["v"] = True

    agen = with_heartbeat(source(), interval=0.05)
    await agen.__anext__()          # 拿到第一个心跳帧
    await agen.aclose()
    await asyncio.sleep(0.1)
    assert closed["v"] is True
