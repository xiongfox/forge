"""forge · 上下文构造（薄转发层）。

## 状态：已迁移（去 Mixin 第二个试点）

实现已在 `forge/content_service.py::ContentService`，依赖从构造函数注入。本 Mixin 现在只做
转发，**方法名与签名一字未改**，所以：

- `_repo_budget`（7 处）/ `_skills_budget`（10 处）/ `_codebase_str`（6 处）等调用点零改动；
- 测试里 `class _Runner(StageContentMixin, StageRepoMixin)` 这类裸 Mixin 实例仍可用；
- `_scope_boundary_block` / `_build_exemption_block` 仍是 staticmethod，`类名.方法()` 不变。

## 装配口径

八个依赖全部用 `getattr` 从 self 上现取、缺则回落默认（服务内有延迟 import 的默认实现）：

| 参数 | 来源 | 缺省行为 |
|---|---|---|
| `db` | `self.forge_db` | 读需求返回 None |
| `state` | `self.state` | 绑定列表为空、上游输入为空 |
| `llm` | `self.llm` | 预算恒 None（不限制） |
| `stages` | `self.stages` | 阶段名回落到 id |
| `requirement_tokens` / `repo_summary` / `repo_context_budget` | `StageRepoMixin` 的三个 staticmethod | 默认即取原实现 |
| `strip_pending` | `PendingStripMixin.strip_pending_section` | 默认即取原实现 |

**每次调用都现装配、不缓存**：与 `ResearchService` 同理，`_repo_summary` 等常被测试替换成桩，
缓存会让替换失效；构造只持几个引用，开销可忽略。

新代码请直接依赖 `ContentService`，不要再往这个 Mixin 里加方法
（`tests/test_architecture.py` 冻结了方法集合）。
"""

from .content_service import ContentService


class StageContentMixin:
    """需求内容、代码库上下文、已确认上游输入加载，以及引用块注入（转发到 ContentService）。"""

    # 单一事实源在 ContentService（技能正文预算的安全余量）；此处仅作为类属性镜像，
    # 兼容 `orch.SKILLS_SAFETY_TOKENS` 这类既有读取方式。
    SKILLS_SAFETY_TOKENS = ContentService.SKILLS_SAFETY_TOKENS

    def _content_service(self) -> ContentService:
        """按当前实例装配服务（现取不缓存，理由见模块 docstring）。"""
        return ContentService(
            db=getattr(self, "forge_db", None),
            state=getattr(self, "state", None),
            llm=getattr(self, "llm", None),
            stages=getattr(self, "stages", None),
            requirement_tokens=getattr(self, "_requirement_tokens", None),
            repo_summary=getattr(self, "_repo_summary", None),
            repo_context_budget=getattr(self, "_repo_context_budget", None),
            strip_pending=getattr(self, "strip_pending_section", None),
        )

    # ============ 上下文构造 ============
    async def _requirement_content(self, requirement_id: str) -> str:
        return await self._content_service().requirement_content(requirement_id)

    def _repo_budget(self, provider: str = None, cli: bool = False,
                     cli_overhead: int = None):
        """按运行路径所用模型的窗口反算「代码库现状」注入预算（字符）。详见 ContentService。"""
        return self._content_service().repo_budget(
            provider, cli=cli, cli_overhead=cli_overhead)

    def _skills_budget(self, prompt_text: str, provider: str = None,
                       cli: bool = False, cli_overhead: int = None):
        """按已渲染提示词的实测体量反算技能正文注入预算（字符）。详见 ContentService。"""
        return self._content_service().skills_budget(
            prompt_text, provider, cli=cli, cli_overhead=cli_overhead)

    async def _codebase_str(self, requirement_id: str, requirement_text: str = None,
                            filter_ids=None, repo_budget_chars=None,
                            line_index: bool = True) -> str:
        """构造注入给 LLM 的代码库上下文。详见 ContentService。"""
        return await self._content_service().codebase_str(
            requirement_id, requirement_text=requirement_text,
            filter_ids=filter_ids, repo_budget_chars=repo_budget_chars,
            line_index=line_index)

    async def _multi_codebase_guidance(self, requirement_id: str,
                                       filter_ids=None) -> str:
        """跨代码库调研专项指引（多代码库需求时注入 research 提示词）。详见 ContentService。"""
        return await self._content_service().multi_codebase_guidance(
            requirement_id, filter_ids=filter_ids)

    async def _confirmed_inputs(self, requirement_id: str, stage: dict,
                                codebase_id: str = None) -> dict:
        """加载同系统上游「已确认」产出作为下游输入。详见 ContentService。"""
        return await self._content_service().confirmed_inputs(
            requirement_id, stage, codebase_id=codebase_id)

    async def _research_views(self, requirement_id: str,
                              codebase_id: str = None) -> dict:
        """需求级事实投影（rq_view / research_test_view / build_change）。详见 ContentService。

        与 `_confirmed_inputs` 的区别：**不看 input_doc_types**，按需求直接取 research /
        build 的定稿产出——依赖声明为空时也能拿到数据（台账同款口径）。
        """
        return await self._content_service().research_views(
            requirement_id, codebase_id=codebase_id)

    # ---- 需求级「文件引用」与阶段间文档引用 ----
    async def _requirement_references_block(self, requirement_id: str, rec: dict = None) -> str:
        return await self._content_service().requirement_references_block(requirement_id, rec)

    async def _doc_references_block(self, requirement_id: str, stage: dict,
                                    rec: dict = None) -> str:
        return await self._content_service().doc_references_block(requirement_id, stage, rec)

    async def _append_references(self, prompt: str, requirement_id: str, stage: dict) -> str:
        return await self._content_service().append_references(prompt, requirement_id, stage)

    # 纯文本渲染：无状态、不取数，直接引用服务实现（类上 / 实例上调用行为一致）
    _scope_boundary_block = staticmethod(ContentService.scope_boundary_block)
    _build_exemption_block = staticmethod(ContentService.build_exemption_block)
