"""提示词解析与 LLM / 执行模式选型——薄转发层。

实现已迁到 `forge/prompts_service.py::PromptsService`：`db`（需求级覆盖）、
`default_provider`（全局兜底）、`config`（阶段验收方案 / 全局裁判策略）、
`prompt_health`（退化记录缓存）四项依赖从构造函数显式注入。

方法名 / 签名与拆分前一致，`self._prompt_tpl(...)`、`self._effective_reviewer(...)`
等调用点无需改动。新增能力请加在服务上并写独立测试。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Tuple

from .prompts_service import (  # noqa: F401  （兼容既有导入：runners_render 读 _SYSTEM_PLACEHOLDERS）
    PLACEHOLDER_RE,
    SYSTEM_PLACEHOLDERS as _SYSTEM_PLACEHOLDERS,
    PromptsService,
    prompt_health_of,
)
from .stage_context import StageContextMixin

logger = logging.getLogger(__name__)


class StagePromptsMixin(StageContextMixin):
    """阶段提示词覆盖解析、生效的供应商 / 模型 / 执行模式 / 验收 / 技能解析。"""

    def _prompts_service(self) -> PromptsService:
        """按当前实例装配服务（现取不缓存：`state.forge_db` 在测试里会被替换）。"""
        cfg = getattr(self, "_config_service", None)
        return PromptsService(
            db=getattr(getattr(self, "state", None), "forge_db", None),
            default_provider=getattr(self, "default_provider", None),
            config=cfg() if callable(cfg) else None,
            # 与 ConfigCache 同一份 dict：退化记录要在渲染层立即可见
            prompt_health=self.ctx.cache.prompt_health,
        )

    # ---- 提示词：自定义覆盖优先，缺省回落阶段定义 ----
    @staticmethod
    def _prompt_health(default: str, custom: str) -> Dict[str, Any]:
        return prompt_health_of(default, custom)

    async def _warn_if_degraded(self, stage: dict, key: str, custom: str,
                               source_label: str, requirement_id: str = None) -> None:
        await self._prompts_service().warn_if_degraded(
            stage, key, custom, source_label, requirement_id)

    async def _prompt_tpl(self, stage: dict, key: str, requirement_id: str = None) -> tuple:
        return await self._prompts_service().prompt_tpl(stage, key, requirement_id)

    @staticmethod
    def _prompt_source_label(source: str) -> str:
        return PromptsService.prompt_source_label(source)

    # ---- 每需求 × 每阶段 覆盖层生效值 ----
    async def _effective_llm(self, stage: dict, requirement_id: str = None,
                             param_provider: str = None, param_model: str = None):
        return await self._prompts_service().effective_llm(
            stage, requirement_id, param_provider, param_model)

    async def _effective_mode(self, stage: dict, requirement_id: str = None,
                              param_mode: str = None, param_shell_cli: str = None):
        return await self._prompts_service().effective_mode(
            stage, requirement_id, param_mode, param_shell_cli)

    async def _effective_reviewer(self, stage: dict, requirement_id: str = None,
                                  param_provider: str = None,
                                  param_model: str = None,
                                  override: Dict[str, Any] = None) -> Tuple[str, str, str, str, dict]:
        return await self._prompts_service().effective_reviewer(
            stage, requirement_id, param_provider, param_model, override)

    async def _effective_acceptance(self, stage: dict, requirement_id: str = None) -> List[str]:
        return await self._prompts_service().effective_acceptance(stage, requirement_id)

    async def _effective_skills(self, stage: dict, requirement_id: str = None) -> List[str]:
        return await self._prompts_service().effective_skills(stage, requirement_id)

    async def get_stage_prompts(self, stage_id: str, requirement_id: str = None) -> Dict[str, object]:
        return await self._prompts_service().stage_prompts(stage_id, requirement_id)

    async def _default_prompt(self, stage: dict, key: str) -> str:
        return await self._prompts_service().default_prompt(stage, key)
