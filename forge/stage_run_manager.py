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
import time
from datetime import datetime
from typing import Dict, Any, Optional, AsyncIterator

logger = logging.getLogger(__name__)

# 单机运行的锁 TTL：阶段运行偶尔会跑很久（长提示词 + 慢模型），
# 这里给 4 小时，并在运行过程中定期续期；真正的兜底是「运行结束释放」。
LOCAL_RUN_LOCK_TTL = 4 * 3600
# 续期间隔：与 TTL 相比足够密（10 分钟一次），不会出现「跑到一半锁过期」
_LOCK_RENEW_INTERVAL = 600


def lock_message(holder: Dict[str, Any]) -> str:
    """「谁在什么时候、在哪台机器上占着这个需求」的唯一文案实现。

    为什么单独抽一个函数：这句话有 4 处出口（单机运行 409、Agent 建任务 409、
    扇出/并行组的 locked 明细、前端占用条），各写一份必然漂移（历史上就出现过
    「当前在 MacBook-A」与「当前在 本机」两种说法描述同一把锁）。判据与文案都只留一处。
    """
    h = holder or {}
    who = h.get("holder_user") or "其他成员"
    node = h.get("holder_node") or "尚未被节点认领"
    stage = h.get("holder_stage") or "任务"
    since = str(h.get("acquired_at") or "").replace("T", " ")[:19]
    when = f" 于 {since}" if since else ""
    return (f"该需求正在执行：{who}{when} 发起「{stage}」，当前在 {node}。"
            f"同一需求同一时刻只允许一次执行——请等待其结束，"
            f"或由管理员强制释放占用。")


class RequirementLocked(RuntimeError):
    """需求已被另一次执行占用（跨节点 / 跨通道互斥）。

    为什么不用「返回 (None, existing)」表示：那个返回值表示「本进程里同一阶段已在跑，
    去订阅它就行」；而锁冲突表示「**别人的**执行占着这个需求，本机无从订阅」——
    两者的前端处置完全不同（续看 vs 等/强制释放），不能混成同一种结果。
    """

    def __init__(self, holder: Dict[str, Any] = None):
        self.holder = holder or {}
        super().__init__(self.message())

    def message(self) -> str:
        return lock_message(self.holder)


