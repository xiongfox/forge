"""阶段确认门 / 人工确认 / stale 标记——薄转发层。

实现已迁到 `forge/gate_service.py::GateService`：`state`（阶段状态）、`pipeline`
（有效管道）、`config`（阶段策略）与五组跨关注点回调从构造函数注入。
`UpstreamPendingError` / `_SELF_GATE_KEYS` 仍在 `gate_service` 定义，这里按原路径
re-export（8 个模块从这里 import 它，保持不动）。
"""

import logging
from typing import Any, Dict, List, Optional

from .gate_service import (  # noqa: F401  （兼容既有导入路径）
    SELF_GATE_KEYS as _SELF_GATE_KEYS,
    GateService,
    UpstreamPendingError,
)

logger = logging.getLogger(__name__)

# 门禁装配清单（fail-loud 判据源）：(GateService 回调参数名, 编排器属性名)。
# ⚠️ 这是「生产路径上哪些门禁必须接上」的唯一声明。GateService.__init__ 里新增
# 可选回调参数时，必须同步登记到这里——否则 test_architecture 红灯，且运行期
# _gate_service() 会 error 级告警，杜绝「getattr 缺省 None = 门禁静默消失」。
GATE_SERVICE_CALLBACK_MANIFEST: tuple = (
    ("extract_pending_items", "extract_pending_items"),
    ("derive_pending_items", "derive_pending_items"),
    ("get_own_pending", "get_own_pending"),
    ("filter_stale_ledger_items", "_filter_stale_ledger_items"),
    ("check_ledger_gate", "check_ledger_gate"),
    ("check_research_interaction_format", "check_research_interaction_format"),
    ("get_ledger_entries", "get_ledger_entries"),
    ("ledger_bindings", "ledger_bindings"),
    ("sync_ledger_from_research", "sync_ledger_from_research"),
    ("finalize_ledger_if_frozen", "finalize_ledger_if_frozen"),
    ("derive_code_facts", "derive_code_facts"),
    ("absorb_facts_build", "absorb_build_changes"),
    ("check_doc_references", "check_doc_references"),
)


