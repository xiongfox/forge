"""LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建方案）。"""

import logging

from typing import (
    Dict,
    AsyncIterator,
)

from .common import estimate_tokens
from .guidance import (
    _DOC_OUTPUT_RULES,
    _PENDING_FORMAT_GUIDE,
)
from .phase_graph import run_phase_graph

logger = logging.getLogger(__name__)


class RunnersDocMixin:
    """LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建方案）。"""

    async def _run_doc(self, stage: dict, requirement_id: str, provider: str = None, model: str = None,
                       code_changes: str = "", codebase_id: str = None, fix_feedback: str = ""):
        requirement_content = await self._requirement_content(requirement_id)
        # 注入预算随模型窗口缩放（否则大仓库素材会独吞窗口、挤掉任务描述 → 见 stage_repo 注释）
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None,
            repo_budget_chars=self._repo_budget(provider))
        inputs = await self._confirmed_inputs(requirement_id, stage, codebase_id)
        prompt_tpl, prompt_src = await self._prompt_tpl(stage, "main", requirement_id)
        # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
        prompt_tpl = self._patch_missing_placeholders(stage, "main", prompt_tpl)
        # notice 类型：仅控制台展示，不计入草稿正文（run_stage 不累积 notice）。
        # 避免 LLM 调用失败 / 被体量预检拦截时，banner 成为草稿唯一内容、
        # 把已确认阶段降级成草稿并误标下游 stale。
        yield {"type": "notice", "text":
               f"\n📝 提示词生效来源：{self._prompt_source_label(prompt_src)}"
               "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
               + self._prompt_health_notice(stage, "main")}
        prompt = self._render(prompt_tpl,
                              requirement_content=requirement_content,
                              codebase=codebase, inputs=inputs,
                              code_changes=code_changes,
                              realized=await self._realized_implementation(
                                  requirement_id, codebase_id=codebase_id),
                              # 跨系统交互契约台账投影（Plan 等消费阶段用它对齐跨系统接口；
                              # 无台账 / 未启用时渲染为空串，提示词里的该节自然为空）
                              interaction_ledger=await self.render_interaction_ledger(
                                  requirement_id, codebase_id=codebase_id,
                                  stage_id=stage.get("id") or ""),
                              multi_codebase_guidance=await self._multi_codebase_guidance(
                                  requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                              pending_format_guide=_PENDING_FORMAT_GUIDE)
        acceptance = await self._effective_acceptance(stage, requirement_id)
        prompt += f"\n\n# 验收标准（产出须满足，供人工确认）\n" + "\n".join(f"- {c}" for c in acceptance)
        # 注入本阶段引用的技能方法论（SKILL.md 正文）
        skills_ctx = await self._stage_skills_context(stage, requirement_id)
        if skills_ctx:
            prompt += "\n\n" + skills_ctx
        # 注入「本阶段历史已确认事项」：重跑时把此前多轮确认过的决策带进上下文，
        # 模型据此直接采用、不再重新列为待确认（满足「已确认过的事项不需要再次确认」）。
        prior_confirmed = await self.get_own_confirmed_items(requirement_id, stage["id"], codebase_id)
        if prior_confirmed:
            prompt += self._format_confirmed_reference(prior_confirmed)
        # 注入「上游阶段已确认决策」：下游 / 后续阶段直接采用、严禁再次列为待确认
        # （满足「已确认的事项不能在下一阶段或后面的阶段再次确认」；research 无上游则自然为空）。
        up_confirmed = await self.get_upstream_confirmed_items(requirement_id, stage["id"], codebase_id)
        if up_confirmed:
            prompt += self._format_upstream_confirmed_reference(up_confirmed)
        prompt += (
            "\n\n" + _DOC_OUTPUT_RULES
        )
        # 注入「本阶段引用的文档」与需求级「参考资料」（需求点 1 / 2）
        prompt = await self._append_references(prompt, requirement_id, stage)
        # F1 闭环：修复性重跑时注入上一轮未达标项 + 上一轮产出（在既有稿上修订而非重写）
        if fix_feedback:
            prompt += "\n\n" + fix_feedback
        # 可观测性：提示词体量分段（与执行器路径同口径）。超窗预检只报总数，
        # 看不出是哪一块撑爆的；这里把模板 / 需求 / 代码库 / 技能逐项记进日志。
        logger.info(
            "[diag] %s 提示词分段: 总 %d 字符 ≈ %d tokens ｜ 模板 %d / 需求 %d / "
            "代码库 %d / 技能 %d / 输出规范 %d / 上游输入 %d",
            stage["id"], len(prompt), estimate_tokens(prompt),
            len(prompt_tpl), len(requirement_content or ""), len(codebase or ""),
            len(skills_ctx), len(_DOC_OUTPUT_RULES),
            sum(len(v or "") for v in inputs.values()))
        async for ev in self.llm.run_agent_stream(
                stage["roles"][0], prompt, provider=provider, model=model,
                temperature=stage.get("temperature")):
            yield ev

    async def _run_multi_doc(self, stage: dict, requirement_id: str, provider: str = None, model: str = None,
                             code_changes: str = "", codebase_id: str = None, fix_feedback: str = ""):
        """多子阶段文档阶段（design / test / review）。

        code_changes: 评审（review）阶段按「本地代码地址 + 分支 + 时间范围」采集的 git 变更，
            由 run_stage 采集后透传，各子阶段提示词通过 {code_changes} 占位符注入
            （review 的两个子阶段——静态审查 / 业务逻辑审查——共享同一份被评审对象）。
        codebase_id: 前端选中单一「系统」运行时传入，使本阶段聚焦该代码库。
        """
        phases = list(stage.get("phases") or [])
        if not phases:
            # 与执行器 multi_doc 分支同构：空 phases 会让循环零次、静默产出空草稿，
            # 必须显式报错（自定义阶段创建时已由 validate_custom_stage 拦住，这里是旧数据兜底）。
            raise RuntimeError(
                f"阶段 `{stage['id']}`（multi_doc）未配置 phases，无法按子阶段执行。"
                "内置阶段请检查 config/sdlc.yaml 的 phases 声明与 config/stage_content 文件；"
                "自定义阶段请在流程编排面板补齐子阶段（每个子阶段需有 role 与提示词）。"
            )
        requirement_content = await self._requirement_content(requirement_id)
        # 注入预算随模型窗口缩放（理由同 _run_doc）
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None,
            repo_budget_chars=self._repo_budget(provider))
        inputs = await self._confirmed_inputs(requirement_id, stage, codebase_id)
        acceptance = await self._effective_acceptance(stage, requirement_id)
        # 以下注入项与子阶段 role 无关：提到调度之前只算一次。
        # 并行后每个分支都会走 execute，若仍放在循环里，realized（会扫代码库）、台账投影
        # （要读库）会被重复计算 N 次——纯属浪费，且并发读同一份投影没有意义。
        skills_ctx = await self._stage_skills_context(stage, requirement_id)
        realized = await self._realized_implementation(requirement_id, codebase_id=codebase_id)
        ledger_proj = await self.render_interaction_ledger(
            requirement_id, codebase_id=codebase_id, stage_id=stage.get("id") or "")
        prior_confirmed = await self.get_own_confirmed_items(requirement_id, stage["id"], codebase_id)
        up_confirmed = await self.get_upstream_confirmed_items(requirement_id, stage["id"], codebase_id)
        accept_block = (
            "\n\n# 验收标准（产出须满足，供人工确认）\n"
            + "\n".join(f"- {c}" for c in acceptance)
            + "\n\n" + _DOC_OUTPUT_RULES
        )

        async def execute(node: dict, ctx: Dict[str, str], emit) -> str:
            """单个子阶段的执行体：组装提示词 → 调用 LLM → 正文经 emit 回传调度器。

            `ctx` 是依赖子阶段已完成的正文（供 `{phase.<role>}` 渲染），由调度器按
            needs 图提供；默认依赖全部前置子阶段，与改造前的串行累积语义一致。
            """
            role = node["role"]
            label = node["label"]
            prompt_tpl, prompt_src = await self._prompt_tpl(stage, role, requirement_id)
            # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
            prompt_tpl = self._patch_missing_placeholders(stage, role, prompt_tpl)
            # 提示词生效来源属运行框架信息：用 notice 仅前端展示，不计入草稿正文（避免污染交付文档）。
            emit({"type": "notice", "text":
                  f"\n📝 子阶段「{label}」提示词生效来源：{self._prompt_source_label(prompt_src)}\n"
                  + self._prompt_health_notice(stage, role)})
            prompt = self._render(
                prompt_tpl,
                requirement_content=requirement_content,
                codebase=codebase,
                inputs=inputs,
                code_changes=code_changes,
                phase=ctx,
                realized=realized,
                # 跨系统交互契约台账投影（Design 子阶段据此对齐接口契约 / 数据模型）
                interaction_ledger=ledger_proj,
                pending_format_guide=_PENDING_FORMAT_GUIDE,
            )
            # 注入本阶段引用的技能方法论（SKILL.md 正文）
            if skills_ctx:
                prompt += "\n\n" + skills_ctx
            # 注入「本阶段历史已确认事项」：重跑时把此前多轮确认过的决策带进上下文，
            # 模型据此直接采用、不再重新列为待确认。
            if prior_confirmed:
                prompt += self._format_confirmed_reference(prior_confirmed)
            # 注入「上游阶段已确认决策」：下游 / 后续阶段直接采用、严禁再次列为待确认
            if up_confirmed:
                prompt += self._format_upstream_confirmed_reference(up_confirmed)
            # 注入「本阶段引用的文档」与需求级「参考资料」（需求点 1 / 2）
            prompt = await self._append_references(prompt, requirement_id, stage)
            prompt += accept_block
            # F1 闭环：修复性重跑时注入上一轮未达标项 + 上一轮产出（在每个子阶段提示词中生效）
            if fix_feedback:
                prompt += "\n\n" + fix_feedback
            text = ""
            async for ev in self.llm.run_agent_stream(
                    role, prompt, provider=provider, model=model,
                    temperature=stage.get("temperature")):
                if ev.get("type") == "content":
                    text += ev["text"]
                emit(ev)
            return text

        # 依赖图调度：默认串行（与改造前一致），声明 needs: [] 的子阶段才会并发。
        # 正文按声明顺序落稿、过程事件即时交错，由 run_phase_graph 保证。
        async for ev in run_phase_graph(
                stage, phases, execute,
                # 喂给下游子阶段的上下文用「已确认决策」块，避免重复确认；
                # 只影响 ctx，不影响已写入草稿的原文。
                postprocess=self.strip_pending_section):
            yield ev

    async def _run_build_self(self, stage: dict, requirement_id: str,
                              provider: str = None, model: str = None,
                              code_changes: str = "", codebase_id: str = None,
                              fix_feedback: str = "") -> AsyncIterator[dict]:
        """自研构建：forge 自带 LLM 产出「构建方案」文档（不实际改码）。

        与自研 doc 阶段同构（走 LLMClient，统一经 LiteLLM 代理），仅额外标注
        「自研模式：产出方案、未改动代码库」。若要 CLI 直接改码，请在定制入口把执行模式切到「执行器」。
        codebase_id：委托给 _run_doc（见其说明）。
        """
        yield {"type": "notice", "text":
               "\n🧩 自研构建模式：forge 自带 LLM 产出《构建方案》文档（不实际修改代码库）。"
               "如需 Claude Code 直接改码，请在「定制」中将执行模式切到「执行器」。\n"}
        async for ev in self._run_doc(stage, requirement_id, provider, model,
                                     code_changes=code_changes, codebase_id=codebase_id,
                                     fix_feedback=fix_feedback):
            yield ev

