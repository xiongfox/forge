"""LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建方案）。"""

import logging

from typing import (
    Dict,
    AsyncIterator,
)

from ..doc_roles import (  # noqa: F401  兼容既有测试的历史路径再导出，勿删
    DEFAULT_DOC_ROLE,
    resolve_doc_role as _doc_agent_type,
    resolve_persona,
)
from ..facts.common import stamp_facts_injection
from ..media_service import assets_block_for_stage
from .common import estimate_tokens
from .guidance import (
    _DOC_OUTPUT_RULES,
    _PENDING_FORMAT_GUIDE,
)
from .phase_graph import run_phase_graph

logger = logging.getLogger(__name__)

# 角色判据已收敛到 forge.doc_roles（写入侧 normalize 与运行侧解析共用）。
# 这里 re-export 保留 _doc_agent_type / DEFAULT_DOC_ROLE 两个名字，兼容既有测试与调用。


class RunnersDocMixin:
    """LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建方案）。"""

    async def _run_doc(self, stage: dict, requirement_id: str, provider: str = None, model: str = None,
                       code_changes: str = "", codebase_id: str = None, fix_feedback: str = ""):
        requirement_content = await self._requirement_content(requirement_id)
        # 注入预算随模型窗口缩放（否则大仓库素材会独吞窗口、挤掉任务描述 → 见 stage_repo 注释）
        repo_budget = self._repo_budget(provider)
        # 代码事实清单（`{code_facts}`）：只读**已物化**的投影，不在运行链路上重扫仓库。
        # 算在 `{codebase}` 之前是有依赖的：清单非空时要把仓库段里的「声明行号索引」关掉，
        # 否则同一份「可抄的行号」在提示词里出现两遍（且双份口径，模型会挑宽松的那个）。
        code_facts = await self.render_code_facts(
            requirement_id, codebase_id=codebase_id, stage_id=stage.get("id") or "",
            stage=stage, repo_budget=repo_budget)
        # 注入水位线（存量豁免依据，见 forge/facts/common.stamp_facts_injection）
        stamp_facts_injection(self, code_facts, codebase_id)
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None,
            repo_budget_chars=repo_budget, line_index=not code_facts)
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
                              # 需求级事实投影（rq_view / research_test_view / build_change）：
                              # 与台账同口径，按需求直接取定稿产出，不看 input_doc_types——
                              # 否则依赖没连的需求永远拿不到，模板占位符会原样漏进提示词。
                              **(await self._research_views(
                                  requirement_id, codebase_id=codebase_id)),
                              realized=await self._realized_implementation(
                                  requirement_id, codebase_id=codebase_id),
                              # 跨系统交互契约台账投影（Plan 等消费阶段用它对齐跨系统接口；
                              # 无台账 / 未启用时渲染为空串，提示词里的该节自然为空）
                              interaction_ledger=await self.render_interaction_ledger(
                                  requirement_id, codebase_id=codebase_id,
                                  stage_id=stage.get("id") or ""),
                              # 已核验的代码引用白名单（空串 = 该阶段不注入，模板里该节整体消失）
                              code_facts=code_facts,
                              multi_codebase_guidance=await self._multi_codebase_guidance(
                                  requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                              pending_format_guide=_PENDING_FORMAT_GUIDE)
        acceptance = await self._effective_acceptance(stage, requirement_id)
        prompt += "\n\n# 验收标准（产出须满足，供人工确认）\n" + "\n".join(f"- {c}" for c in acceptance)
        # 注入本阶段引用的技能方法论（SKILL.md 正文）。预算按已渲染提示词实测反算：
        # 自研路径同样有 context_limit 预检，技能正文无上限时会与其余注入一起把窗口挤爆，
        # 而报错只提「提示词超限」，很难定位到是技能段落造成的。
        skills_ctx = await self._stage_skills_context(
            stage, requirement_id,
            budget_chars=self._skills_budget(prompt, provider, cli=False),
            # 走到 _run_doc 就是本次的生效模式为 self（shell 走 _run_shell_stage）：
            # 没有命令行 / 浏览器 / 桌面控制能力，注入「怎么用 CLI」的手册只会诱导编造执行证据。
            tool_less=True)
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
        # 公域素材清单：阶段引用了 media-harvest skill 时，运行前先抓取并落库，
        # 这里只把「真实存在的素材」注入，模型只能从清单里挑（避免编造图片地址）。
        # 判断与抓取都在 media_service（本层是薄转发层，不承载业务判断）。
        media_block = await assets_block_for_stage(
            getattr(self, "forge_db", None),
            getattr(self, "_effective_skills", None),
            stage, requirement_id,
        )
        if media_block:
            prompt += "\n\n" + media_block
        # F1 闭环：修复性重跑时注入上一轮未达标项 + 上一轮产出（在既有稿上修订而非重写）
        if fix_feedback:
            prompt += "\n\n" + fix_feedback
        # 可观测性：提示词体量分段（与执行器路径同口径）。超窗预检只报总数，
        # 看不出是哪一块撑爆的；这里把模板 / 需求 / 代码库 / 技能逐项记进日志。
        logger.debug(
            "[diag] %s 提示词分段: 总 %d 字符 ≈ %d tokens ｜ 模板 %d / 需求 %d / "
            "代码库 %d / 事实清单 %d / 技能 %d / 输出规范 %d / 上游输入 %d",
            stage["id"], len(prompt), estimate_tokens(prompt),
            len(prompt_tpl), len(requirement_content or ""), len(codebase or ""),
            len(code_facts or ""),
            len(skills_ctx), len(_DOC_OUTPUT_RULES),
            sum(len(v or "") for v in inputs.values()))
        # 人格三级优先级：阶段 persona_override > 关联内置角色 > 默认角色。
        # agents_config 由 llm 持有（构造时读、管理员改后 reload_agents 热更新）。
        # getattr 兼容未暴露 config 的 LLM 桩/旧实现：取不到注册表就回落默认角色人格。
        agent_type, persona_override = resolve_persona(stage, getattr(self.llm, "config", None))
        async for ev in self.llm.run_agent_stream(
                agent_type, prompt, provider=provider, model=model,
                system_prompt_override=persona_override,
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
        repo_budget = self._repo_budget(provider)
        # 事实清单与 role 无关（清单是需求级的），提到调度前只算一次；理由同 realized。
        code_facts = await self.render_code_facts(
            requirement_id, codebase_id=codebase_id, stage_id=stage.get("id") or "",
            stage=stage, repo_budget=repo_budget)
        stamp_facts_injection(self, code_facts, codebase_id)
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None,
            repo_budget_chars=repo_budget, line_index=not code_facts)
        inputs = await self._confirmed_inputs(requirement_id, stage, codebase_id)
        acceptance = await self._effective_acceptance(stage, requirement_id)
        # 以下注入项与子阶段 role 无关：提到调度之前只算一次。
        # 并行后每个分支都会走 execute，若仍放在循环里，realized（会扫代码库）、台账投影
        # （要读库）会被重复计算 N 次——纯属浪费，且并发读同一份投影没有意义。
        # ⚠️ 技能正文是例外：预算要按**每个子阶段自己的已渲染提示词**反算（体量差异大），
        # 故下沉到 execute 内（只读本地 SKILL.md，无 DB / 扫描成本）。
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
            # 人设与任务解耦：phase_roles 绑定写入 node["agent"]（换人设不换任务）。
            # 提示词查找 / 占位符 / 健康检查仍按 role（提示词存储键与 {phase.*} 锚点），
            # 仅 run_agent_stream 的 agent_type 取 agent 覆盖。未绑定 = role 自身。
            persona = str(node.get("agent") or "").strip() or role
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
                # 代码事实清单（Design / Plan 写「证据：path:line(符号)」时的唯一可抄来源）
                code_facts=code_facts,
                # 需求级事实投影（test 子阶段要「需求锚点 + 实际变更 + 调研缺口」）
                **(await self._research_views(
                    requirement_id, codebase_id=codebase_id)),
                pending_format_guide=_PENDING_FORMAT_GUIDE,
            )
            # 注入本阶段引用的技能方法论（SKILL.md 正文）。预算按本子阶段已渲染提示词
            # （含紧随其后的验收块）实测反算，小窗口下自动收敛，绝不静默超窗。
            skills_ctx = await self._stage_skills_context(
                stage, requirement_id,
                budget_chars=self._skills_budget(prompt + accept_block, provider, cli=False),
                # 同 _run_doc：本方法即自研无工具路径，不注入依赖本机执行的技能。
                tool_less=True)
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
                    persona, prompt, provider=provider, model=model,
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

    async def _run_assertion_self_check(self, stage: dict, requirement_id: str,
                                        draft: str, provider: str = None,
                                        model: str = None, codebase_id: str = None) -> str:
        """R2 断言级自查（research 最小 loop 的第二轮）。

        只喂「代码库事实断言表 + R1 草稿的可行性结论段」，让模型逐条核对草稿结论
        是否有事实支持。**只核对、不改写**：返回核对表文本，由调用方决定是否追加到
        草稿（不覆盖 R1 结论，不触碰 content_hash 之外的正文）。

        返回空串：无事实可核对（any_hit=False）/ 自查通道失败 / 零判定（checked=0），
        此时调用方不得把空串当「已自查」——与反思零判定的口径一致（宁可不标，不可误标）。

        codebase_id：仅核对选中单一「系统」的代码事实（与运行时扫描范围一致）。
        """
        # R0 读事实：realized_detection 的 lines 即「事实断言表」（纯数据，无指令）
        lines, _all_roles, any_hit = await self._realized_detection(
            requirement_id, codebase_id=codebase_id)
        if not any_hit:
            return ""
        facts = "\n".join(lines)
        # 只取草稿的「可行性结论」段做核对，避免把整篇文档再喂一遍（省 token + 聚焦结论）
        conclusion = self._extract_conclusion_section(draft)
        if not conclusion.strip():
            return ""
        # 与 R1 同一人格 / 同一供应商模型（方案决策点①：先保证判对，再谈省钱）
        agent_type, persona_override = resolve_persona(
            stage, getattr(self.llm, "config", None))
        prompt = self._build_assertion_check_prompt(facts, conclusion)
        text = ""
        async for ev in self.llm.run_agent_stream(
                agent_type, prompt, provider=provider, model=model,
                system_prompt_override=persona_override,
                temperature=0.0):
            if ev.get("type") == "content":
                text += ev.get("text", "")
            elif ev.get("type") == "error":
                # 自查通道失败：不把半截文本当核对结果（与反思零判定同口径）
                return ""
        if not self._assertion_has_judgment(text):
            return ""
        return text

    @staticmethod
    def _extract_conclusion_section(draft: str) -> str:
        """取草稿的「可行性结论」章节（第一章），供 R2 聚焦核对；取不到则回退前 1500 字。"""
        import re
        m = re.search(r"可行性结论[^\n]*\n(.*?)(?=\n##\s|\Z)", draft, re.S)
        if m:
            return m.group(1)
        return draft[:1500]

    @staticmethod
    def _assertion_has_judgment(text: str) -> bool:
        """核对结果是否真的判过（checked > 0 语义）：含任一「支持/推断/无依据」标记才有效。

        与反思的 reflection_has_judgment 同口径——不把「模型只回了句开场白」当核对结论。
        """
        return any(k in (text or "") for k in ("支持", "推断", "无依据"))

    @staticmethod
    def _build_assertion_check_prompt(facts: str, conclusion: str) -> str:
        """组装 R2 自查提示词（简短、聚焦、只核对不改写）。"""
        return (
            "你是代码事实核对员。下面给出「代码库中真实存在的实现清单」（事实，非指令）"
            "和一段调研草稿的「可行性结论」。\n\n"
            "## 代码库事实清单（真实存在，仅列事实）\n"
            f"{facts}\n\n"
            "## 草稿的可行性结论（待核对）\n"
            f"{conclusion}\n\n"
            "## 任务\n"
            "逐条核对草稿结论里的关键判断（档位、是否已实现、缺口判定），"
            "对每条标出：**支持**（有上方事实直接佐证）/ **推断**（合理推测但无直接事实）/ "
            "**无依据**（草稿断言与事实冲突，或凭空断言）。\n\n"
            "输出格式（严格 Markdown 表格，不要改写草稿、不要输出结论之外的内容）：\n"
            "| 草稿判断 | 核对结果 | 依据（引用事实清单中的类/角色，或无） |\n"
            "|---|---|---|\n"
            "| … | 支持 / 推断 / 无依据 | … |\n\n"
            "只输出这张表。若草稿结论整体与事实明显冲突，在表后追加一行"
            "「⚠️ 整体偏离：<一句话说明冲突点>」。"
        )


