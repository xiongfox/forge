"""
forge · 阶段运行后台任务管理器

把「阶段执行」与「HTTP 连接」解耦，使阶段运行在客户端断开（页面切换 / 刷新 / 关闭）后仍能
继续并完成落库：

- `StageRunManager` 维护 (requirement_id, stage, codebase_id) → RunSession 的注册表；
- `start()` 把 `orchestrator.run_stage` 作为独立 asyncio 后台任务启动，运行事件（正文 / 思考 /
  门禁 / done / error）写入 RunSession 的环形缓冲，并通知订阅者；
- SSE 端点改为「附加 / 订阅」：客户端断开只关闭该条 SSE 流，后台任务不受影响；草稿由后台任务
  在 `run_stage` 的 finally 中落库，与连接无关；
- 重连 / 刷新页面时，前端订阅同一 RunSession，从给定 cursor 补发缓冲事件并实时续看。

设计要点：
- `start()` 的「检查运行中 + 创建会话」关键区段无 await，保证原子，避免并发 POST 同时越过门禁
  起两条运行（同一需求同一阶段同一系统仍不允许并发执行，沿用旧约束）；多代码库下
  codebase_id 参与会话键，不同系统可并行运行彼此独立、互不挤占；
- 后台任务持有 asyncio.Lock（按 key）做防御性串行；
- 事件缓冲上限默认 5000 条，超出截断最旧，控制内存占用。
"""

import asyncio
import logging
from datetime import datetime
from typing import Dict, Any, Optional, AsyncIterator

logger = logging.getLogger(__name__)


class RunSession:
    """单个阶段运行会话：缓冲运行事件 + 通知订阅者。

    status: running / done / error / blocked（门禁拦截，未真正执行）
    events: 运行事件环形缓冲（dict 列表），供重连客户端从 cursor 补发
    """

    def __init__(self, requirement_id: str, stage: str, max_events: int = 5000,
                 codebase_id: str = None):
        self.requirement_id = requirement_id
        self.stage = stage
        self.codebase_id = codebase_id or ""
        self.status = "running"
        self.error: Optional[str] = None
        self.started_at = datetime.now().isoformat()
        self.finished_at: Optional[str] = None  # P1-3：终态时间，供周期清理判定
        self.events: list = []
        self.max_events = max_events
        self._cond = asyncio.Condition()
        self.task: Optional[asyncio.Task] = None
        # 同一客户端（浏览器标签页）的活跃 SSE 订阅：client_id -> 取消信号。
        # 重连时新订阅会替换旧订阅，避免两条流并存把正文重复推给同一个前端。
        self._subscribers: Dict[str, asyncio.Event] = {}

    def emit(self, event: dict) -> None:
        """追加事件（同步，保持 producers 顺序）并尽力通知等待中的订阅者。

        追加本身不需要锁（单线程 async，后台任务在两次 await 之间同步执行）；通知在锁内
        触发，保证等待中的 follow 被唤醒后能读到刚追加的事件。
        """
        self.events.append(event)
        if len(self.events) > self.max_events:
            self.events = self.events[-self.max_events:]

        async def _notify():
            async with self._cond:
                self._cond.notify_all()

        try:
            asyncio.ensure_future(_notify())
        except RuntimeError:
            # 无运行 loop（纯单测场景）：忽略通知，重连时仍可由缓冲补发
            pass

    def _mark(self, status: str, error: Optional[str] = None) -> None:
        async def _set():
            async with self._cond:
                self.status = status
                if error is not None:
                    self.error = error
                # P1-3：终态（done/error/blocked）记录结束时间，供周期清理判定
                if status in ("done", "error", "blocked"):
                    self.finished_at = datetime.now().isoformat()
                self._cond.notify_all()

        try:
            asyncio.ensure_future(_set())
        except RuntimeError:
            self.status = status
            if error is not None:
                self.error = error
            if status in ("done", "error", "blocked"):
                self.finished_at = datetime.now().isoformat()

    async def follow(self, cursor: int = 0) -> AsyncIterator[dict]:
        """从 cursor 处补发缓冲事件，之后阻塞等待实时事件，直至运行结束（done/error/blocked）。

        yield 必须在 `_cond` 锁**外**：否则订阅者在消费事件（SSE 序列化 / 网络写入）期间
        一直持有锁，第二个订阅者（另一个标签页）会永远阻塞在 `async with self._cond`，
        表现为「订阅无去重之外还互相卡死」。锁内只做「取一条 / 判终态 / 等待」。
        """
        i = max(0, cursor)
        while True:
            ev = None
            found = False
            async with self._cond:
                if i < len(self.events):
                    ev = self.events[i]
                    i += 1
                    found = True
                elif self.status in ("done", "error", "blocked"):
                    return
                else:
                    await self._cond.wait()
                    continue
            if found:
                yield ev


