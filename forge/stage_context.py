"""阶段运行态容器（StageContext）—— 状态收口的唯一归口。

## 为什么需要这个模块

Mixin 拆分之后，运行态一度散落在各 Mixin 里，靠 `getattr(self, "_x", {})` 懒初始化：

- `_build_changes_by_cb` / `_build_check_by_cb` / `_test_check_by_cb` 挂在**编排器单例**上，
  同一 codebase 的两个需求并发跑 build 时槽位会互相覆盖；为此 `run_stage` 每轮开头
  手工 `pop(cb_key)` 清槽位，而清槽位的时机本身又是一处需要靠注释维护的约定。
- `_prompt_health_cache` / `_all_custom_stages` 是**实例级缓存**，却与运行态混在一起，
  生命周期与「一次运行」完全不同（前者要跨 run 复用，后者必须每轮全新）。
- `_last_build_result` 只在 shell 运行器里写、由测试读取，没有归属声明。

本模块把三类状态分开声明，各自有明确的生命周期：

| 类型 | 归属 | 生命周期 | 隔离维度 |
|---|---|---|---|
| `RunState` | 一次 `run_stage` 调用 | 随 run 产生 / 销毁 | `contextvars`，并发 run 互不可见 |
| `ConfigCache` | 编排器实例 | 进程级，跨 run 复用 | 实例级（多实例各自持有） |
| `ledger_locks` / `facts_locks` | 编排器实例 | 进程级 | 按 requirement_id 分键 |

## 纪律

新增**运行态**一律加到 `RunState`，不要回退成 `self._xxx = {}`；
新增**配置缓存**加到 `ConfigCache`。`tests/test_architecture.py` 有守卫扫描旧属性名，
`tests/test_stage_context.py` 有并发隔离与作用域回收的断言。

## 为什么用 contextvars 而不是实例属性

`run_stage` 是 async generator，每次 `asend` 都在该 generator 自己的 context 中执行
（PEP 567 语义：generator 捕获创建时的 context）。因此对同一个编排器实例：
两个需求并发 run 各自 `_CURRENT_RUN.set()`，互不可见；递归调用
（反思自动修复会递归 `run_stage`）内层 set / reset 也是干净的栈语义，
不需要传参、不需要加锁、不需要在 finally 里「记得清干净」。
"""

import asyncio
import contextvars
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class RunState:
    """一次阶段运行（`run_stage` 的一次调用）的可变状态。

    按 codebase 分槽（键 = `codebase_id or ""`）：跨库运行时一次 run 内会依次处理
    多个系统，各自的结果不能互相覆盖——但**跨 run 必须彼此不可见**，这正是把它
    从实例属性挪到 contextvar 的原因。
    """

    requirement_id: str = ""
    codebase_id: str = ""
    # 构建（执行器直接改码）检测到的变更文件：仅 build + shell 模式填充
    build_changes: Dict[str, Any] = field(default_factory=dict)
    # 本地构建/编译验证的客观结果：仅 build 阶段填充，喂给运行后反思作硬证据
    build_check: Dict[str, Any] = field(default_factory=dict)
    # 自动化测试验证的客观结果：仅 test 阶段填充，与 build_check 同构
    test_check: Dict[str, Any] = field(default_factory=dict)
    # 本次运行**确实注入过** `{code_facts}` 的记号：{codebase_key: 水位线}。
    # 由运行器在渲染清单非空时写入，`run_stage` 落草稿时透传成阶段状态的 `facts_stamp`。
    # 确认门的代码引用判定只对有水位线的产出生效——没有清单的产出不是「造假」，是「没料」。
    facts_stamp: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # shell 运行器最近一次产出的正文（测试据其断言「正文提取」正确；
    # 注意它**不是**构建变更检测的输入——变更检测读的是 git 状态）
    last_build_result: Optional[str] = None

    def clear_slot(self, codebase_id: Optional[str] = None) -> None:
        """清掉某个 codebase 槽位（同一 run 内重跑同一系统时用）。"""
        key = codebase_id or ""
        for d in (self.build_changes, self.build_check, self.test_check, self.facts_stamp):
            d.pop(key, None)


