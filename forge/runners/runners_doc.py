"""LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建方案）。"""

import logging

from typing import (
    Dict,
    AsyncIterator,
)

from .guidance import (
    _DOC_OUTPUT_RULES,
    _PENDING_FORMAT_GUIDE,
)

logger = logging.getLogger(__name__)


class RunnersDocMixin:
    """LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建方案）。"""

    async def _run_doc(self, stage: dict, requirement_id: str, provider: str = None, model: str = None,
                       code_changes: str = "", codebase_id: str = None, fix_feedback: str = ""):
        requirement_content = await self._requirement_content(requirement_id)
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None)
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
        requirement_content = await self._requirement_content(requirement_id)
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None)
        inputs = await self._confirmed_inputs(requirement_id, stage, codebase_id)
        acceptance = await self._effective_acceptance(stage, requirement_id)
        phase_outputs: Dict[str, str] = {}
        # 是否有子阶段产出偏薄（<30 字）。偏薄不致命：仍生成草稿供人工审阅，
        # 但需明确标注，避免误把残缺产出当成「已完成」。
        incomplete = False

        for ph in stage.get("phases", []):
            role = ph["role"]
            # 展示名优先用 phase.label（如「静态审查 / 业务逻辑审查」），缺省回落角色名
            label = ph.get("label") or role
            prompt_tpl, prompt_src = await self._prompt_tpl(stage, role, requirement_id)
            # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
            prompt_tpl = self._patch_missing_placeholders(stage, role, prompt_tpl)
            # 提示词生效来源属运行框架信息：用 notice 仅前端展示，不计入草稿正文（避免污染交付文档）。
            yield {"type": "notice", "text":
                   f"\n📝 子阶段「{label}」提示词生效来源：{self._prompt_source_label(prompt_src)}\n"
                   + self._prompt_health_notice(stage, role)}
            prompt = self._render(
                prompt_tpl,
                requirement_content=requirement_content,
                codebase=codebase,
                inputs=inputs,
                code_changes=code_changes,
                phase=phase_outputs,
                realized=await self._realized_implementation(requirement_id, codebase_id=codebase_id),
                # 跨系统交互契约台账投影（Design 子阶段据此对齐接口契约 / 数据模型）
                interaction_ledger=await self.render_interaction_ledger(
                    requirement_id, codebase_id=codebase_id,
                    stage_id=stage.get("id") or ""),
                pending_format_guide=_PENDING_FORMAT_GUIDE,
            )
            # 注入本阶段引用的技能方法论（SKILL.md 正文）
            skills_ctx = await self._stage_skills_context(stage, requirement_id)
            if skills_ctx:
                prompt += "\n\n" + skills_ctx
            # 注入「本阶段历史已确认事项」：重跑时把此前多轮确认过的决策带进上下文，
            # 模型据此直接采用、不再重新列为待确认。
            prior_confirmed = await self.get_own_confirmed_items(requirement_id, stage["id"], codebase_id)
            if prior_confirmed:
                prompt += self._format_confirmed_reference(prior_confirmed)
            # 注入「上游阶段已确认决策」：下游 / 后续阶段直接采用、严禁再次列为待确认
            up_confirmed = await self.get_upstream_confirmed_items(requirement_id, stage["id"], codebase_id)
            if up_confirmed:
                prompt += self._format_upstream_confirmed_reference(up_confirmed)
            # 注入「本阶段引用的文档」与需求级「参考资料」（需求点 1 / 2）
            prompt = await self._append_references(prompt, requirement_id, stage)
            prompt += (
                f"\n\n# 验收标准（产出须满足，供人工确认）\n"
                + "\n".join(f"- {c}" for c in acceptance)
                + "\n\n" + _DOC_OUTPUT_RULES
            )
            # F1 闭环：修复性重跑时注入上一轮未达标项 + 上一轮产出（在每个子阶段提示词中生效）
            if fix_feedback:
                prompt += "\n\n" + fix_feedback
            # 子阶段分隔：以干净的章节标题写入产出草稿（不暴露内部角色名 /「子阶段：」框架标记），
            # 便于审阅时区分各子阶段交付物，且不污染正文。
            yield {"type": "content", "text": f"\n## {label}\n"}
            phase_text = ""
            try:
                async for ev in self.llm.run_agent_stream(
                        role, prompt, provider=provider, model=model,
                        temperature=stage.get("temperature")):
                    if ev["type"] == "content":
                        phase_text += ev["text"]
                        yield ev
            except Exception as e:
                # 单个子阶段调用失败（网络/超时/网关错误等）不应连累整阶段：
                # 标注该子阶段失败、继续后续子阶段，并最终仍产出一份可审阅草稿。
                logger.error(f"子阶段 {role} 调用失败: {e}", exc_info=True)
                incomplete = True
                # 转换待确认 / 已确认章节为「已确认决策」块再作为后续子阶段上下文，
                # 避免下游子阶段重复确认
                phase_outputs[role] = self.strip_pending_section(phase_text)
                # 子阶段失败：仅前端展示（notice），不计入草稿正文（草稿只保留各子阶段交付物）。
                yield {"type": "notice", "text": f"\n⚠️ 子阶段 `{label}` 调用失败：{e}（该子阶段未完成，继续后续子阶段）\n"}
                continue
            # 收集本子阶段正文，供后续子阶段作为 phase 上下文（即便偏薄也保留，避免后续拿不到任何上下文）。
            # 注意：作为「喂给下游子阶段的上下文」时把待确认 / 已确认章节转为「已确认决策」块，
            # 避免下游子阶段把它们当新决策重复列出，同时保留用户填入的确认结论；
            # 这里只影响 phase_outputs 上下文，不影响最终保存进 full 草稿的原文（full 由 yield 的 content 事件累积）。
            phase_outputs[role] = self.strip_pending_section(phase_text)
            if len(phase_text.strip()) < 30:
                # 子阶段产出偏薄：标注为「未完成」但【不中止整阶段】，
                # 仍继续后续子阶段并最终产出可审阅草稿（而非整阶段无文档）。
                incomplete = True
                # 子阶段产出偏薄：仅前端展示（notice），不计入草稿正文。
                yield {"type": "notice", "text": f"\n⚠️ 子阶段 `{label}` 产出偏薄（{len(phase_text.strip())} 字），视为未完成，请重点审阅并可重跑该子阶段。\n"}
            else:
                # 完成标记：让控制台与产出都明确看到「该子阶段已完成」（含字数，便于核对）
                # 子阶段完成：仅前端展示（notice），不计入草稿正文。
                yield {"type": "notice", "text": f"\n✅ 子阶段 `{label}` 完成（{len(phase_text.strip())} 字）\n"}

        # 阶段级收口标记：仅前端展示（notice），不计入草稿正文（草稿只保留交付物）。
        if incomplete:
            yield {"type": "notice", "text":
                  f"\n⚠️ 阶段 `{stage['id']}` 存在产出偏薄的子阶段（见上方 ⚠️ 标记），已生成草稿供审阅；"
                  "请确认内容后点击「确认」，或重跑偏薄子阶段以获得更完整产出。\n"}
        else:
            yield {"type": "notice", "text": f"\n✅ 阶段 `{stage['id']}` 全部子阶段完成。\n"}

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

