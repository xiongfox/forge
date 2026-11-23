"""部署角色（控制面 / 执行面）——「这台服务能不能碰本机文件」的唯一判据。

背景见 `docs/control-execution-split-plan-2026-11-19.md` §3.2 的 B1：
「判据只在执行面算」。拆分之后服务端仍挂着 `stage/run`、`review/collect`、
`build-sandbox` 这类**必须读本机代码库 / 起本机子进程**的端点，靠「没人调用」
保证安全——那不是边界，是运气。

本模块把这件事实体化：服务以 `control` 角色启动时，这些端点直接返回 501，
而不是继续可用。默认角色 `standalone`（单机形态）行为与改造前完全一致。

## 三个刻意的设计选择

1. **规则表是白名单式的「必须碰本机」清单**，不按 router 一把抓。
   `providers` 整个 router 归执行面（密钥与投影文件都在本机），
   但 `stage/confirm` 仍留在控制面——它只做状态转移校验。
   按 router 粒度过粗会砍掉本该保留的能力。

2. **拦截发生在鉴权之后**（见 `server._auth_guard`）。未登录访问执行面端点
   得到 401 而不是 501：既不泄露「这台机器有哪些能力」，也避免把能力探测
   变成免鉴权接口。

3. **返回 501 + 结构化 code，不是 404**。「路由不存在」会让排查回到
   「是不是版本不一致」；`requires_execution_plane` 直接指出该去执行节点跑。

## 规则维护

新增一个「读本机文件 / 起本机进程 / 读本机 git」的端点，必须在
`EXECUTION_ONLY_RULES` 里登记，否则它在 control 角色下会静默可用。
`tests/test_plane_role.py::test_every_rule_matches_a_real_route` 会拦住
打错字的规则（规则匹配不到任何真实路由即失败），
`test_known_execution_endpoints_are_covered` 会拦住漏登记。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

# 角色取值。`standalone` = 单机（控制面 + 执行面同进程，历史行为）；
# `control` = 仅控制面（不碰本机代码库 / 子进程 / 本机配置投影）。
# 执行节点不走本模块：它是 `forge_agent` 纯 CLI 进程，不启 Web 服务。
PLANE_STANDALONE = "standalone"
PLANE_CONTROL = "control"
PLANE_ROLES = (PLANE_STANDALONE, PLANE_CONTROL)

ROLE_ENV = "FORGE_ROLE"


@dataclass(frozen=True)
class ExecutionOnlyRule:
    """一条「只能在执行面用」的端点规则。

    `methods` 为 None 表示不区分方法；否则按大写方法名比对。
    """

    pattern: re.Pattern[str]
    note: str
    methods: Optional[frozenset[str]] = None

    def matches(self, method: str, path: str) -> bool:
        if self.methods is not None and method.upper() not in self.methods:
            return False
        return self.pattern.search(path) is not None


def _rule(pattern: str, note: str, methods: Optional[frozenset[str]] = None) -> ExecutionOnlyRule:
    # 全部规则锚定整串（^...$ 或显式分组），避免 `/api/providers-x` 这类
    # 未来新增前缀被误伤，也避免 `/api/executors` 命中 `/api/executorship`。
    return ExecutionOnlyRule(re.compile(pattern), note, methods)


EXECUTION_ONLY_RULES: tuple[ExecutionOnlyRule, ...] = (
    # 阶段执行：起本机子进程（claude/trae/dsh 等 CLI）、写本机 worktree。
    _rule(r"^/api/stage/run/", "阶段执行需要在本机起执行器子进程", frozenset({"POST", "GET"})),
    _rule(r"^/api/stage/group/run$", "阶段组执行需要在本机起执行器子进程", frozenset({"POST"})),
    # 评审：按需求绑定采集本机 git 的 commit / diff。
    _rule(r"^/api/stage/review/collect$", "评审范围采集需要读取本机 git 历史", frozenset({"POST"})),
    _rule(r"^/api/requirements/[^/]+/review-scope$", "评审范围解析需要读取本机 git 历史", frozenset({"GET"})),
    # 构建沙箱：worktree 副本落在本机磁盘。
    _rule(r"^/api/requirements/[^/]+/build-sandbox(?:/[a-z]+)?$", "构建沙箱需要在本机磁盘创建 worktree", frozenset({"GET", "POST"})),
    # 引用快照刷新：出网抓取受本机网络出口策略约束（SSRF 保护也在本机）。
    _rule(r"^/api/requirements/[^/]+/references/[^/]+/refresh$", "引用快照刷新由本机出网抓取", frozenset({"POST"})),
    # 台账重建 / 重判：核验接口存在性要读本机源码。
    _rule(r"^/api/requirements/[^/]+/interaction-ledger/(?:rebuild|rejudge)$", "台账重建/重判需要核验本机源码中的接口", frozenset({"POST"})),
    # 执行器：bin 路径与「探测本机 CLI 有哪些模型」都是机器级事实。
    _rule(r"^/api/executors(?:/.*)?$", "执行器路径与能力探测属于本机事实"),
    # 供应商配置：providers.yaml 在本机，且密钥永不上行。
    _rule(r"^/api/providers(?:/.*)?$", "供应商配置读写的 providers.yaml 与密钥都在本机"),
    # LiteLLM：生成的投影文件与代理进程都在本机。
    _rule(r"^/api/litellm-(?:config|status)$", "LiteLLM 投影文件与代理进程都在本机"),
)


def resolve_role(environ: Optional[dict] = None) -> str:
    """解析部署角色。非法值直接抛错（启动即失败），绝不静默回落。

    「悄悄按 standalone 起」是最坏的失效方式：运维以为关掉了执行面，
    实际它照常可用。
    """
    env = os.environ if environ is None else environ
    raw = (env.get(ROLE_ENV) or "").strip().lower()
    if not raw:
        return PLANE_STANDALONE
    if raw not in PLANE_ROLES:
        raise ValueError(
            f"{ROLE_ENV}={raw!r} 非法，可选值：{' / '.join(PLANE_ROLES)}"
            f"（不设即为 {PLANE_STANDALONE}）"
        )
    return raw


def execution_block_reason(method: str, path: str) -> Optional[str]:
    """该请求是否只能由执行面提供；返回原因（供提示），否则 None。

    **不看角色**——角色判断留给调用方（`is_execution_blocked`），
    这样「哪些端点属执行面」与「当前什么角色」是两个独立问题，
    测试可以分别钉住。
    """
    for rule in EXECUTION_ONLY_RULES:
        if rule.matches(method, path):
            return rule.note
    return None


def is_execution_blocked(method: str, path: str, role: str) -> bool:
    """控制面角色下，该请求是否应被拒绝。"""
    if role != PLANE_CONTROL:
        return False
    return execution_block_reason(method, path) is not None


def blocked_payload(reason: str, role: str) -> dict:
    """501 响应体。

    `detail` **刻意是字符串**（不是 409 那种结构化对象）：前端有几条错误路径直接
    `new Error(body.detail)`，对象会渲染成 `[object Object]`；字符串则所有既有路径都能
    原样显示。机器判定用顶层 `code`，文案给人看——两者分开，不用文案做逻辑。
    """
    return {
        "detail": (
            f"{reason}；当前服务以控制面角色运行（{ROLE_ENV}={role}），"
            "请在执行节点（forge-agent）上执行。"
        ),
        "code": "requires_execution_plane",
        "role": role,
    }