@dataclass
class ConfigCache:
    """实例级、可跨 run 复用的只读缓存。

    与 `RunState` 的区别：这些值在进程生命周期内有效（自定义阶段定义不会每次 run 变），
    清掉只是「下次重扫一遍」，不会导致结论错误。
    """

    # 自定义阶段索引：{stage_id: 定义}。None 表示尚未预热（首次 access 时建空表）。
    custom_stages: Optional[Dict[str, Dict[str, Any]]] = None

    # 提示词退化检测：{(stage_id, prompt_key): {...}}，无退化时无记录。
    prompt_health: Dict[Tuple[str, str], Dict[str, Any]] = field(default_factory=dict)


# 当前执行上下文里的 RunState（None = 未绑定，如测试直接调内部方法）
_CURRENT_RUN: contextvars.ContextVar[Optional[RunState]] = contextvars.ContextVar(
    "forge_current_run", default=None
)


class StageContext:
    """编排器的状态容器：运行态 + 配置缓存 + 写锁。

    `StageContextMixin.ctx` 保证任意 Mixin 实例（含测试里裸实例化的 Mixin）
    都能拿到容器，不依赖 `StageOrchestrator.__init__` 是否跑过。
    """

    def __init__(self) -> None:
        self.cache = ConfigCache()
        # 需求级台账写锁：{requirement_id: asyncio.Lock}
        self.ledger_locks: Dict[str, asyncio.Lock] = {}
        # 需求级代码事实清单写锁：与台账锁分开（清单刷新只碰自己的槽，不该排在
        # 台账入账的「重渲染 + stale 传导」后面）。见 forge/facts/mixin.py。
        self.facts_locks: Dict[str, asyncio.Lock] = {}
        # 兜底 RunState：未绑定 run 时（脚本 / 单测直接调内部方法）的写入落点。
        # 生产路径上 run_stage 一定会 enter()，不会用到它。
        self._loose = RunState()

    # ---------------- 运行态 ----------------

    @property
    def run(self) -> RunState:
        """当前 run 的状态；未绑定时返回兜底实例（与旧的实例属性行为一致）。"""
        return _CURRENT_RUN.get() or self._loose

    def enter(self, requirement_id: str = "", codebase_id: str = "") -> Tuple[RunState, Any]:
        """绑定一个新的 RunState 到当前执行上下文，返回 (state, token)。

        token 必须交给 `exit()`——它保证还原到上一层（递归 run_stage 的栈语义）。
        """
        rs = RunState(requirement_id=requirement_id, codebase_id=codebase_id)
        return rs, _CURRENT_RUN.set(rs)

    def exit(self, token: Any) -> None:
        try:
            _CURRENT_RUN.reset(token)
        except (RuntimeError, ValueError):
            # token 已用过 / 来自别的 context：不致命（generator 提前关闭时会重复 exit），
            # 吞掉即可——此时该 generator 的 context 已随之丢弃，不会把状态串到别的 run。
            pass

    # ---------------- 生命周期 ----------------

    def clear(self) -> None:
        """回到干净起点（新建实例 / 测试用）。"""
        self.cache = ConfigCache()
        self.ledger_locks.clear()
        self.facts_locks.clear()
        self._loose = RunState()

    def snapshot(self) -> Dict[str, Any]:
        """观测用：当前 run 的槽位与缓存规模（不含内容，避免日志膨胀）。"""
        rs = self.run
        return {
            "run": {
                "requirement_id": rs.requirement_id,
                "codebase_id": rs.codebase_id,
                "build_changes": sorted(rs.build_changes),
                "build_check": sorted(rs.build_check),
                "test_check": sorted(rs.test_check),
                "facts_stamp": sorted(rs.facts_stamp),
                "has_last_result": rs.last_build_result is not None,
            },
            "cache": {
                "custom_stages": None if self.cache.custom_stages is None
                else len(self.cache.custom_stages),
                "prompt_health": len(self.cache.prompt_health),
            },
            "ledger_locks": sorted(self.ledger_locks),
            "facts_locks": sorted(self.facts_locks),
        }


class StageContextMixin:
    """给任意 Mixin 提供 `self.ctx`。

    单独做成 Mixin 而不是 `StageOrchestrator` 的 `__init__` 专属，是因为测试会直接
    实例化裸 Mixin（`RunnersShellMixin()`）并调用其方法——它们不会经过编排器的构造。
    懒装配保证两处都能拿到同一个容器，且不会有两份状态。
    """

    @property
    def ctx(self) -> StageContext:
        c = self.__dict__.get("_stage_ctx")
        if c is None:
            c = StageContext()
            self.__dict__["_stage_ctx"] = c
        return c


__all__ = ["RunState", "ConfigCache", "StageContext", "StageContextMixin"]
