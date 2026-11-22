"""需求级管道定制（有效管道解析 / 自定义阶段注册与校验）——薄转发层。

实现已迁到 `forge/pipeline_service.py::PipelineService`：依赖（catalog 配置 /
存储 / 自定义阶段缓存）从构造函数显式注入，本模块只保留类与方法名，
`self.effective_pipeline(...)` 等既有调用点一字未改。

为什么值得拆：这是全系统「哪些阶段生效、谁依赖谁」的唯一口径，门禁、提示词注入、
前端编排面板都读它。此前它读三个隐式实例属性（`self.stages` / `self.stage_order` /
`self.forge_db`），改一个字段不会报错、只会静默按空集合处理。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from .pipeline_service import (  # noqa: F401  （兼容旧导入路径）
    CUSTOM_STAGE_ID_RE,
    RESERVED_STAGE_IDS,
    VALID_STAGE_KINDS,
    PipelineService,
    _num,
    _validate_required_sections,
)
from .stage_context import StageContextMixin


class StagePipelineMixin(StageContextMixin):
    """有效管道解析、自定义阶段注册与校验（转发到 `PipelineService`）。"""

    def _pipeline_service(self) -> PipelineService:
        """取管道服务。

        存储可能在实例生命周期内被替换（测试换内存桩 / 运行期重连），
        故按 `forge_db` 身份校验后重建——比「首次缓存后再也不看」安全。
        """
        db = getattr(self, "forge_db", None)
        svc = getattr(self, "pipeline", None)
        if svc is None or getattr(svc, "db", None) is not db:
            svc = PipelineService(self._config_service(), db=db, cache=self.ctx.cache)
            self.pipeline = svc
        return svc

    # ---- 存储读取 ----
    async def _read_overrides(self, requirement_id: str) -> Dict[str, Dict[str, Any]]:
        return await self._pipeline_service().read_overrides(requirement_id)

    async def _read_custom_stages(self, requirement_id: str) -> List[Dict[str, Any]]:
        return await self._pipeline_service().read_custom_stages(requirement_id)

    async def _read_all_custom_stages(self) -> List[Dict[str, Any]]:
        return await self._pipeline_service().read_all_custom_stages()

    # ---- 实例级自定义阶段缓存 ----
    def _custom_index(self) -> Dict[str, Dict[str, Any]]:
        return self._pipeline_service().custom_index()

    def known_stage_ids(self) -> Set[str]:
        return self._pipeline_service().known_stage_ids()

    def register_custom_stage(self, defn: Dict[str, Any]) -> None:
        self._pipeline_service().register_custom_stage(defn)

    def unregister_custom_stage(self, stage_id: str) -> None:
        self._pipeline_service().unregister_custom_stage(stage_id)

    async def refresh_custom_stages(self) -> int:
        return await self._pipeline_service().refresh_custom_stages()

    # ---- 唯一权威口径：有效管道 ----
    async def effective_pipeline(self, requirement_id: Optional[str] = None,
                                overrides: Optional[Dict[str, Dict[str, Any]]] = None,
                                custom_stages: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        return await self._pipeline_service().effective_pipeline(
            requirement_id, overrides=overrides, custom_stages=custom_stages)

    async def effective_stage(self, requirement_id: Optional[str], stage_id: str,
                              pipeline: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return await self._pipeline_service().effective_stage(requirement_id, stage_id, pipeline)

    async def effective_stage_order(self, requirement_id: Optional[str] = None,
                                    overrides=None) -> List[Dict[str, Any]]:
        return await self._pipeline_service().effective_stage_order(requirement_id, overrides)

    async def ledger_active_stage_count(self, requirement_id: str) -> int:
        return await self._pipeline_service().ledger_active_stage_count(requirement_id)

    # ---- 依赖图 ----
    @staticmethod
    def downstream_ids(stages: Dict[str, Dict[str, Any]], order: List[str],
                       stage_id: str) -> List[str]:
        return PipelineService.downstream_ids(stages, order, stage_id)

    # ---- 自定义阶段校验 ----
    def validate_custom_stage(self, defn: Dict[str, Any], requirement_id: str,
                              all_custom: Optional[List[Dict[str, Any]]] = None,
                              provider_names: Optional[Set[str]] = None
                              ) -> Tuple[bool, str, Dict[str, Any]]:
        return self._pipeline_service().validate_custom_stage(
            defn, requirement_id, all_custom, provider_names)

    def validate_dependency_graph(self, stages: Dict[str, Dict[str, Any]]
                                  ) -> Tuple[bool, str]:
        return self._pipeline_service().validate_dependency_graph(stages)

    def pipeline_health(self, eff: Dict[str, Any],
                        overrides: Optional[Dict[str, Dict[str, Any]]] = None
                        ) -> Dict[str, Any]:
        return self._pipeline_service().pipeline_health(eff, overrides)
