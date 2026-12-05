"""SSE 传输约定（唯一实现）。

为什么单独成模块
----------------
阶段运行流与执行节点任务流是两个端点、两套事件来源，但「响应头 + 心跳 + 游标」这三件
事实质上是同一个契约。此前各写各的，结果只对了一半：

- 阶段运行流没有 `X-Accel-Buffering: no`，前面挂 nginx 时会攒满缓冲才下发，
  表现是「跑得很热闹但页面不动」；
- 两条流都没有心跳，空闲超过代理的 read timeout（常见 60s）就被判定连接失效，
  前端看到的是「莫名其妙断流」，而实际运行还在继续（后台任务与连接解耦，见
  `stage_run_manager`），于是用户以为跑挂了去点重跑，叠出第二条执行。

心跳用 SSE 注释行（`: ping`）而不是 data 事件：注释行不触发 `onmessage`，
不会污染事件语义，也不需要前端为它加分支（解析侧只要跳过非 `data:` 行即可）。

游标不在这里实现：谁产生事件谁负责 seq（`run_events` 的 seq / `RunSession` 的游标），
这一层只管「把源按 SSE 帧吐出去，并在静默时保活」。
"""

import asyncio
import json
from typing import Any, AsyncIterator, Dict, Optional

# 15s 是行业惯用值：既远小于常见 60s 代理超时，又不会在长跑里刷出太多垃圾帧。
HEARTBEAT_SECONDS = 15.0

# SSE 注释行：冒号开头的行被规范定义为可忽略注释，用作心跳。
PING_FRAME = ": ping\n\n"


def sse_headers() -> Dict[str, str]:
    """SSE 响应头。两个流端点必须共用，避免只修一处。"""
    return {
        # 事件流不能被任何中间层缓存：否则断线重连会拿到上一次的旧帧。
        "Cache-Control": "no-store",
        # nginx / ingress 默认缓冲响应体，SSE 会被攒到缓冲区满才下发。
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }


def frame(payload: Any) -> str:
    """把已序列化的字符串或任意可序列化对象包成一帧。

    调用方通常已自行 `json.dumps`（控制下 ensure_ascii=False，中文不转义），
    这里不再重复序列化字符串，避免出现「带引号的 JSON」。
    """
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f"data: {body}\n\n"


async def with_heartbeat(source: AsyncIterator[Any],
                         interval: Optional[float] = None) -> AsyncIterator[Any]:
    """给异步事件源加心跳；`source` 产出什么就透传什么，只在静默期插入 ping 帧。

    实现要点（踩过的坑）
    --------------------
    **不能**写成 `await asyncio.wait_for(agen.__anext__(), timeout)`：超时会让 wait_for
    取消底层 `__anext__`，CancelledError 被抛进源生成器，源就此中断——表现为「第一次
    静默之后整条流就死了」，比没有心跳更糟。

    正确做法是「预取一个未完成的 task，超时只发心跳、不取消它，下一轮继续 await 同一个
    task」。这样心跳与取事件互不干扰，源的语义（含 finally 清理）也不会被破坏。
    """
    interval = HEARTBEAT_SECONDS if interval is None else interval
    agen = source.__aiter__()
    pending: Optional[asyncio.Future] = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(agen.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield PING_FRAME
                continue
            fut, pending = pending, None
            try:
                item = fut.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        # 消费方提前退出（前端 abort / 生成器被 close）时，把预取中的那次读取收掉，
        # 否则会留下一个永远 pending 的 task 和一条没关的数据库游标。
        if pending is not None and not pending.done():
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, StopAsyncIteration):
                pass
            except Exception:
                pass


def should_ping(last_write: float, now: float,
                interval: Optional[float] = None) -> bool:
    """轮询式端点的心跳判据：距上次写字节超过间隔就该发 ping。

    这类端点的事件不是靠 await 源拿到，而是循环查库（见 `api/agent.py` 的任务流），
    套不上 `with_heartbeat`，只能由循环自己按时间判断。
    """
    interval = HEARTBEAT_SECONDS if interval is None else interval
    return (now - last_write) >= interval