class StageGateMixin:
    """确认门校验、人工确认、下游 / stale 标记（转发到 GateService）。"""

    def _gate_service(self) -> GateService:
        """按当前实例装配服务（现取不缓存：测试会替换 state / 台账回调）。

        fail-loud：按 GATE_SERVICE_CALLBACK_MANIFEST 逐项取回调，缺失的不再
        静默按 None 装配（=对应门禁无声失效），而是 error 级点名告警。裸实例
        化的测试仍放行（传 None 不变），但生产编排器少接任何一个都会被看见。
        """
        missing = [param for param, attr in GATE_SERVICE_CALLBACK_MANIFEST
                   if getattr(self, attr, None) is None]
        if missing:
            logger.error(
                "门禁装配不完整：GateService 缺少回调 %s——对应门禁将按"
                "「无该门禁」降级。这是 fail-open 隐患，请在编排器 Mixin 上"
                "补齐这些方法（清单见 stage_gate.GATE_SERVICE_CALLBACK_MANIFEST）。",
                missing)
        return GateService(
            state=getattr(self, "state", None),
            pipeline=getattr(self, "_pipeline_service", None)
            and self._pipeline_service(),
            config=getattr(self, "_config_service", None)
            and self._config_service(),
            **{param: getattr(self, attr, None)
               for param, attr in GATE_SERVICE_CALLBACK_MANIFEST},
        )

    # ============ 确认门校验 ============
    async def check_gate(self, requirement_id: str, stage_id: str,
                         states: Dict[str, Dict[str, Any]] = None,
                         codebase_id: str = None,
                         pipeline: Dict[str, Any] = None) -> Dict[str, object]:
        return await self._gate_service().check_gate(
            requirement_id, stage_id, states, codebase_id, pipeline)

    # ============ 人工确认 ============
    @staticmethod
    def allows_confirm_without_run(stage: dict) -> bool:
        return GateService.allows_confirm_without_run(stage)

    async def get_upstream_pending(self, requirement_id: str, stage_id: str,
                                   codebase_id: str = None,
                                   pipeline: Dict[str, Any] = None) -> Dict[str, Dict[str, Any]]:
        return await self._gate_service().get_upstream_pending(
            requirement_id, stage_id, codebase_id, pipeline)

    async def check_reflection_gate(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None) -> Dict[str, Any]:
        return await self._gate_service().check_reflection_gate(
            requirement_id, stage_id, codebase_id)

    # ============ Build 后契约回归核验 ============
    @staticmethod
    def stage_writes_code(stage: Dict[str, Any]) -> bool:
        return GateService.stage_writes_code(stage)

    async def check_contract_regression(self, requirement_id: str,
                                        codebase_id: str = None) -> Dict[str, Any]:
        return await self._gate_service().check_contract_regression(requirement_id, codebase_id)

    async def evaluate_confirm_gate(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None, *,
                                    by: str = None, exempt_reason: str = None,
                                    accept_regression: bool = False,
                                    accept_regression_reason: str = None,
                                    accept_verdict: bool = False,
                                    accept_verdict_reason: str = None,
                                    accept_refs: bool = False,
                                    accept_refs_reason: str = None,
                                    pending_override: Optional[dict] = None) -> Dict[str, Any]:
        """完整确认门判据（纯计算，不含写操作）——执行节点据此上报门禁结论。"""
        return await self._gate_service().evaluate_confirm_gate(
            requirement_id, stage_id, codebase_id, by=by,
            exempt_reason=exempt_reason, accept_regression=accept_regression,
            accept_regression_reason=accept_regression_reason,
            accept_verdict=accept_verdict,
            accept_verdict_reason=accept_verdict_reason,
            accept_refs=accept_refs,
            accept_refs_reason=accept_refs_reason,
            pending_override=pending_override)

    async def confirm_stage(self, requirement_id: str, stage_id: str, by: str = None,
                            allow_without_run: bool = False,
                            codebase_id: str = None,
                            exempt_reason: str = None,
                            accept_regression: bool = False,
                            accept_regression_reason: str = None,
                            pending_override: Optional[dict] = None,
                            accept_verdict: bool = False,
                            accept_verdict_reason: str = None,
                            accept_refs: bool = False,
                            accept_refs_reason: str = None) -> Dict[str, Any]:
        return await self._gate_service().confirm_stage(
            requirement_id, stage_id, by, allow_without_run, codebase_id,
            exempt_reason, accept_regression, accept_regression_reason, pending_override,
            accept_verdict, accept_verdict_reason,
            accept_refs=accept_refs, accept_refs_reason=accept_refs_reason)

    async def _ingest_ledger_if_source(self, requirement_id: str, stage_id: str,
                                       codebase_id: str = None) -> None:
        await self._gate_service()._ingest_ledger_if_source(
            requirement_id, stage_id, codebase_id)

    # ============ stale 传导 ============
    async def _mark_state_stale(self, requirement_id: str, stage_id: str,
                                state: Dict[str, Any], codebase_id: str,
                                source: str, now: str) -> None:
        await self._gate_service()._mark_state_stale(
            requirement_id, stage_id, state, codebase_id, source, now)

    async def _mark_stages_stale(self, requirement_id: str, stage_ids: List[str],
                                 codebase_id: str = None, source: str = "interaction",
                                 from_plan: bool = False, policy: str = "ledger") -> int:
        return await self._gate_service()._mark_stages_stale(
            requirement_id, stage_ids, codebase_id, source, from_plan, policy)

    async def mark_systems_stale(self, requirement_id: str, systems: List[str],
                                 source: str = "interaction",
                                 policy: str = "ledger") -> int:
        return await self._gate_service().mark_systems_stale(
            requirement_id, systems, source, policy)

    async def mark_downstream_stale(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None):
        await self._gate_service().mark_downstream_stale(requirement_id, stage_id, codebase_id)

    async def mark_all_stages_stale(self, requirement_id: str, source: str,
                                    codebase_id: str = None) -> int:
        return await self._gate_service().mark_all_stages_stale(requirement_id, source, codebase_id)

    async def reconcile_pipeline_stale(self, requirement_id: str,
                                       before_stages: Dict[str, Dict[str, Any]],
                                       source: str = "pipeline") -> int:
        return await self._gate_service().reconcile_pipeline_stale(
            requirement_id, before_stages, source)