# 会话终态：事件流到此结束，订阅者必须收到「收尾信号」才能触发一次刷新。
_TERMINAL_STATUSES = ("done", "error", "blocked")
# 本身就是「收尾信号」的事件类型（前端收到即终止消费）。
_TERMINAL_EVENT_TYPES = frozenset({
    "blocked_pending", "interaction_ledger_blocked", "own_pending_blocked",
    "review_config_required", "review_collect_failed", "review_scope_unconfirmed",
    # 代码可信门禁：绑定分支与本地检出不一致，未执行即拦截
    "binding_untrusted",
})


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
        # P0-1 / M1-1：结构化失败原因（10 值之一），由 run_failed 事件写入；
        # 供 M1-2 的 stage_runs 埋点与前端按 reason 分流展示。None = 无结构化原因。
        self.failure_reason: Optional[str] = None
        # P0-4 / M1-2：一次 start = 一个 attempt，stage_runs 按它覆盖写三次。
        from .store.runs_store import new_attempt_no
        self.attempt_no = new_attempt_no()
        self.started_at = datetime.now().isoformat()
        # 需求锁：单机运行与团队节点运行共用同一把锁（并发控制只允许有一套实现）。
        # 运行结束（含异常 / 取消）在 _run 的 finally 里释放。
        self.lock_task_id: Optional[str] = None
        self.lock_scope_key: str = ""
        self.finished_at: Optional[str] = None  # P1-3：终态时间，供周期清理判定
        self.events: list = []
        self.max_events = max_events
        # 已从缓冲头部丢弃的事件数。订阅者的 cursor 是**绝对序号**（自会话开始累计），
        # 截断后必须用它把绝对序号映射回当前列表下标，否则下标会越过缓冲长度，
        # 表现为「订阅者提前判定取尽 → 流关闭 → 终态事件（done）丢失」。
        self.dropped = 0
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
        overflow = len(self.events) - self.max_events
        if overflow > 0:
            # 记下丢弃条数：`follow` 用 `cursor - dropped` 换算下标。漏记会让所有
            # 长时间运行（推理模型 thought + content 双流，70s 就能超 5000 条）的订阅者
            # 在下标越界后被判「取尽」，从而**丢失终态 done 事件**——前端因此不刷新，
            # 阶段跑完但看板 / 文档仍是旧的，只能手工刷新页面（真实事故）。
            self.events = self.events[overflow:]
            self.dropped += overflow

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

    def _terminal_event(self) -> dict:
        """合成一条终态事件：缓冲被截断 / 取尽但收尾信号从未送达时的兜底。

        前端只在收到终态事件时刷新阶段总览与产出。会话已进入 done/error 却静默结束，
        用户就会看到「阶段跑完了，但看板还停在旧状态、文档区还是空的」——必须手工刷新。
        """
        base = {"stage": self.stage}
        if self.status == "error":
            return {**base, "error": self.error or "运行失败"}
        # done / blocked 一律用 done：前端的收尾动作（刷新）是一致的，门禁明细早已在
        # 缓冲里推送过，这里只为触发收尾。
        return {**base, "content": "", "done": True}

    async def follow(self, cursor: int = 0) -> AsyncIterator[dict]:
        """从 cursor 处补发缓冲事件，之后阻塞等待实时事件，直至运行结束（done/error/blocked）。

        yield 必须在 `_cond` 锁**外**：否则订阅者在消费事件（SSE 序列化 / 网络写入）期间
        一直持有锁，第二个订阅者（另一个标签页）会永远阻塞在 `async with self._cond`，
        表现为「订阅无去重之外还互相卡死」。锁内只做「取一条 / 判终态 / 等待」。

        cursor 是**绝对序号**（自会话开始累计），而缓冲会因 `max_events` 截断，因此下标
        必须用 `cursor - dropped` 换算；并且**终态信号保证必达**（见下方两处兜底）：
        长跑（推理模型 thought+content 双流，70s 就能超 5000 条）一旦截断，旧实现会让
        订阅者下标越界后直接判「取尽」，done 事件永不送达，前端因此不刷新。
        """
        i = max(0, cursor)
        terminal_delivered = False
        while True:
            ev = None
            found = False
            synth = False
            async with self._cond:
                idx = i - self.dropped
                if idx < 0:
                    # 前端进度早于缓冲起点：中间事件已被丢弃，补不回来了。不再逐条补发
                    # （否则会把现存事件当新内容重复推一遍造成正文翻倍），只保证终态送达。
                    i = self.dropped
                    if self.status in _TERMINAL_STATUSES:
                        if terminal_delivered:
                            return
                        synth = terminal_delivered = True
                elif idx < len(self.events):
                    ev = self.events[idx]
                    i += 1
                    found = True
                elif self.status in _TERMINAL_STATUSES:
                    # 缓冲已取尽且会话终态：若收尾信号从未送出（被截断 / 异常），
                    # 补一条合成终态，绝不静默结束。
                    if terminal_delivered:
                        return
                    synth = terminal_delivered = True
                else:
                    await self._cond.wait()
                    continue
            if found:
                if (ev.get("done") or ev.get("error")
                        or ev.get("type") in _TERMINAL_EVENT_TYPES):
                    terminal_delivered = True
                yield ev
            elif synth:
                yield self._terminal_event()
                return


