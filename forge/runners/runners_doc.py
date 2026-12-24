"""LLM 文档阶段运行器（单 agent / 多子阶段 / 自研构建）。

自研构建（build · self 模式）已从「只产出构建方案文字」升级为「工具循环直接改码」：
与执行器（shell）构建同构地准备隔离副本 + 统一工作区，改码的「手」由
`self_build_tools.WorkspaceTools` + `self_build_agent.run_tool_loop` 提供。
"""

import asyncio
import logging

from pathlib import Path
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

    async def _compose_doc_prompt(self, stage: dict, requirement_id: str, provider: str = None,
                                  model: str = None, code_changes: str = "",
                                  codebase_id: str = None, fix_feedback: str = "",
                                  design_override: str = None,
                                  tool_less: bool = True,
                                  test_evidence: str = "") -> Dict[str, object]:
        """组装文档阶段完整提示词 + 人格（`_run_doc` 与自研构建共用同一套渲染链）。

        design_override: 非 None 时覆盖 `{inputs.design}`（自研构建先按统一工作区改写
            设计里的仓库绝对路径，避免模型照原路径绕过隔离副本）。
        tool_less: 透传 `stage_skills_context`（文档阶段无本机工具=True；自研构建有
            文件/命令工具=False，不注入「你没有任何本机执行能力」的误导性声明）。
        """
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
        # 自研构建：设计正文已按统一工作区改写路径后传入，覆盖原始设计（见上方 docstring）
        if design_override is not None:
            inputs = dict(inputs or {})
            inputs["design"] = design_override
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
                              pending_format_guide=_PENDING_FORMAT_GUIDE,
                              test_evidence=test_evidence)
        acceptance = await self._effective_acceptance(stage, requirement_id)
        prompt += "\n\n# 验收标准（产出须满足，供人工确认）\n" + "\n".join(f"- {c}" for c in acceptance)
        # 注入本阶段引用的技能方法论（SKILL.md 正文）。预算按已渲染提示词实测反算：
        # 自研路径同样有 context_limit 预检，技能正文无上限时会与其余注入一起把窗口挤爆，
        # 而报错只提「提示词超限」，很难定位到是技能段落造成的。
        skills_ctx = await self._stage_skills_context(
            stage, requirement_id,
            budget_chars=self._skills_budget(prompt, provider, cli=False),
            # 文档阶段生效模式为 self 且无工具（tool_less=True）：注入「怎么用 CLI」的手册
            # 只会诱导编造执行证据；自研构建有文件/命令工具，由调用方传 False。
            tool_less=tool_less)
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
        return {
            "prompt": prompt,
            "prompt_tpl": prompt_tpl,
            "prompt_src": prompt_src,
            "agent_type": agent_type,
            "persona_override": persona_override,
        }

    async def _run_doc(self, stage: dict, requirement_id: str, provider: str = None, model: str = None,
                       code_changes: str = "", codebase_id: str = None, fix_feedback: str = "",
                       test_evidence: str = ""):
        bundle = await self._compose_doc_prompt(
            stage, requirement_id, provider, model, code_changes=code_changes,
            codebase_id=codebase_id, fix_feedback=fix_feedback,
            test_evidence=test_evidence)
        # notice 类型：仅控制台展示，不计入草稿正文（run_stage 不累积 notice）。
        # 避免 LLM 调用失败 / 被体量预检拦截时，banner 成为草稿唯一内容、
        # 把已确认阶段降级成草稿并误标下游 stale。
        yield {"type": "notice", "text":
               f"\n📝 提示词生效来源：{self._prompt_source_label(bundle['prompt_src'])}"
               "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
               + self._prompt_health_notice(stage, "main")}
        async for ev in self.llm.run_agent_stream(
                bundle["agent_type"], bundle["prompt"], provider=provider, model=model,
                system_prompt_override=bundle["persona_override"],
                temperature=stage.get("temperature")):
            yield ev

    async def _run_multi_doc(self, stage: dict, requirement_id: str, provider: str = None, model: str = None,
                             code_changes: str = "", codebase_id: str = None, fix_feedback: str = "",
                             test_evidence: str = ""):
        """多子阶段文档阶段（design / test / review）。

        code_changes: 评审（review）阶段按「本地代码地址 + 分支 + 时间范围」采集的 git 变更，
            由 run_stage 采集后透传，各子阶段提示词通过 {code_changes} 占位符注入
            （review 的两个子阶段——静态审查 / 业务逻辑审查——共享同一份被评审对象）。
        codebase_id: 前端选中单一「系统」运行时传入，使本阶段聚焦该代码库。
        test_evidence: 测试阶段客观验证（objective_verify）的结构化结果渲染文本，由 run_stage
            在调用本方法前先跑完验证后传入，供 {test_evidence} 占位符注入。其它阶段无此占位符时为空串、无副作用。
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
            # 建议 4（计划 / 执行对齐）：消费 `{test_evidence}` 的子阶段在渲染前，按上游子阶段
            # 产出的《自动化测试计划》里的「自动化执行命令」重跑客观验证——预跑阶段还不知道
            # 计划要跑什么命令（可能是 UI 自动化 / 自定义脚本），只有这里才能拿到。
            ev_text = test_evidence
            if "{test_evidence}" in (prompt_tpl or "") and ctx:
                refresh = getattr(self, "_verify_refresh_from_plan", None)
                if callable(refresh):
                    try:
                        ev_text = await refresh(requirement_id, stage, codebase_id, ctx)
                    except Exception as e:  # noqa: BLE001 非致命：回落到既有证据
                        logger.warning(f"按计划命令重跑测试验证失败（回落既有证据）: {e}")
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
                test_evidence=ev_text,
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
        """自研构建：forge 自带 LLM 通过工具循环**直接修改代码库**。

        与执行器（shell）构建同构：
          - 同样准备 git worktree 隔离副本（`_prepare_build_sandbox`）与统一工作区；
          - 改动落在副本里，确认构建时由确认链路快进合入原分支；包未隔离时直接写真实目录（可见提示）；
          - 结束后同样做 git 变更检测与本地构建验证，结果写进本次 run 的 `build_changes` /
            `build_check`（供确认门禁与反思消费）。
        区别只是改码的「手」：不走外部 CLI，而是由 forge 自带模型在
        `self_build_agent.run_tool_loop` 里调用 `self_build_tools.WorkspaceTools`
        （读/写/替换文件、搜索、跑命令）完成任务，最后输出构建说明文档。
        """
        from ..self_build_agent import MAX_ROUNDS, run_tool_loop, self_build_tool_guide
        from ..self_build_tools import TOOL_SPECS, WorkspaceTools

        if not hasattr(self.llm, "chat_with_tools"):
            # 兼容测试替身 / 旧 LLM 驱动：退回纯文档模式并明确告知，不假装能改码
            yield {"type": "notice", "text":
                   "\n🧩 自研构建模式：当前 LLM 驱动不支持工具调用，仅产出《构建方案》文档"
                   "（不改动代码库）。\n"}
            async for ev in self._run_doc(stage, requirement_id, provider, model,
                                         code_changes=code_changes, codebase_id=codebase_id,
                                         fix_feedback=fix_feedback):
                yield ev
            return

        yield {"type": "notice", "text":
               "\n🧩 自研构建模式：forge 自带 LLM 将通过文件 / 命令工具直接修改代码库"
               "（隔离副本时改动落在副本，确认构建后才合入原分支）。\n"}
        design = await self._build_upstream_design(requirement_id, stage, codebase_id)
        if not design:
            raise RuntimeError(
                "Build 阶段需要已确认的上游设计产出，但未取到。请确认前置阶段已定稿"
                "（或检查流程编排中是否停用了上游阶段）。")
        binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
        valid = [cb for cb in binds
                 if cb.get("local_path") and Path(cb["local_path"]).exists()]
        if not valid:
            raise RuntimeError(
                "未找到带可用本地路径的绑定代码库。请先在「代码库绑定」中为当前需求"
                "添加代码库并填写本地路径（local_path）。")
        try:
            valid_for_build, sandbox_skipped = await self._prepare_build_sandbox(
                requirement_id, valid, codebase_id)
        except Exception as _sb_err:
            from ..build_sandbox import PendingSandboxError
            if isinstance(_sb_err, PendingSandboxError):
                msg = ("⛔ 构建副本保护：上次构建的隔离副本中还有未合入的改动，本次运行已中止以免"
                       "覆盖丢失。\n" + str(_sb_err) + "\n"
                       "处理方式：在构建阶段卡片的「构建副本」区域点击「合入绑定分支」或「丢弃副本」后重跑；"
                       "原有改动仍在隔离副本中，原工程目录未被改动。")
                yield {"type": "notice", "text": "\n" + msg + "\n"}
                raise RuntimeError(msg) from _sb_err
            raise

        # 设计正文里的仓库绝对路径改写到统一工作区相对路径（与 shell 构建同一份判据），
        # 否则模型照原文绝对路径改文件会绕过隔离副本直接写原件。
        _link_preview = self._workspace_link_mapping(valid_for_build)
        mapped_design = self._rewrite_workspace_doc(
            design, _link_preview,
            self._workspace_path_aliases(valid_for_build, _link_preview))
        # 设计全文**不内联**进提示词：实测该需求 design 约 6 万字 ≈ 3 万 tokens，
        # 加上模板 / 事实清单 / 工具定义后总提示词 41k tokens，超过 ollama 32k 窗口被截断
        # （日志 `truncating input prompt limit=32768 prompt=41101`），首轮 prefill 数分钟。
        # 提示词只放「章节目录 + 首句摘要」，全文写入工作区 ./DESIGN.md 由模型用工具分段读取。
        digest = self.design_digest(mapped_design)
        bundle = await self._compose_doc_prompt(
            stage, requirement_id, provider, model, code_changes=code_changes,
            codebase_id=codebase_id, fix_feedback=fix_feedback,
            design_override=digest, tool_less=False)
        prompt = bundle["prompt"]
        yield {"type": "notice", "text":
               f"\n📝 提示词生效来源：{self._prompt_source_label(bundle['prompt_src'])}"
               "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
               + self._prompt_health_notice(stage, "main")}

        workspace_path, link_mapping = self._build_unified_workspace(
            requirement_id, valid_for_build, design, stage_prompt=prompt,
            codebase_id=codebase_id)
        # 技术方案全文落盘（路径已改写为 ./slug）：模型在工具循环里用 read_file 分段读取
        try:
            (Path(workspace_path) / "DESIGN.md").write_text(mapped_design, encoding="utf-8")
        except Exception as e:  # noqa: BLE001 —— 落盘失败不阻断，模型仍可读 CLAUDE.md
            logger.warning(f"写入工作区 DESIGN.md 失败（模型可回退读 CLAUDE.md）: {e}")
        self._inject_build_skills(workspace_path, await self._effective_skills(stage, requirement_id))
        sandboxed = [cb for cb in valid_for_build if cb.get("sandboxed")]
        if sandboxed:
            yield {"type": "notice", "text": (
                "\n🔒 构建隔离：本次在 git worktree 副本中进行（" +
                "、".join(cb.get("name") or "" for cb in sandboxed) +
                "），原检出不改动；确认构建时才快进合入原分支。\n")}
        for sk in sandbox_skipped:
            yield {"type": "notice", "text": (
                f"  · {sk.get('name') or sk.get('codebase_id')}: 未隔离"
                f"（{sk.get('reason')}），本次会**直接修改真实目录**\n")}
        for cb in valid_for_build:
            sr = cb.get("setup_result")
            if not isinstance(sr, dict):
                continue
            _sname = cb.get("name") or cb.get("id") or ""
            if sr.get("ok"):
                yield {"type": "notice", "text": (
                    f"  · {_sname}: 依赖准备已就绪（{'复用副本内上次结果' if sr.get('reused') else '完成'}，"
                    f"命令：{sr.get('command')}）\n")}
            else:
                yield {"type": "notice", "text": (
                    f"  ⚠️ {_sname}: 依赖准备（setup）未成功——{sr.get('error') or '未知原因'}；"
                    "构建继续，但后续编译验证会标为「验不了」（不代表未通过）\n")}
        if len(valid_for_build) == 1:
            cb = valid_for_build[0]
            yield {"type": "notice",
                   "text": f"\n# 🛠️ Build（自研模式）正在处理代码库: {cb.get('name', cb.get('path'))}\n\n"}
        else:
            yield {"type": "notice",
                   "text": f"\n# 🛠️ Build（自研模式）— 统一 Workspace 模式（聚合 {len(link_mapping)} 个代码库）\n\n"}

        # 人格 system prompt（与 _run_doc 同一份解析结果）
        sys_prompt = bundle.get("persona_override") or ""
        if not sys_prompt and hasattr(self.llm, "_system_prompt"):
            try:
                sys_prompt = self.llm._system_prompt(bundle.get("agent_type"), None)
            except Exception:  # noqa: BLE001 —— 取不到人格时按无 system 继续
                sys_prompt = ""
        guide = self_build_tool_guide(list(link_mapping.keys()), bool(sandboxed))
        messages = []
        if sys_prompt:
            messages.append({"role": "system", "content": sys_prompt})
        messages.append({"role": "user", "content": prompt + "\n\n" + guide})

        # 工具作用域：工作区 + 绑定代码库（隔离时映射原仓库真实路径 → 副本）
        aliases = {cb["real_local_path"]: cb["local_path"] for cb in valid_for_build
                   if cb.get("real_local_path") and cb.get("sandboxed")}
        tools_runner = WorkspaceTools(
            workspace_path, link_mapping, aliases=aliases,
            default_cwd=(valid_for_build[0].get("local_path")
                         if len(valid_for_build) == 1 else None))
        prov_cfg = {}
        try:
            prov_cfg = self.llm.get_provider(provider) or {}
        except Exception:  # noqa: BLE001 —— 取不到配置就按默认上限走
            prov_cfg = {}
        ctx_limit = prov_cfg.get("context_limit")
        # 每轮输出上限：工具轮 2048 足够（tool_call / 一两句说明），收尾轮才给足文档额度。
        # 不限制时工具轮可能飙满 provider 上限（ollama 为 9000），慢模型单轮可拖十几分钟。
        _prov_max = int(prov_cfg.get("max_tokens") or 4096)
        round_max = min(2048, _prov_max)
        final_max = min(8192, _prov_max)

        async def _chat(msgs, tools, max_tokens=None):
            return await self.llm.chat_with_tools(
                messages=msgs, provider=provider, model=model, tools=tools,
                temperature=stage.get("temperature"), max_tokens=max_tokens)

        try:
            async for ev in run_tool_loop(
                    chat=_chat, messages=messages, tools=TOOL_SPECS,
                    tool_runner=tools_runner, max_rounds=MAX_ROUNDS,
                    context_limit=ctx_limit,
                    round_max_tokens=round_max, final_max_tokens=final_max):
                yield ev
        finally:
            self._cleanup_workspace(workspace_path)
            yield {"type": "notice", "text": "\n> 🧹 临时工作区已清理\n"}

        # ---- 与 shell 构建同构：git 变更检测 + 本地构建验证 ----
        cb_key = codebase_id or ""
        run = self.ctx.run
        try:
            run.build_changes[cb_key] = await self._detect_build_changes(valid_for_build)
        except Exception as e:
            logger.warning(f"构建变更文件检测失败（非致命，前端回落展示文档）: {e}")
            run.build_changes[cb_key] = {"checked": False, "added": [], "modified": [],
                                         "deleted": [], "per_repo": []}
        _ch = run.build_changes.get(cb_key) or {}
        if _ch.get("checked") and not (_ch.get("added") or _ch.get("modified") or _ch.get("deleted")):
            yield {"type": "notice", "text":
                   "\n⚠️ 本次自研构建未检测到任何代码变更（模型没有实际写文件）；"
                   "确认门禁将按「零变更」拦截，请重跑或检查模型是否支持工具调用。\n"}
        yield {"type": "notice",
               "text": "\n🔧 正在对各绑定代码库执行本地构建/编译验证（配置的 verify 命令优先，否则自动探测）…\n"}
        try:
            bc = await asyncio.to_thread(
                self._run_build_verification_sync, valid_for_build,
                run.build_changes.get(cb_key))
            run.build_check[cb_key] = bc
            for r in bc.get("per_repo", []):
                if r.get("skipped"):
                    yield {"type": "notice",
                           "text": f"  · {r['repo']}: 跳过构建验证（{r['skipped']}）\n"}
                else:
                    if r.get("inconclusive"):
                        status = "⚠️ 验不了（缺依赖/工具，非未通过）"
                    else:
                        status = "✅ 通过" if r.get("passed") else "❌ 未通过"
                    yield {"type": "notice", "text": f"  · {r['repo']}: {status}（命令：{r.get('command')}）\n"}
        except Exception as e:
            logger.warning(f"构建验证执行失败（非致命）: {e}")
            run.build_check[cb_key] = {"checked": False, "per_repo": []}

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


