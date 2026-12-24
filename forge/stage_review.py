"""review 阶段专属逻辑（评审范围采集/确认门 + 静态发现抽取 + 单条范围受限修复）。

实现已迁到 `forge/review_service.py::ReviewService`。本模块只保留类与方法名，
既有调用点（`orchestrator.collect_review_scope(...)` 等 6 处）与测试里的实例级
替换（`_run_shell_stream` / `_capture_scope_diff` / `_finding_fix_prompt`）全部照旧生效。
"""

import logging

from .review_service import (  # noqa: F401  （兼容既有常量导入）
    REVIEW_SCOPE_CACHE,
    REVIEW_SCOPE_CACHE_MAX,
    REVIEW_SCOPE_TTL_SECONDS,
    ReviewService,
)

logger = logging.getLogger(__name__)


class StageReviewMixin:
    """review 阶段：评审范围、静态发现、单条修复（转发到 ReviewService）。"""

    def _review_service(self) -> ReviewService:
        """按当前实例装配服务。

        **现取不缓存**：测试会用 `StageReviewMixin.__new__` + 实例级替换来验证修复链路
        （`_run_shell_stream` / `_capture_scope_diff` 等），缓存会把替换挡在外面。
        """
        return ReviewService(
            db=getattr(getattr(self, "state", None), "forge_db", None)
            or getattr(self, "forge_db", None),
            llm=getattr(self, "llm", None),
            build_workspace=getattr(self, "_build_unified_workspace", None),
            cleanup_workspace=getattr(self, "_cleanup_workspace", None),
            inject_build_skills=getattr(self, "_inject_build_skills", None),
            run_shell_stream=getattr(self, "_run_shell_stream", None),
            ledger_review_signature=getattr(self, "ledger_review_signature", None),
            finding_fix_prompt=getattr(self, "_finding_fix_prompt", None),
            capture_scope_diff=getattr(self, "_capture_scope_diff", None),
            snapshot_scope_baseline=getattr(self, "_snapshot_scope_baseline", None),
            verify_finding_ref=getattr(self, "_verify_finding_ref", None),
            parse_findings_json=getattr(self, "_parse_findings_json", None),
        )

    # ============ 评审范围（review 阶段：4 个待确认事项） ============
    async def collect_review_scope(self, requirement_id: str,
                                   with_diff: bool = False,
                                   codebase_id: str = None) -> list:
        return await self._review_service().collect_review_scope(
            requirement_id, with_diff, codebase_id)

    async def review_scope_stage_items(self, requirement_id: str,
                                        codebase_id: str = None) -> list:
        return await self._review_service().review_scope_stage_items(
            requirement_id, codebase_id)

    async def resolve_review_scope_items(self, requirement_id: str,
                                         collecteds: list,
                                         codebase_id: str = None) -> tuple:
        return await self._review_service().resolve_review_scope_items(
            requirement_id, collecteds, codebase_id)

    def _apply_confirmed_scope_overrides(self, collecteds: list,
                                         scope_state: dict, with_diff: bool = True) -> list:
        return self._review_service().apply_confirmed_scope_overrides(
            collecteds, scope_state, with_diff=with_diff)

    # ---- 评审发现抽取 + 逐条范围受限修复 ----
    async def extract_static_findings(self, review_content: str) -> list:
        return await self._review_service().extract_static_findings(review_content)

    @staticmethod
    def _parse_findings_json(raw: str) -> list:
        return ReviewService.parse_findings_json(raw)

    @staticmethod
    def _finding_fix_prompt(finding: dict, ws_file: str, link_mapping: dict) -> str:
        return ReviewService.finding_fix_prompt(finding, ws_file, link_mapping)

    @staticmethod
    def _capture_scope_diff(link_mapping: dict, finding_file: str,
                            baseline: dict = None) -> dict:
        return ReviewService.capture_scope_diff(link_mapping, finding_file, baseline)

    async def run_finding_fix(self, requirement_id: str, finding: dict):
        async for ev in self._review_service().run_finding_fix(requirement_id, finding):
            yield ev

    async def confirm_review_scope_item(self, requirement_id: str, scope_key: str,
                                        item_text: str,
                                        confirmation_input: str = None,
                                        codebase_id: str = None) -> dict:
        return await self._review_service().confirm_review_scope_item(
            requirement_id, scope_key, item_text, confirmation_input, codebase_id)

    async def review_scope_snapshot(self, requirement_id: str,
                                    codebase_id: str = None) -> dict:
        return await self._review_service().review_scope_snapshot(
            requirement_id, codebase_id)

    async def edit_review_scope_item(self, requirement_id: str, scope_key: str,
                                     item_text: str, value: str = "",
                                     codebase_id: str = None) -> dict:
        return await self._review_service().edit_review_scope_item(
            requirement_id, scope_key, item_text, value, codebase_id)

    async def confirm_all_review_scope(self, requirement_id: str,
                                       codebase_id: str = None) -> dict:
        return await self._review_service().confirm_all_review_scope(
            requirement_id, codebase_id)
