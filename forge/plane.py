"""部署角色（控制面 / 执行面）——「这台服务能不能碰本机文件」的唯一判据。

背景见 `docs/control-execution-split-plan-2026-11-19.md` §3.2 的 B1：
「判据只在执行面算」。拆分之后服务端仍挂着 `stage/run`、`review/collect`、
`build-sandbox` 这类**必须读本机代码库 / 起本机子进程**的端点，靠「没人调用」
保证安全——那不是边界，是运气。

本模块把这件事实体化：服务以 `control` 角色启动时，这些端点直接返回 501，
而不是继续可用。默认角色 `standalone`（单机形态）行为与改造前完全一致。

## fail-closed：两张表 + 默认拒绝

control 角色下，每条 `/api/` 路由必须**显式归属**两张表之一：

- `EXECUTION_ONLY_RULES`：必须碰本机（子进程 / git / 本机配置 / 出网），返回 501；
- `CONTROL_SAFE_RULES`：纯库读写 / 状态转移，放行。

两者都不命中 = 新增端点忘了声明部署归属 → **默认拒绝**（`undeclared_plane_capability`，
501）。这是刻意的 fail-closed：旧实现只维护执行面黑名单，「登记了才拦、没登记放行」，
新增一个读本机文件的端点若忘登记就会静默可用——那不是边界，是运气。

其它刻意选择：

- **拦截发生在鉴权之后**（见 `server._auth_guard`）。未登录访问得 401 而非 501：
  既不泄露「这台机器有哪些能力」，也避免能力探测变成免鉴权接口。
- **返回 501 + 结构化 code，不是 404**。「路由不存在」会让排查回到「版本不一致」；
  `requires_execution_plane` 指出该去执行节点，`undeclared_plane_capability` 指出该登记。

## 规则维护（新增端点必须二选一）

新增 `/api/` 端点时，按能力在 `EXECUTION_ONLY_RULES` 或 `CONTROL_SAFE_RULES` 登记一行。
`tests/test_plane_role.py` 的对账测试强制：
- `test_every_api_route_is_classified_exactly_once`：每条真实路由恰好归属一张表
  （重复归属 / 未归属都失败），忘登记在测试阶段就暴露；
- `test_every_rule_matches_a_real_route` / `test_every_control_safe_rule_matches_a_real_route`：
  拦住打错字、端点改名删除后的僵尸规则。

`is_execution_blocked` / `execution_block_reason` 是旧的黑名单判定，语义未变，保留供
直接调用它们的测试与代码；新中间件走 `plane_access_decision`（fail-closed）。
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


def _safe(pattern: str, methods: frozenset[str]) -> ExecutionOnlyRule:
    """一条「确认可在控制面用」的端点规则（只做匹配，note 留空）。

    与 EXECUTION_ONLY_RULES 共用 ExecutionOnlyRule 结构（pattern + methods），
    差别只在语义：前者命中=拦，后者命中=放行。两者都不命中的 `/api/` 路由在
    control 角色下会被默认拒绝（见 plane_access_decision）。
    """
    return ExecutionOnlyRule(re.compile(pattern), "", methods)


EXECUTION_ONLY_RULES: tuple[ExecutionOnlyRule, ...] = (
    # 阶段执行：起本机子进程（claude/trae/dsh 等 CLI）、写本机 worktree。
    _rule(r"^/api/stage/run/", "阶段执行需要在本机起执行器子进程", frozenset({"POST", "GET"})),
    _rule(r"^/api/stage/group/run$", "阶段组执行需要在本机起执行器子进程", frozenset({"POST"})),
    # 评审：按需求绑定采集本机 git 的 commit / diff。
    _rule(r"^/api/stage/review/collect$", "评审范围采集需要读取本机 git 历史", frozenset({"POST"})),
    _rule(r"^/api/requirements/[^/]+/review-scope$", "评审范围解析需要读取本机 git 历史", frozenset({"GET"})),
    # 构建环境预检：读取绑定仓库的本机目录（工程文件标记）与工具链，属本机事实。
    _rule(r"^/api/requirements/[^/]+/codebases/env-preview$", "构建环境预检需要读取本机仓库目录与工具链", frozenset({"GET"})),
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


# 控制面安全端点白名单：从真实路由逐条派生（参数段已归一为 [^/]+）。
# control 角色下，只有命中本表或 EXECUTION_ONLY_RULES 的 `/api/` 路由才可达；
# 两者都不命中 = 新增端点忘记声明归属 → 默认拒绝（fail-closed），不会静默可用。
# 规则由 tests/test_plane_role.py 的对账测试强制与真实路由一一对应：增删端点必须同步本表。
CONTROL_SAFE_RULES: tuple[ExecutionOnlyRule, ...] = (
    _safe(r"^/api/admin/custom-stages$", frozenset({"GET"})),  # /api/admin/custom-stages
    _safe(r"^/api/admin/roles$", frozenset({"POST"})),  # /api/admin/roles
    _safe(r"^/api/admin/roles/export$", frozenset({"GET"})),  # /api/admin/roles/export
    _safe(r"^/api/admin/roles/[^/]+$", frozenset({"DELETE"})),  # /api/admin/roles/{name}
    _safe(r"^/api/admin/roles/[^/]+/prompt$", frozenset({"PUT"})),  # /api/admin/roles/{name}/prompt
    _safe(r"^/api/admin/roles/[^/]+/tools$", frozenset({"PUT"})),  # /api/admin/roles/{name}/tools
    _safe(r"^/api/admin/stage-templates$", frozenset({"GET"})),  # /api/admin/stage-templates
    _safe(r"^/api/admin/stage-templates/[^/]+$", frozenset({"DELETE", "PUT"})),  # /api/admin/stage-templates/{stage}
    _safe(r"^/api/agent/gate-results$", frozenset({"GET"})),  # /api/agent/gate-results
    _safe(r"^/api/agent/locks$", frozenset({"GET"})),  # /api/agent/locks
    _safe(r"^/api/agent/locks/[^/]+$", frozenset({"DELETE"})),  # /api/agent/locks/{requirement_id}
    _safe(r"^/api/agent/node/heartbeat$", frozenset({"POST"})),  # /api/agent/node/heartbeat
    _safe(r"^/api/agent/node/tasks$", frozenset({"GET"})),  # /api/agent/node/tasks
    _safe(r"^/api/agent/node/tasks/[^/]+/cancel-ack$", frozenset({"POST"})),  # /api/agent/node/tasks/{task_id}/cancel-ack
    _safe(r"^/api/agent/node/tasks/[^/]+/events$", frozenset({"POST"})),  # /api/agent/node/tasks/{task_id}/events
    _safe(r"^/api/agent/node/tasks/[^/]+/result$", frozenset({"POST"})),  # /api/agent/node/tasks/{task_id}/result
    _safe(r"^/api/agent/node/tasks/[^/]+/snapshot$", frozenset({"GET"})),  # /api/agent/node/tasks/{task_id}/snapshot
    _safe(r"^/api/agent/nodes$", frozenset({"GET", "POST"})),  # /api/agent/nodes
    _safe(r"^/api/agent/nodes/[^/]+$", frozenset({"DELETE"})),  # /api/agent/nodes/{node_id}
    _safe(r"^/api/agent/revisions$", frozenset({"GET"})),  # /api/agent/revisions
    _safe(r"^/api/agent/revisions/export$", frozenset({"GET"})),  # /api/agent/revisions/export
    _safe(r"^/api/agent/revisions/[^/]+$", frozenset({"GET"})),  # /api/agent/revisions/{revision_no}
    _safe(r"^/api/agent/revisions/[^/]+/adopt$", frozenset({"POST"})),  # /api/agent/revisions/{revision_no}/adopt
    _safe(r"^/api/agent/tasks$", frozenset({"GET", "POST"})),  # /api/agent/tasks
    _safe(r"^/api/agent/tasks/active$", frozenset({"GET"})),  # /api/agent/tasks/active
    _safe(r"^/api/agent/tasks/[^/]+$", frozenset({"GET"})),  # /api/agent/tasks/{task_id}
    _safe(r"^/api/agent/tasks/[^/]+/cancel$", frozenset({"POST"})),  # /api/agent/tasks/{task_id}/cancel
    _safe(r"^/api/agent/tasks/[^/]+/events$", frozenset({"GET"})),  # /api/agent/tasks/{task_id}/events
    _safe(r"^/api/agent/tasks/[^/]+/stream$", frozenset({"GET"})),  # /api/agent/tasks/{task_id}/stream
    _safe(r"^/api/auth/login$", frozenset({"POST"})),  # /api/auth/login
    _safe(r"^/api/auth/logout$", frozenset({"POST"})),  # /api/auth/logout
    _safe(r"^/api/auth/me$", frozenset({"GET"})),  # /api/auth/me
    _safe(r"^/api/config$", frozenset({"GET"})),  # /api/config
    _safe(r"^/api/effect-metrics$", frozenset({"GET"})),  # /api/effect-metrics
    _safe(r"^/api/effect-metrics/baseline$", frozenset({"DELETE", "GET", "POST"})),  # /api/effect-metrics/baseline
    _safe(r"^/api/health$", frozenset({"GET"})),  # /api/health
    _safe(r"^/api/media/[^/]+$", frozenset({"GET"})),  # /api/media/{asset_id}
    _safe(r"^/api/pipeline$", frozenset({"GET"})),  # /api/pipeline
    _safe(r"^/api/requirements$", frozenset({"GET", "POST"})),  # /api/requirements
    _safe(r"^/api/requirements/archived$", frozenset({"GET"})),  # /api/requirements/archived
    _safe(r"^/api/requirements/from-doc$", frozenset({"POST"})),  # /api/requirements/from-doc
    _safe(r"^/api/requirements/summary$", frozenset({"GET"})),  # /api/requirements/summary
    _safe(r"^/api/requirements/[^/]+$", frozenset({"DELETE", "GET", "PUT"})),  # /api/requirements/{requirement_id}
    _safe(r"^/api/requirements/[^/]+/code-facts$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/code-facts
    _safe(r"^/api/requirements/[^/]+/code-facts/rebuild$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/code-facts/rebuild
    _safe(r"^/api/requirements/[^/]+/code-facts/[^/]+/pin$", frozenset({"DELETE", "POST"})),  # /api/requirements/{requirement_id}/code-facts/{fact_id}/pin
    _safe(r"^/api/requirements/[^/]+/codebases$", frozenset({"GET", "POST"})),  # /api/requirements/{requirement_id}/codebases
    _safe(r"^/api/requirements/[^/]+/codebases/[^/]+$", frozenset({"DELETE", "PUT"})),  # /api/requirements/{requirement_id}/codebases/{cb_id}
    _safe(r"^/api/requirements/[^/]+/doc$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/doc
    _safe(r"^/api/requirements/[^/]+/interaction-ledger$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/interaction-ledger
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/entries/[^/]+$", frozenset({"DELETE"})),  # /api/requirements/{requirement_id}/interaction-ledger/entries/{entry_id}
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/entries/[^/]+/scope$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction-ledger/entries/{entry_id}/scope
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/ingest$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction-ledger/ingest
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/regression$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/interaction-ledger/regression
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/reset$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction-ledger/reset
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/unregistered$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/interaction-ledger/unregistered
    _safe(r"^/api/requirements/[^/]+/interaction-ledger/unregistered/decisions$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction-ledger/unregistered/decisions
    _safe(r"^/api/requirements/[^/]+/interaction/candidates/[^/]+$", frozenset({"DELETE"})),  # /api/requirements/{requirement_id}/interaction/candidates/{candidate_id}
    _safe(r"^/api/requirements/[^/]+/interaction/candidates/[^/]+/promote$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction/candidates/{candidate_id}/promote
    _safe(r"^/api/requirements/[^/]+/interaction/entries/[^/]+$", frozenset({"PATCH"})),  # /api/requirements/{requirement_id}/interaction/entries/{entry_id}
    _safe(r"^/api/requirements/[^/]+/interaction/merge$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction/merge
    _safe(r"^/api/requirements/[^/]+/interaction/[^/]+/confirm$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/interaction/{entry_id}/confirm
    _safe(r"^/api/requirements/[^/]+/media$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/media
    _safe(r"^/api/requirements/[^/]+/outputs/reset$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/outputs/reset
    _safe(r"^/api/requirements/[^/]+/pipeline$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/pipeline
    _safe(r"^/api/requirements/[^/]+/pipeline/enabled$", frozenset({"PUT"})),  # /api/requirements/{requirement_id}/pipeline/enabled
    _safe(r"^/api/requirements/[^/]+/pipeline/facts-mode$", frozenset({"PUT"})),  # /api/requirements/{requirement_id}/pipeline/facts-mode
    _safe(r"^/api/requirements/[^/]+/pipeline/ledger-mode$", frozenset({"PUT"})),  # /api/requirements/{requirement_id}/pipeline/ledger-mode
    _safe(r"^/api/requirements/[^/]+/pipeline/needs$", frozenset({"PUT"})),  # /api/requirements/{requirement_id}/pipeline/needs
    _safe(r"^/api/requirements/[^/]+/pipeline/needs/bulk$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/pipeline/needs/bulk
    _safe(r"^/api/requirements/[^/]+/pipeline/order$", frozenset({"PUT"})),  # /api/requirements/{requirement_id}/pipeline/order
    _safe(r"^/api/requirements/[^/]+/pipeline/parallel$", frozenset({"PUT"})),  # /api/requirements/{requirement_id}/pipeline/parallel
    _safe(r"^/api/requirements/[^/]+/pipeline/reset$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/pipeline/reset
    _safe(r"^/api/requirements/[^/]+/pipeline/shared$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/pipeline/shared
    _safe(r"^/api/requirements/[^/]+/pipeline/stages$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/pipeline/stages
    _safe(r"^/api/requirements/[^/]+/pipeline/stages/[^/]+$", frozenset({"DELETE", "PUT"})),  # /api/requirements/{requirement_id}/pipeline/stages/{stage_id}
    _safe(r"^/api/requirements/[^/]+/restore$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/restore
    _safe(r"^/api/requirements/[^/]+/review-scope/confirm$", frozenset({"DELETE", "POST"})),  # /api/requirements/{requirement_id}/review-scope/confirm
    _safe(r"^/api/requirements/[^/]+/review-scope/item$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/review-scope/item（编辑单个范围参数，只写确认状态）
    _safe(r"^/api/requirements/[^/]+/review/findings$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/review/findings
    _safe(r"^/api/requirements/[^/]+/review/findings/[^/]+/adopt$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/review/findings/{finding_id}/adopt
    _safe(r"^/api/requirements/[^/]+/review/findings/[^/]+/keep$", frozenset({"POST"})),  # /api/requirements/{requirement_id}/review/findings/{finding_id}/keep
    _safe(r"^/api/requirements/[^/]+/stages/[^/]+/rerun-impact$", frozenset({"GET"})),  # /api/requirements/{requirement_id}/stages/{stage_id}/rerun-impact
    _safe(r"^/api/requirements/[^/]+/stages/[^/]+/override$", frozenset({"DELETE", "GET", "PUT"})),  # /api/requirements/{requirement_id}/stages/{stage}/override
    _safe(r"^/api/roles$", frozenset({"GET"})),  # /api/roles
    _safe(r"^/api/run-metrics$", frozenset({"GET"})),  # /api/run-metrics
    _safe(r"^/api/stage/confirm/[^/]+$", frozenset({"POST"})),  # /api/stage/confirm/{stage}
    _safe(r"^/api/stage/draft/[^/]+$", frozenset({"PUT"})),  # /api/stage/draft/{stage}
    _safe(r"^/api/stage/output/[^/]+$", frozenset({"GET"})),  # /api/stage/output/{stage}
    _safe(r"^/api/stage/pending/confirm$", frozenset({"POST"})),  # /api/stage/pending/confirm
    _safe(r"^/api/stage/reject/[^/]+$", frozenset({"POST"})),  # /api/stage/reject/{stage}
    _safe(r"^/api/stages$", frozenset({"GET"})),  # /api/stages
    _safe(r"^/api/stages/[^/]+/re-reflect$", frozenset({"POST"})),  # /api/stages/{stage}/re-reflect
    _safe(r"^/api/users$", frozenset({"GET", "POST"})),  # /api/users
    _safe(r"^/api/users/[^/]+$", frozenset({"DELETE", "PUT"})),  # /api/users/{user_id}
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
    """控制面角色下，该请求是否命中「执行面专属」规则（兼容旧调用与测试）。

    注意：这是旧的「黑名单」判定，只看 EXECUTION_ONLY_RULES。新的中间件走
    `plane_access_decision`（fail-closed：未归属的 /api/ 路由也拒绝）。本函数保留
    是为了不破坏直接调用它的测试与代码；语义未变。
    """
    if role != PLANE_CONTROL:
        return False
    return execution_block_reason(method, path) is not None


# 判定结果常量（字符串，便于日志/测试断言）
ACCESS_ALLOWED = "allowed"
ACCESS_BLOCKED_EXEC = "blocked_execution"      # 命中执行面规则
ACCESS_BLOCKED_UNDECLARED = "blocked_undeclared"  # 未登记归属 → 默认拒绝

_UNDECLARED_REASON = (
    "端点未声明部署归属（既非已知控制面端点、也未登记为执行面端点）"
)


def plane_access_decision(method: str, path: str, role: str) -> tuple[str, Optional[str]]:
    """control 角色下的 fail-closed 判定：`(decision, reason)`。

    与旧 `is_execution_blocked` 的差别：旧实现是「命中黑名单才拦，未命中放行」，
    新增一个读本机文件 / 起进程的端点若忘登记，会在控制面静默可用。现在反过来：

      1. 非 control 角色 / 非 `/api/` 路径（静态资源）→ 放行；
      2. 命中 EXECUTION_ONLY_RULES → blocked_execution（附本机能力原因）；
      3. 命中 CONTROL_SAFE_RULES → allowed；
      4. 其余 `/api/` 路由 → blocked_undeclared（默认拒绝，fail-closed）。

    对账测试 `test_every_api_route_is_classified` 保证现有每条真实路由都已归入 2 或 3，
    新增端点忘登记会在测试阶段暴露，而不是运行时静默放行。
    """
    if role != PLANE_CONTROL:
        return ACCESS_ALLOWED, None
    if not path.startswith("/api/"):
        return ACCESS_ALLOWED, None
    for rule in EXECUTION_ONLY_RULES:
        if rule.matches(method, path):
            return ACCESS_BLOCKED_EXEC, rule.note
    for rule in CONTROL_SAFE_RULES:
        if rule.matches(method, path):
            return ACCESS_ALLOWED, None
    return ACCESS_BLOCKED_UNDECLARED, _UNDECLARED_REASON


def blocked_payload(reason: str, role: str, code: str = "requires_execution_plane") -> dict:
    """501 响应体。

    `detail` **刻意是字符串**（不是 409 那种结构化对象）：前端有几条错误路径直接
    `new Error(body.detail)`，对象会渲染成 `[object Object]`；字符串则所有既有路径都能
    原样显示。机器判定用顶层 `code`，文案给人看——两者分开，不用文案做逻辑。
    """
    if code == "requires_execution_plane":
        detail = (f"{reason}；当前服务以控制面角色运行（{ROLE_ENV}={role}），"
                  "请在执行节点（forge-agent）上执行。")
    else:
        # undeclared：不是「去执行节点」，而是「这个端点还没登记部署归属」，
        # 提示开发者在 plane.py 的两张表里明确归类（fail-closed 的可操作指引）。
        detail = (f"{reason}；当前服务以控制面角色运行（{ROLE_ENV}={role}）。"
                  "请在 forge/plane.py 的 EXECUTION_ONLY_RULES 或 CONTROL_SAFE_RULES "
                  "登记该端点后重试。")
    return {"detail": detail, "code": code, "role": role}
