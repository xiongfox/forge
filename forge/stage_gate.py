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


class StageGateMixin:
    """确认门校验、人工确认、下游 / stale 标记（转发到 GateService）。"""

    def _gate_service(self) -> GateService:
        """按当前实例装配服务（现取不缓存：测试会替换 state / 台账回调）。"""
        return GateService(
            state=getattr(self, "state", None),
            pipeline=getattr(self, "_pipeline_service", None)
            and self._pipeline_service(),
            config=getattr(self, "_config_service", None)
            and self._config_service(),
            extract_pending_items=getattr(self, "extract_pending_items", None),
            derive_pending_items=getattr(self, "derive_pending_items", None),
            get_own_pending=getattr(self, "get_own_pending", None),
            filter_stale_ledger_items=getattr(self, "_filter_stale_ledger_items", None),
            check_ledger_gate=getattr(self, "check_ledger_gate", None),
            check_research_interaction_format=getattr(
                self, "check_research_interaction_format", None),
            get_ledger_entries=getattr(self, "get_ledger_entries", None),
            ledger_bindings=getattr(self, "ledger_bindings", None),
            sync_ledger_from_research=getattr(self, "sync_ledger_from_research", None),
            finalize_ledger_if_frozen=getattr(self, "finalize_ledger_if_frozen", None),
            derive_code_facts=getattr(self, "derive_code_facts", None),
            absorb_facts_build=getattr(self, "absorb_build_changes", None),
            check_doc_references=getattr(self, "check_doc_references", None),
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