class StageRunManager:
    """(requirement_id, stage, codebase_id) → RunSession 的注册表 + 后台任务启动器。"""

    def __init__(self):
        self.orchestrator = None  # 由 server 启动时注入
        # P0-4 / M1-2：运行埋点存储，由 server 启动时注入（未注入则埋点 no-op，
        # 保证纯单测 / 无 store 场景行为不变）。
        self.run_store = None
        # 需求锁存储：与 agent 通道共用同一个 ForgeDB（单一锁实现）。
        # 未注入（单测 / 文件模式）时不做互斥——此时也没有跨进程并发可言。
        self.forge_db = None
        self.sessions: Dict[str, RunSession] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    async def _record_run(self, session: "RunSession", **fields) -> None:
        """按 attempt_no 覆盖写一条 stage_runs 记录。

        埋点是观测手段，**绝不能让它的失败影响阶段执行**——故整体 try/except 吞掉，
        只记 warning。写入三次（running / 预检拒绝 / 终态）由调用方在不同时机触发。
        """
        store = self.run_store
        if store is None:
            return
        try:
            from .store.runs_store import PENDING_FIELDS
            rec = {
                "attempt_no": session.attempt_no,
                "requirement_id": session.requirement_id,
                "stage_id": session.stage,
                "codebase_id": session.codebase_id,
                "started_at": session.started_at,
                # 预算字段数据源在 P0-5/6/8，本轮显式标注未采集，绝不填 0/猜测值。
                "pending_fields": list(PENDING_FIELDS),
            }
            rec.update(fields)
            await store.upsert_run(rec)
        except Exception as e:
            logger.warning(f"stage_runs 埋点写入失败（不影响阶段执行）: {e}")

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
                # 窗口内终态会话：压缩事件缓冲，保留尾部供重连补发。
                # 同样要累计 dropped，否则重连的 cursor 换算会退回「绝对序号 = 下标」的
                # 错误假设，订阅者下标越界后直接收不到终态。
                cut = len(s.events) - terminal_tail
                s.events = s.events[cut:]
                s.dropped += cut
        return removed

    async def reconcile_orphans(self) -> int:
        """启动时收敛上次进程遗留的运行记录，并清空进程内的会话 / 锁表。

        为什么是「收敛」而不是「恢复」：`RunSession` 持有 `asyncio.Task`，协程栈不可
        序列化，进程退出后任务就没了。假装能续跑会让界面显示「还在跑」而实际不动，
        比明确标注「已中断、请重跑」更糟。所以这里只做两件事：

        1. 把 stage_runs 里遗留的 `running` 记为 `interrupted`（可观测性诚实，统计不虚高）；
        2. 清空 `sessions` / `_locks`，避免旧键占位影响新运行（不同需求 / 系统按 key 隔离）。

        返回被标记的记录数。存储未注入（纯单测场景）时静默跳过。
        """
        self.sessions.clear()
        self._locks.clear()
        store = self.run_store
        if store is None:
            return 0
        try:
            marked = await store.mark_interrupted_runs()
        except Exception as e:
            logger.warning(f"收敛遗留运行记录失败（不影响启动）: {e}")
            return 0
        if marked:
            logger.warning(
                f"检测到 {marked} 条上次进程遗留的 running 记录，已标记为 interrupted："
                "任务已随进程结束、不会自动续跑，需要的话请手动重跑对应阶段。"
            )
        return marked

    async def start(self, requirement_id: str, stage: str, **params):
        """启动（或拒绝）一次阶段运行。

        返回 `(session, None)`：新建会话并已在后台运行；
        返回 `(None, existing)`：已有运行中会话（调用方应 409 或改为订阅）。
        关键区段（检查 + 创建 + 登记 + 派发任务）无 await，保证原子，避免两个并发 POST
        同时越过门禁起两条运行。
        """
        cb = params.get("codebase_id")
        # 调用方身份只用于锁记录（谁在跑），不参与执行；
        # 用下划线前缀且在此 pop，避免被透传给 run_stage 变成非法参数。
        user = params.pop("_user", None)
        # 并行组（同系统内多个阶段同时起跑）是用户显式要求的并发，
        # 不能让它抢同一把需求锁——否则组内第二个阶段必然失败。
        skip_lock = bool(params.pop("_skip_lock", False))
        key = self._key(requirement_id, stage, cb)
        existing = self.sessions.get(key)
        if existing and existing.status == "running":
            return None, existing

        # 需求级互斥：先抢锁再建会话。抢不到说明**别人**（另一台机器 / 另一条通道）
        # 正在跑这个需求，本机没有可订阅的会话，只能等或由管理员释放。
        session = RunSession(requirement_id, stage, codebase_id=cb)
        session.lock_scope_key = cb or ""
        if skip_lock:
            # 不持锁：release / renew 看到 lock_task_id 为空会自动跳过
            session.lock_task_id = None
        else:
            session.lock_task_id = f"local_{session.attempt_no}"
            await self._acquire_lock(requirement_id, session, stage, user)

        self.sessions[key] = session
        session.task = asyncio.ensure_future(
            self._run(session, requirement_id, stage, **params))
        # 锁的释放挂在任务结束回调上：正常完成 / 异常 / 取消都会走到这里。
        # 为什么不写在 _run 的 finally 里：_run 有 4 个返回点，逐个加 finally 容易漏；
        # done_callback 是「任务生命周期」的唯一收口。
        session.task.add_done_callback(
            lambda _t, s=session: asyncio.ensure_future(self._release_lock(s)))
        return session, None

    async def _acquire_lock(self, requirement_id: str, session: "RunSession",
                            stage: str, user=None) -> None:
        """抢需求锁；抢不到抛 `RequirementLocked`。未注入 DB（单测 / 文件模式）时跳过。"""
        db = self.forge_db
        if db is None or not getattr(session, "lock_task_id", None):
            return
        out = await db.acquire_requirement_lock(
            requirement_id, session.lock_task_id, user=user, stage=stage,
            ttl_seconds=LOCAL_RUN_LOCK_TTL, scope_key=session.lock_scope_key)
        if not out.get("acquired"):
            raise RequirementLocked(out.get("holder") or {})

    async def _renew_lock(self, session: "RunSession") -> None:
        db = self.forge_db
        if db is None or not getattr(session, "lock_task_id", None):
            return
        try:
            await db.renew_requirement_lock(
                session.requirement_id, session.lock_task_id,
                ttl_seconds=LOCAL_RUN_LOCK_TTL, scope_key=session.lock_scope_key)
        except Exception as e:  # 续期失败不该中断正在跑的阶段（锁到期后会被清理）
            logger.warning("需求锁续期失败（继续运行）：%s", e)

    async def _release_lock(self, session: "RunSession") -> None:
        db = self.forge_db
        if db is None or not getattr(session, "lock_task_id", None):
            return
        try:
            await db.release_requirement_lock(
                session.requirement_id, task_id=session.lock_task_id,
                scope_key=session.lock_scope_key, reason="单机运行结束")
        except Exception as e:
            logger.warning("需求锁释放失败（将在 TTL 后自动过期）：%s", e)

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
            # P0-4 / M1-2：本次运行的"计划配置"留痕（实际 served_by 数据源在 P0-5，留空）。
            planned = {
                "planned_provider": params.get("provider"),
                "planned_model": params.get("model"),
                "planned_mode": params.get("mode"),
                "planned_fix_mode": params.get("fix_mode"),
            }
            # ① start：status=running + planned 配置（预算字段在 pending_fields 里标注未采集）
            await self._record_run(session, status="running", outcome=None,
                                   **{k: v for k, v in planned.items()})
            try:
                last_renew = time.monotonic()
                async for chunk in self.orchestrator.run_stage(
                    stage, requirement_id, **params
                ):
                    # 长阶段定期续锁：TTL 4 小时对绝大多数运行足够，
                    # 但「跑到一半锁过期被别的节点抢走」这种事故不该由时长决定。
                    if time.monotonic() - last_renew >= _LOCK_RENEW_INTERVAL:
                        last_renew = time.monotonic()
                        await self._renew_lock(session)
                    if isinstance(chunk, dict):
                        ev = dict(chunk)
                        ev.setdefault("stage", stage)
                        etype = ev.get("type")
                        if etype == "run_failed":
                            # 不转发给前端：失败原因已由正文流展示，这里只用于会话状态。
                            # P0-1 / M1-1：结构化 failure_reason（10 值）单独存 session，
                            # 供 M1-2 的 stage_runs 埋点按 reason 分流；session.error 仍用
                            # 展示文案 reason（用户可见的排查提示），两者不可混用。
                            session.failure_reason = ev.get("failure_reason") or None
                            failure = str(ev.get("reason") or "运行失败")
                            # 人类可读的错误正文优先（run_failed.reason_detail）；
                            # 没有时回落到结构化码（老路径兼容）。
                            failure_detail = ev.get("reason_detail") or None
                            continue
                        if etype in (
                            "blocked_pending", "interaction_ledger_blocked",
                            "own_pending_blocked", "review_config_required",
                            "review_collect_failed", "review_scope_unconfirmed",
                            "binding_untrusted",
                        ):
                            # 门禁拦截：未真正执行，标记 blocked 后结束本会话。
                            # P0-4：拦截同样要落记录（outcome=blocked，不计入失败率分母）。
                            session.emit(ev)
                            session._mark("blocked")
                            await self._record_run(
                                session, status="blocked", outcome="blocked",
                                blocked_type=etype, finished_at=datetime.now().isoformat(),
                                **{k: v for k, v in planned.items()})
                            return
                    else:
                        ev = {"content": chunk, "stage": stage}
                    session.emit(ev)
                # 运行正常结束：补发结构化 done 标记（run_stage 自身已 yield 一条「已保存」文案，
                # 这里再补一个 done 便于前端干净判定终态并触发刷新）
                session.emit({"content": "", "done": True, "stage": stage})
                if failure:
                    session._mark("error", failure)
                    # ③ 终态：有 run_failed → failed + 结构化 reason（按 reason 分流）
                    await self._record_run(
                        session, status="error", outcome="failed",
                        failure_reason=session.failure_reason,
                        reason_detail=(failure_detail or failure)[:300],
                        finished_at=datetime.now().isoformat(),
                        **{k: v for k, v in planned.items()})
                else:
                    session._mark("done")
                    # ③ 终态：正常完成。注：degraded（如 length 截断）的精细态在 M4
                    # 七态状态机接入后再细分；本轮先记 success（P0-4 要求的骨架）。
                    await self._record_run(
                        session, status="done", outcome="success",
                        failure_reason=None, finished_at=datetime.now().isoformat(),
                        **{k: v for k, v in planned.items()})
            except asyncio.CancelledError:
                # P0-4：取消也是终态，必须留痕（reason=cancelled，不计入失败率）。
                session._mark("cancelled")
                await self._record_run(
                    session, status="cancelled", outcome="cancelled",
                    failure_reason="cancelled", finished_at=datetime.now().isoformat(),
                    **{k: v for k, v in planned.items()})
                raise
            except Exception as e:
                logger.error(f"阶段 {stage} 后台运行失败: {e}", exc_info=True)
                session.emit({"error": str(e), "stage": stage})
                session._mark("error", str(e))
                # ③ 终态：编排层异常 → failed + upstream_error（兜底，具体分类在 P1-1）
                await self._record_run(
                    session, status="error", outcome="failed",
                    failure_reason="upstream_error", reason_detail=str(e)[:300],
                    finished_at=datetime.now().isoformat(),
                    **{k: v for k, v in planned.items()})


# 全局单例（server 启动时把 orchestrator 注入 self.orchestrator）
run_manager = StageRunManager()