class StageRunManager:
    """(requirement_id, stage, codebase_id) → RunSession 的注册表 + 后台任务启动器。"""

    def __init__(self):
        self.orchestrator = None  # 由 server 启动时注入
        self.sessions: Dict[str, RunSession] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    @staticmethod
    def _key(requirement_id: str, stage: str, codebase_id: str = None) -> str:
        # 系统（代码库）参与会话键：多代码库下各系统各自独立运行同一阶段，互不挤占。
        # codebase_id 为空 → 兼容「无系统」旧键（f"{req}::{stage}"）。
        return f"{requirement_id}::{stage}::{codebase_id or ''}"

    def get_session(self, requirement_id: str, stage: str,
                    codebase_id: str = None) -> Optional[RunSession]:
        return self.sessions.get(self._key(requirement_id, stage, codebase_id))

    def is_running(self, requirement_id: str, stage: str, codebase_id: str = None) -> bool:
        s = self.get_session(requirement_id, stage, codebase_id)
        return bool(s and s.status == "running")

    def stage_sessions(self, requirement_id: str, stage: str) -> Dict[str, RunSession]:
        """该 (需求, 阶段) 下**所有系统**的运行会话，key = codebase_id（空串=无系统）。

        供并行扇出（一次在多个绑定系统上跑同一阶段）做聚合状态查询与整体取消：
        会话键本就含 codebase_id，这里只是按前缀归集，不改动任何并发约束。
        """
        prefix = f"{requirement_id}::{stage}::"
        return {k[len(prefix):]: s for k, s in self.sessions.items() if k.startswith(prefix)}

    def any_running(self, requirement_id: str, stage: str) -> bool:
        """该阶段是否还有任一系统的会话在跑（前端据此决定是否继续轮询聚合状态）。"""
        return any(s.status == "running"
                   for s in self.stage_sessions(requirement_id, stage).values())

    def begin_subscribe(self, session: RunSession,
                        client_id: Optional[str] = None) -> Optional[asyncio.Event]:
        """登记一条 SSE 订阅，返回该订阅的取消信号。

        同一 client_id 重复订阅（断线重连时旧连接尚未被服务端感知）时，先给旧订阅
        发取消信号再登记新的，保证任一客户端最多一条活跃流；不同 client_id 互不干扰，
        多标签页仍可各自续看。client_id 为空保持旧行为（不登记、不替换）。
        """
        if not client_id:
            return None
        prev = session._subscribers.get(client_id)
        if prev is not None:
            prev.set()
        cancel = asyncio.Event()
        session._subscribers[client_id] = cancel
        return cancel

    def end_subscribe(self, session: RunSession, client_id: Optional[str],
                      cancel: Optional[asyncio.Event]) -> None:
        """连接结束时注销；仅当登记项仍是本订阅才删，避免误删替代自己的新订阅。"""
        if not client_id or cancel is None:
            return
        if session._subscribers.get(client_id) is cancel:
            session._subscribers.pop(client_id, None)

    async def follow_subscription(self, session: RunSession, cursor: int = 0,
                                  client_id: Optional[str] = None) -> AsyncIterator[dict]:
        """一条 SSE 订阅的事件迭代器：补发 + 实时 + 客户端去重。

        与 ``session.follow`` 的差别只在生命周期管理：登记订阅、与「被替换」信号赛跑、
        结束时注销并关闭生成器。放在 manager 层使订阅语义可独立测试，API 层只负责
        把 dict 序列化成 ``data:`` 行。
        """
        cancel = self.begin_subscribe(session, client_id)
        stream = session.follow(cursor)
        try:
            while True:
                if cancel is None:
                    try:
                        ev = await stream.__anext__()
                    except StopAsyncIteration:
                        return
                else:
                    nxt = asyncio.ensure_future(stream.__anext__())
                    stopped = asyncio.ensure_future(cancel.wait())
                    done, pending = await asyncio.wait(
                        {nxt, stopped}, return_when=asyncio.FIRST_COMPLETED
                    )
                    for t in pending:
                        t.cancel()
                    if stopped in done:
                        # 收尾被取消的 __anext__，避免 async generator 未关闭告警
                        try:
                            await nxt
                        except (StopAsyncIteration, asyncio.CancelledError):
                            pass
                        return
                    try:
                        ev = nxt.result()
                    except StopAsyncIteration:
                        return
                yield ev
        finally:
            self.end_subscribe(session, client_id, cancel)
            try:
                await stream.aclose()
            except RuntimeError:
                # 生成器已被取消 / 正在收尾：后台运行不受影响
                pass

    def prune(self, max_age_hours: float = 24.0, terminal_tail: int = 200) -> int:
        """P1-3：清理终态（done/error/blocked）会话，释放事件缓冲占用的内存。

        - 终态且 finished_at 超过 ``max_age_hours`` 的会话：直接从注册表移除；
        - 仍在窗口内的终态会话：截断事件缓冲到最近 ``terminal_tail`` 条，避免数 MB 事件
          长期驻留（终态后客户端补发需求仅在短时间内，截断足够覆盖重连补发）。
        返回被移除的会话数。
        """
        now = datetime.now()
        removed = 0
        for key in list(self.sessions.keys()):
            s = self.sessions[key]
            if s.status not in ("done", "error", "blocked"):
                continue
            finished = None
            if s.finished_at:
                try:
                    finished = datetime.fromisoformat(s.finished_at)
                except Exception:
                    finished = None
            if finished is not None and (now - finished).total_seconds() > max_age_hours * 3600:
                del self.sessions[key]
                removed += 1
            elif len(s.events) > terminal_tail:
                # 窗口内终态会话：压缩事件缓冲，保留尾部供重连补发
                s.events = s.events[-terminal_tail:]
        return removed

    async def start(self, requirement_id: str, stage: str, **params):
        """启动（或拒绝）一次阶段运行。

        返回 `(session, None)`：新建会话并已在后台运行；
        返回 `(None, existing)`：已有运行中会话（调用方应 409 或改为订阅）。
        关键区段（检查 + 创建 + 登记 + 派发任务）无 await，保证原子，避免两个并发 POST
        同时越过门禁起两条运行。
        """
        cb = params.get("codebase_id")
        key = self._key(requirement_id, stage, cb)
        existing = self.sessions.get(key)
        if existing and existing.status == "running":
            return None, existing
        session = RunSession(requirement_id, stage, codebase_id=cb)
        self.sessions[key] = session
        session.task = asyncio.ensure_future(
            self._run(session, requirement_id, stage, **params))
        return session, None

    async def _run(self, session: RunSession, requirement_id: str, stage: str, **params):
        """后台执行协程：驱动 run_stage，事件写入会话缓冲，结束标记状态。

        与连接解耦：客户端断开只取消 SSE 流，本任务照常跑完并落库。
        """
        key = self._key(requirement_id, stage, params.get("codebase_id"))
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # 运行器判定失败（一条产出都没生成）时由 run_stage 发来 run_failed：
            # 记下原因，收尾时把会话标为 error——否则「跑完却什么都没有」会显示成「完成」，
            # 这在并行视图里等于把失败系统谎报成成功。
            failure: Optional[str] = None
            try:
                async for chunk in self.orchestrator.run_stage(
                    stage, requirement_id, **params
                ):
                    if isinstance(chunk, dict):
                        ev = dict(chunk)
                        ev.setdefault("stage", stage)
                        etype = ev.get("type")
                        if etype == "run_failed":
                            # 不转发给前端：失败原因已由正文流展示，这里只用于会话状态
                            failure = str(ev.get("reason") or "运行失败")
                            continue
                        if etype in (
                            "blocked_pending", "own_pending_blocked",
                            "review_config_required", "review_collect_failed",
                            "review_scope_unconfirmed",
                        ):
                            # 门禁拦截：未真正执行，标记 blocked 后结束本会话
                            session.emit(ev)
                            session._mark("blocked")
                            return
                    else:
                        ev = {"content": chunk, "stage": stage}
                    session.emit(ev)
                # 运行正常结束：补发结构化 done 标记（run_stage 自身已 yield 一条「已保存」文案，
                # 这里再补一个 done 便于前端干净判定终态并触发刷新）
                session.emit({"content": "", "done": True, "stage": stage})
                if failure:
                    session._mark("error", failure)
                else:
                    session._mark("done")
            except Exception as e:
                logger.error(f"阶段 {stage} 后台运行失败: {e}", exc_info=True)
                session.emit({"error": str(e), "stage": stage})
                session._mark("error", str(e))


# 全局单例（server 启动时把 orchestrator 注入 self.orchestrator）
run_manager = StageRunManager()
