"""渲染、技能注入与 token 计量——薄转发层。

实现已迁到 `forge/render_service.py::RenderService`：`prompts`（技能生效值）、
`prompt_health`（退化记录，与 `ConfigCache` 同一份 dict）、`state`（token 累计）
从构造函数注入。方法名 / 签名不变。
"""

import logging

from ..render_service import (  # noqa: F401  （兼容既有导入）
    SKILL_CUT_MARK,
    SKILL_TRUNCATE_MIN_CHARS,
    RenderService,
)
from ..stage_context import StageContextMixin

logger = logging.getLogger(__name__)


class RunnersRenderMixin(StageContextMixin):
    """渲染、技能注入与 token 计量：提示词装配的公共底座（转发到 RenderService）。"""

    # 单一事实源在 RenderService；此处镜像一份，兼容 `orch.SKILL_TRUNCATE_MIN_CHARS` 读取
    SKILL_TRUNCATE_MIN_CHARS = SKILL_TRUNCATE_MIN_CHARS
    _SKILL_CUT_MARK = SKILL_CUT_MARK

    def _render_service(self) -> RenderService:
        """按当前实例装配服务（现取不缓存：`state` 在测试里会被替换）。

        技能取数器传 `getattr(self, "_effective_skills", None)` 而**不是** prompts 服务：
        实例级替换 `orch._effective_skills = fake` 必须生效（测试与定制路径依赖它）。
        """
        return RenderService(
            skills_resolver=getattr(self, "_effective_skills", None),
            prompt_health=self.ctx.cache.prompt_health,
            state=getattr(self, "state", None),
        )

    @staticmethod
    def _strip_frontmatter(text: str) -> str:
        return RenderService.strip_frontmatter(text)

    async def _stage_skills_context(self, stage: dict, requirement_id: str = None,
                                    budget_chars: int = None, tool_less: bool = False) -> str:
        return await self._render_service().stage_skills_context(
            stage, requirement_id, budget_chars, tool_less)

    def _patch_missing_placeholders(self, stage: dict, key: str, tpl: str) -> str:
        return self._render_service().patch_missing_placeholders(stage, key, tpl)

    def _prompt_health_notice(self, stage: dict, key: str) -> str:
        return self._render_service().prompt_health_notice(stage, key)

    @staticmethod
    def _render(template: str, **ctx) -> str:
        return RenderService.render(template, **ctx)

    async def _record_token_usage(self, requirement_id: str, stage_id: str,
                                  delta: dict,
                                  codebase_id: str = None) -> None:
        await self._render_service().record_token_usage(
            requirement_id, stage_id, delta, codebase_id)

    def _render_run_chunk(self, ev: dict) -> str:
        return RenderService.render_run_chunk(ev)
