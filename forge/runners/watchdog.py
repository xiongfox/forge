"""执行器看门狗：两条独立判据，缺一不可。

为什么需要两条
--------------
自研路径走 httpx，`read_timeout` 天然是「两次读到数据的最长间隔」——静默就会超时。
执行器路径走子进程直读，此前只有 wall-clock 兜底，于是有两种失效形态：

1. **活得久**：任务本身失控（死循环、反复重试），需要总时长上限；
2. **卡住但没死**：等 stdin、等网络、工具调用无返回。进程还在、token 还在烧，
   但一个字都不输出。只有静默判据能抓到它——否则要空等满总时长。

判据不能合并成一个「超时」：前者该调大总时长，后者该查交互式提示，排查方向完全不同。
`reason` 因此区分 `timeout` / `stalled`，收尾文案各自给建议。

为什么独立成模块
----------------
这段逻辑原来嵌在 `_run_shell_stream` 里（约 900 行的生成器），只能靠起真实子进程验证。
抽出来后时钟、阈值、终止回调都能注入，单测不需要 claude/codex CLI，也不会真的杀进程。
"""

import asyncio
import time
from typing import Any, Callable, Optional

# 判据取值。与 `store.runs_store.FAILURE_REASONS` 的约定：两类都归入 `timeout`
# （闭集不新增取值），差异写进 `reason_detail`。
REASON_WALL = "timeout"
REASON_IDLE = "stalled"


class ExecWatchdog:
    """轮询式看门狗。

    用法::

        wd = ExecWatchdog(exec_timeout=1800, idle_timeout=600, is_alive=..., on_stop=...)
        task = asyncio.ensure_future(wd.run())
        ...
        wd.touch()        # 每读到一次 stdout 就调用
        ...
        task.cancel()
        if wd.reason: ...  # 由收尾段生成诊断

    参数
    ----
    exec_timeout / idle_timeout : 总时长与静默阈值（秒）。非正值会被钳到 0.001，
        便于测试用极小值；生产由环境变量解析后传入，不做「小于某值就取默认」的猜测。
    is_alive                    : 返回子进程是否还在跑。进程退出后循环自然结束，
        避免对着已退出的 pid 发信号。
    on_stop                     : 异步回调，参数为原因（"timeout" / "stalled"）。
        **必须幂等**：看门狗只调一次，但调用方可能因取消竞态重复收到。
    tick                        : 轮询间隔；缺省按静默阈值的 1/4 取，限制在 [0.01, 5]。
    clock                       : 时钟，缺省 `time.monotonic`（不受系统时间调整影响）。
    """

    def __init__(self, *, exec_timeout: float, idle_timeout: float,
                 is_alive: Optional[Callable[[], bool]] = None,
                 on_stop: Optional[Callable[[str], Any]] = None,
                 tick: Optional[float] = None,
                 clock: Optional[Callable[[], float]] = None):
        self._exec_timeout = max(0.001, float(exec_timeout))
        self._idle_timeout = max(0.001, float(idle_timeout))
        self._is_alive = is_alive
        self._on_stop = on_stop
        self._clock = clock or time.monotonic
        self._started = self._clock()
        self._last = self._started
        if tick is None:
            tick = max(0.01, min(5.0, self._idle_timeout / 4))
        self._tick = max(0.001, float(tick))
        # None | "timeout" | "stalled"：供收尾段判断要不要补 fatal 事件
        self.reason: Optional[str] = None

    # ---- 活性信号 ----

    def touch(self) -> None:
        """刷新活性时间。粒度以「读到的字节」为准，不以「解析出的事件」为准：
        输出无法解析（parse_miss）的进程仍是活的，不该被判静默。"""
        self._last = self._clock()

    def verdict(self) -> Optional[str]:
        """当前应判定的原因；都没有则 None。纯函数，便于测试与外部排查。"""
        now = self._clock()
        if now - self._started >= self._exec_timeout:
            return REASON_WALL
        if now - self._last >= self._idle_timeout:
            return REASON_IDLE
        return None

    # ---- 协程 ----

    async def run(self) -> None:
        try:
            while self._is_alive is None or self._is_alive():
                await asyncio.sleep(self._tick)
                why = self.verdict()
                if not why:
                    continue
                if self.reason is None:
                    self.reason = why
                if self._on_stop is not None:
                    await self._on_stop(why)
                return
        except asyncio.CancelledError:
            # 父生成器收尾会 cancel 本任务：这是正常退出路径，不是异常。
            return
