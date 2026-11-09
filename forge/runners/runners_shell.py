"""外部 CLI 执行器（Claude Code）经 LiteLLM 代理运行阶段。"""

import asyncio
import json
import logging
import os
import shutil
import tempfile

from pathlib import Path
from typing import (
    Dict,
    List,
    AsyncIterator,
)
from ..stage_constants import SHELL_CLIS

from . import common
from .common import (
    ExecutorCancelled,
    _EXEC_CANCEL,
    _EXEC_PROCS,
    _bad_line_event,
    _build_cli_env,
    _escalate_kill,
    _parse_claude_stream_event,
    _phase_scratch_dir,
)
from .guidance import (
    _DOC_OUTPUT_RULES,
    _PENDING_FORMAT_GUIDE,
)

logger = logging.getLogger(__name__)


class RunnersShellMixin:
    """外部 CLI 执行器（Claude Code）经 LiteLLM 代理运行阶段。"""

    async def _run_shell_stage(self, stage: dict, requirement_id: str,
                               provider: str = None, model: str = None,
                               shell_cli: str = "claude",
                               code_changes: str = "", codebase_id: str = None,
                               fix_feedback: str = "") -> AsyncIterator[str]:
        """外部 CLI 执行器：借用 Claude Code CLI 的执行能力执行本阶段。

        - kind=claude_code（构建）：构建统一工作区（符号链接聚合真实代码库）+ 注入技能，
          CLI 在工作区内直接改码（edit_files=True）；
        - kind=multi_doc（design/review/test）：按 phases 逐个串行执行，每个子阶段独立一次
          CLI 调用（scratch 空目录、edit_files=False 仅捕获文本产出），后置子阶段经
          {phase.<role>} 引用前置子阶段产出——与自研 _run_multi_doc 同构；
        - 其余 kind（research/plan 等 doc 阶段）：顶层 prompt 单次执行（edit_files=False）。
        执行器 CLI 一律经 LiteLLM 代理（Claude Code → ANTHROPIC_BASE_URL），
        做到「所有 LLM 调用统一走 LiteLLM」。

        code_changes: 评审（review）阶段采集的 git 变更，透传给各子阶段提示词的
            {code_changes} 占位符（与自研 _run_multi_doc 一致）。
        """
        if shell_cli not in SHELL_CLIS:
            shell_cli = "claude"
        is_build = stage.get("kind") == "claude_code"

        # 解析执行器后端（provider 须为 claude_cli 类型，经 LiteLLM 代理）
        cli_provider_name, cli_model = await self._effective_llm(
            stage, requirement_id, param_provider=provider, param_model=model)
        try:
            cli_provider = self.llm.get_provider(cli_provider_name)
        except KeyError:
            cli_provider = None
        # 执行器后端解析：看板执行器模式下前端不持久化 provider（仅持久化模型别名），
        # 传入的 provider 往往是自研路径的全局默认（如 lan_gateway，openai 类型）——此时
        # 忽略它，回退到本阶段 sdlc.yaml 配置的 claude_cli 后端。
        # ⚠️ 关键：模型（cli_model）一律尊重显式选择（参数 / 需求覆盖 / 阶段模型别名），
        # 即使后端回退也【不】在此清零——用户显式选的模型别名仍由 LiteLLM 统一路由。
        # 仅当完全未指定模型时，_run_shell_stream 才会用后端 default_model。
        if not cli_provider or cli_provider.get("type") != "claude_cli":
            # 优先用本阶段配置的 claude_cli 后端；否则回退到全局第一个 claude_cli 类型供应商。
            # 执行器 shell 模式语义上必须走 claude_cli 后端；provider 字段在 shell 模式下仅作
            # 「模型筛选器」，不决定后端。故当其仍为自研 openai 后端时（如把 research/plan 等
            # 自研阶段切到执行器），忽略它并自动选用 claude_litellm，避免「选了执行器却因
            # provider 仍是自研后端而报错」导致无法执行。
            fb_name = stage.get("provider")
            fb = None
            if fb_name:
                try:
                    fb = self.llm.get_provider(fb_name)
                except KeyError:
                    fb = None
            if fb and fb.get("type") == "claude_cli":
                cli_provider_name, cli_provider = fb_name, fb
            if not cli_provider or cli_provider.get("type") != "claude_cli":
                # 全局回退：遍历供应商表，取第一个 type==claude_cli 的后端（如 claude_litellm）。
                # 注意 list_providers() 返回 {default_provider, providers:[{name,type,...}]}，
                # 须取 providers 列表遍历；并用 get_provider 取完整后端字典（含 api_key/base_url）。
                for _item in self.llm.list_providers().get("providers", []):
                    if _item.get("type") == "claude_cli":
                        cli_provider_name = _item["name"]
                        cli_provider = self.llm.get_provider(cli_provider_name)
                        break
            # 注意：cli_model 保持原值（显式选择的模型别名），不重置为 None。
        if not cli_provider or cli_provider.get("type") != "claude_cli":
            raise RuntimeError(
                f"执行器模式需要 `claude_cli` 类型供应商后端（当前解析为 `{cli_provider_name}`，"
                f"类型 `{cli_provider.get('type') if cli_provider else '未知'}`）。\n"
                "请在 config/sdlc.yaml 该阶段设置 provider: claude_litellm，"
                "并确保 config/providers.yaml 中存在 type: claude_cli 的供应商（经 LiteLLM 代理）。"
            )

        # 阶段提示词（与 doc / multi_doc 阶段共用同一套覆盖优先级）
        requirement_content = await self._requirement_content(requirement_id)
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None)
        inputs = await self._confirmed_inputs(requirement_id, stage, codebase_id)

        if is_build:
            # ---- 构建：需要已确认 Design + 可用本地代码库，CLI 直接改码 ----
            # build（kind=claude_code）的提示词在顶层 prompt 字段，key 固定 "main"。
            prompt_tpl, prompt_src = await self._prompt_tpl(stage, "main", requirement_id)
            # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
            prompt_tpl = self._patch_missing_placeholders(stage, "main", prompt_tpl)
            # notice 类型：仅控制台展示，不计入草稿正文（run_stage 不累积 notice）。
            yield {"type": "notice", "text":
                   f"\n📝 提示词生效来源：{self._prompt_source_label(prompt_src)}"
                   "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
                   + self._prompt_health_notice(stage, "main")}
            stage_prompt = self._render(
                prompt_tpl,
                requirement_content=requirement_content,
                codebase=codebase, inputs=inputs,
                code_changes=code_changes,
                # 构建同样注入台账：改码时不得违反已冻结的跨系统契约
                interaction_ledger=await self.render_interaction_ledger(
                    requirement_id, codebase_id=codebase_id,
                    stage_id=stage.get("id") or ""),
                # 多代码库专项指引：build 提示词里也引用了该占位符，此前漏传会原样漏出
                # `{multi_codebase_guidance}` 字样（_render 对未知占位符保留原文）。
                multi_codebase_guidance=await self._multi_codebase_guidance(
                    requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                pending_format_guide=_PENDING_FORMAT_GUIDE,
            )
            # ---- 构建：需要已确认 Design + 可用本地代码库，CLI 直接改码 ----
            design = await self.state.get_confirmed_input(requirement_id, "design", codebase_id)
            if not design:
                raise RuntimeError("Build 阶段需要已确认的 Design 产出，但未取到。")
            binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
            valid = [cb for cb in binds
                     if cb.get("local_path") and Path(cb["local_path"]).exists()]
            if not valid:
                raise RuntimeError(
                    "未找到带可用本地路径的绑定代码库。请先在「代码库绑定」中为当前需求"
                    "添加代码库并填写本地路径（local_path）。"
                )
            engineer_config = self.llm.config.get("dev_engineer", {})
            allowed_tools = engineer_config.get("allowed_tools", [])
            workspace_path, link_mapping = self._build_unified_workspace(
                requirement_id, valid, design, stage_prompt=stage_prompt, codebase_id=codebase_id)
            # 把本阶段引用的技能复制到统一工作区的 .claude/skills，使 CLI 像原生技能一样发现并调用
            self._inject_build_skills(workspace_path, await self._effective_skills(stage, requirement_id))
            if len(valid) == 1:
                cb = valid[0]
                yield f"\n# 🛠️ Build 正在处理代码库: {cb.get('name', cb.get('path'))}\n\n"
            else:
                yield f"\n# 🛠️ Build — 统一 Workspace 模式（聚合 {len(link_mapping)} 个代码库）\n\n"
            # 下发指令 = 阶段提示词（默认 / 自定义均可）+ 固定的工作区阅读要求。
            short_prompt = (
                (f"{stage_prompt.strip()}\n\n" if stage_prompt.strip() else "")
                + "请先阅读当前工作区下的 CLAUDE.md 文件，获取完整开发任务（技术方案）与代码库目录结构，"
                "然后严格按照其中的技术方案直接完成代码修改，不要只输出方案或总结。"
                "本工作区通过符号链接映射真实代码库，所有修改会直接写回真实代码库。"
            )
            # ⚠️ 内联技能方法论正文：build 路径把技能名塞进提示词、并依赖 .claude/skills
            # 目录注入；此处再内联一份正文，确保 CLI 无论以何种方式消费技能都能拿到方法论。
            skills_ctx = await self._stage_skills_context(stage, requirement_id)
            if skills_ctx:
                short_prompt += "\n\n" + skills_ctx
            skill_names = await self._effective_skills(stage, requirement_id)
            if skill_names:
                # ⚠️ 仅动态引用「生效技能列表」，【绝不】硬编码具体技能名 / 用法顺序：
                # 技能清单是 sdlc.yaml（或需求覆盖）的动态数据，一旦改 skills 列表，硬编码示例
                # 就会与真实列表脱节、误导 CLI。方法论正文已由上方 skills_ctx 内联，模型可直接消费，
                # 此处只负责「指向方法论所在位置」，不替模型写死工作流。
                where = ".claude/skills（工作区）"
                short_prompt += (
                    "\n\n本阶段可用技能（方法论正文见上方内联内容，完整版亦在 " + where
                    + " 中）：" + "、".join(skill_names) + "。请在执行中按需调用其方法论。"
                )
            try:
                async for chunk in self._run_shell_stream(shell_cli, workspace_path, short_prompt,
                                                          allowed_tools, cli_provider, cli_model, edit_files=True,
                                                          requirement_id=requirement_id, stage=stage.get("id"),
                                                          codebase_id=codebase_id):
                    yield chunk
            finally:
                self._cleanup_workspace(workspace_path)
                yield "\n> 🧹 临时工作区已清理\n"
            # ---- 构建结束：检测真实代码库的变更文件（新增 / 修改 / 删除）----
            # git 是磁盘真实状态，不依赖 CLI 事件格式（claude 通用），作为
            # 「构建产出仅列变更文件」的权威来源。非 git 仓库 / git 不可用则跳过
            # （前端回落为展示构建文档）。仅 kind=claude_code 且执行器直接改码时触发。
            cb_key = codebase_id or ""
            try:
                self._build_changes_by_cb[cb_key] = await self._detect_build_changes(valid)
            except Exception as e:
                logger.warning(f"构建变更文件检测失败（非致命，前端回落展示文档）: {e}")
                self._build_changes_by_cb[cb_key] = {"checked": False, "added": [], "modified": [], "deleted": [], "per_repo": []}
            # ---- 构建结束后自动验证「本地构建/编译通过」：在真实代码库目录执行探测到的构建命令 ----
            # 作为「构建阶段验收标准」的客观证据，喂给运行后反思；失败仅标记违规、不阻断确认。
            # C2 隔离：验证结果按系统槽位写入（不再用实例单例，避免多系统并行 build 交叉覆盖）。
            yield {"type": "notice", "text": "\n🔧 正在对各绑定代码库执行本地构建/编译验证（自动探测命令）…\n"}
            try:
                bc = await asyncio.to_thread(
                    self._run_build_verification_sync, valid, self._build_changes_by_cb.get(cb_key))
                self._build_check_by_cb[cb_key] = bc
                for r in bc.get("per_repo", []):
                    if r.get("skipped"):
                        yield {"type": "notice",
                               "text": f"  · {r['repo']}: 跳过构建验证（{r['skipped']}）\n"}
                    else:
                        status = "✅ 通过" if r.get("passed") else "❌ 未通过"
                        yield {"type": "notice", "text": f"  · {r['repo']}: {status}（命令：{r.get('command')}）\n"}
            except Exception as e:
                logger.warning(f"构建验证执行失败（非致命）: {e}")
                self._build_check_by_cb[cb_key] = {"checked": False, "per_repo": []}
        elif stage.get("kind") == "multi_doc":
            # ---- multi_doc（design/review/test）执行器：按子阶段串行执行 ----
            # ⚠️ multi_doc 没有顶层 prompt，提示词按 phase role 逐个取（key=role，而非 "main"）。
            # 早期缺陷：误用 key="main" 取不到任何 phase，_prompt_tpl 回落
            # stage.get("prompt","") 得空串 → claude -p "" 报
            # "Input must be provided either through stdin or as a prompt argument when using --print"。
            # 与自研 _run_multi_doc 同构：每子阶段独立一次 CLI 调用（scratch 空目录、
            # edit_files=False 仅捕获最终文本），后置子阶段经 {phase.<role>} 引用前置产出。
            phases = list(stage.get("phases") or [])
            if not phases:
                raise RuntimeError(
                    f"阶段 `{stage['id']}`（multi_doc）未配置 phases，无法按子阶段执行。"
                    "请在 config/sdlc.yaml 为该阶段补充 phases[].prompt。"
                )
            # 过程性提示改为 notice 事件：仅前端展示、不计入草稿正文（避免执行过程污染产出文档）
            yield {"type": "notice", "text":
                   f"🐚 执行器执行（{shell_cli}）· 仅捕获最终文本产出（不改动任何文件），"
                   "运行过程流不计入最终文档\n"}
            acceptance = await self._effective_acceptance(stage, requirement_id)
            skills_ctx = await self._stage_skills_context(stage, requirement_id)
            realized = await self._realized_implementation(
                requirement_id, codebase_id=codebase_id)
            # 重跑时把此前多轮确认过的决策带进上下文（模型据此直接采用、不再重新列为待确认）
            prior_confirmed = await self.get_own_confirmed_items(requirement_id, stage["id"], codebase_id)
            # 上游阶段已确认决策：下游 / 后续阶段直接采用、严禁再次列为待确认
            up_confirmed = await self.get_upstream_confirmed_items(requirement_id, stage["id"], codebase_id)
            phase_outputs: Dict[str, str] = {}
            for ph in phases:
                role = ph["role"]
                label = ph.get("label") or role
                prompt_tpl, prompt_src = await self._prompt_tpl(stage, role, requirement_id)
                # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
                prompt_tpl = self._patch_missing_placeholders(stage, role, prompt_tpl)
                yield {"type": "notice", "text":
                       f"\n📝 子阶段「{label}」提示词生效来源：{self._prompt_source_label(prompt_src)}"
                       "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
                       + self._prompt_health_notice(stage, role)}
                prompt = self._render(
                    prompt_tpl,
                    requirement_content=requirement_content,
                    codebase=codebase, inputs=inputs,
                    code_changes=code_changes,
                    phase=phase_outputs,
                    realized=realized,
                    # 执行器 multi_doc（design/review/test）：同样注入台账投影
                    interaction_ledger=await self.render_interaction_ledger(
                        requirement_id, codebase_id=codebase_id,
                        stage_id=stage.get("id") or ""),
                    # design 子阶段提示词引用了 {multi_codebase_guidance}，此前漏传会原样漏出占位符
                    multi_codebase_guidance=await self._multi_codebase_guidance(
                        requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                    pending_format_guide=_PENDING_FORMAT_GUIDE,
                )
                # 注入本阶段引用的技能方法论（SKILL.md 正文），与自研 _run_multi_doc 一致
                if skills_ctx:
                    prompt += "\n\n" + skills_ctx
                # 注入「本阶段历史已确认事项」：重跑时把此前多轮确认过的决策带进上下文
                if prior_confirmed:
                    prompt += self._format_confirmed_reference(prior_confirmed)
                # 注入「上游阶段已确认决策」：下游 / 后续阶段直接采用、严禁再次列为待确认
                if up_confirmed:
                    prompt += self._format_upstream_confirmed_reference(up_confirmed)
                prompt += (
                    "\n\n# 验收标准（产出须满足，供人工确认）\n"
                    + "\n".join(f"- {c}" for c in acceptance)
                    + "\n\n" + _DOC_OUTPUT_RULES
                    + "\n\n请直接输出完整 Markdown 文档。"
                )
                if not prompt.strip():
                    raise RuntimeError(
                        f"子阶段 `{label}` 的提示词为空：请在 config/sdlc.yaml 的 "
                        f"phases[{role}].prompt 或「阶段定制」中补充后再以执行器模式运行。"
                    )
                # 子阶段分隔：以干净的章节标题写入草稿（不暴露内部角色名 /「子阶段：」框架标记）
                yield f"\n## {label}\n"
                phase_text = ""
                # C3: 每个子阶段分配独立 scratch 目录（带 stage/role/codebase 维度，
                # 可追溯到具体阶段·子阶段），避免不同子阶段交叉污染工作区。
                scratch = _phase_scratch_dir(stage.get("id"), role, codebase_id)
                try:
                    async for chunk in self._run_shell_stream(
                            shell_cli, scratch, prompt, [], cli_provider, cli_model,
                            edit_files=False,
                            requirement_id=requirement_id, stage=stage.get("id"),
                            codebase_id=codebase_id):
                        if isinstance(chunk, dict):
                            # thought/notice 等事件：仅前端展示，不计入本子阶段正文
                            yield chunk
                        else:
                            phase_text += chunk
                            yield chunk
                finally:
                    try:
                        shutil.rmtree(scratch)
                    except Exception:
                        pass
                # 作为后置子阶段上下文时把待确认 / 已确认章节转为「已确认决策」块，
                # 避免下游重复确认，同时保留用户填入的确认结论（不影响已 yield 进草稿的原文）
                phase_outputs[role] = self.strip_pending_section(phase_text)
                n = len(phase_text.strip())
                if n < 30:
                    # 仅前端展示（notice），不计入草稿正文（run_stage shell 分支只累积 str，这里改 dict 即不进草稿）
                    yield {"type": "notice", "text":
                           f"\n⚠️ 子阶段 `{label}` 产出偏薄（{n} 字），视为未完成，请重点审阅并可重跑该子阶段。\n"}
                else:
                    yield {"type": "notice", "text": f"\n✅ 子阶段 `{label}` 完成（{n} 字）\n"}
            yield {"type": "notice", "text": f"\n✅ 阶段 `{stage['id']}` 全部子阶段完成。\n"}
        else:
            # ---- doc 类阶段（research/plan）执行器：顶层 prompt 单次执行，仅捕获文本 ----
            prompt_tpl, prompt_src = await self._prompt_tpl(stage, "main", requirement_id)
            # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
            prompt_tpl = self._patch_missing_placeholders(stage, "main", prompt_tpl)
            # notice 类型：仅控制台展示，不计入草稿正文（run_stage 不累积 notice）。
            yield {"type": "notice", "text":
                   f"\n📝 提示词生效来源：{self._prompt_source_label(prompt_src)}"
                   "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
                   + self._prompt_health_notice(stage, "main")}
            stage_prompt = self._render(
                prompt_tpl,
                requirement_content=requirement_content,
                codebase=codebase, inputs=inputs,
                code_changes=code_changes,
                # 执行器 doc 阶段（research/plan 等）同样注入台账投影
                interaction_ledger=await self.render_interaction_ledger(
                    requirement_id, codebase_id=codebase_id,
                    stage_id=stage.get("id") or ""),
                # research 引用 {realized}、research/plan 引用 {multi_codebase_guidance}：
                # 此前该分支均未传，占位符会原样漏进交付文档（_render 保留未知占位符原文）。
                realized=await self._realized_implementation(
                    requirement_id, codebase_id=codebase_id),
                multi_codebase_guidance=await self._multi_codebase_guidance(
                    requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                pending_format_guide=_PENDING_FORMAT_GUIDE,
            )
            # 执行器 doc 阶段同样强制「只输出交付物、禁过程独白」（与自研 _run_doc 一致），
            # 此前该分支漏加，导致 research/plan 在执行器模式下仍可能把中间产物写进交付文档。
            # 注入「本阶段历史已确认」与「上游阶段已确认决策」：重跑 / 下游阶段直接采用、不重复确认。
            prior_confirmed = await self.get_own_confirmed_items(requirement_id, stage["id"], codebase_id)
            if prior_confirmed:
                stage_prompt += self._format_confirmed_reference(prior_confirmed)
            up_confirmed = await self.get_upstream_confirmed_items(requirement_id, stage["id"], codebase_id)
            if up_confirmed:
                stage_prompt += self._format_upstream_confirmed_reference(up_confirmed)
            stage_prompt += "\n\n" + _DOC_OUTPUT_RULES
            # F1 闭环：修复性重跑时注入上一轮未达标项 + 上一轮产出（CLI 在既有稿上修订）
            if fix_feedback:
                stage_prompt += "\n\n" + fix_feedback
            if not stage_prompt.strip():
                # 快速失败：空 prompt 传给 claude -p 只会得到
                # "Input must be provided either through stdin or as a prompt argument"，
                # 对用户毫无指引；这里直接给出可操作的错误。
                raise RuntimeError(
                    f"阶段 `{stage['id']}` 的提示词为空：请在 config/sdlc.yaml 的 prompt "
                    "或「阶段定制」中补充后再以执行器模式运行。"
                )
            scratch = tempfile.mkdtemp(prefix="forge_shell_")
            # 过程性提示改为 notice 事件：仅前端展示、不计入草稿正文（避免执行过程污染产出文档）
            yield {"type": "notice", "text":
                   f"🐚 执行器执行（{shell_cli}）· 仅捕获最终文本产出（不改动任何文件），"
                   "运行过程流不计入最终文档\n"}
            try:
                async for chunk in self._run_shell_stream(shell_cli, scratch, stage_prompt,
                                                          [], cli_provider, cli_model, edit_files=False,
                                                          requirement_id=requirement_id, stage=stage.get("id"),
                                                          codebase_id=codebase_id):
                    yield chunk
            finally:
                try:
                    shutil.rmtree(scratch)
                except Exception:
                    pass

    @staticmethod
    def _normalize_cli_model(cli: str, model: str) -> str:
        """归一化传给执行器 CLI 的 --model 参数。

        CLI 对模型名的客户端校验策略：
        - claude：客户端白名单校验，只认 opus/sonnet/haiku 档位别名或 claude-* 全名。
          LiteLLM 别名（如 vllm 运行时的 "chat"）会被 unrecognized_model 拦截，
          请求根本不会发到代理——因此 --model 只传档位别名，实际请求名由已注入的
          ANTHROPIC_DEFAULT_SONNET_MODEL（= LiteLLM 别名）在发请求时映射。
        - 自研执行器（execution_mode=self）不经此函数：模型别名直接作为请求体
          model 字段发给 LiteLLM，天然无此问题。
        """
        if not model:
            raise RuntimeError("执行器 CLI 的模型名为空，无法启动。")
        if cli == "claude" and not (
            model.startswith("claude-") or model in ("opus", "sonnet", "haiku")
        ):
            logger.warning(
                f"执行器模型别名 `{model}` 不是 Claude Code 认识的档位名，"
                "已降级为 --model sonnet（实际请求名由 ANTHROPIC_DEFAULT_SONNET_MODEL 映射）"
            )
            return "sonnet"
        return model

    def _build_cli_command(self, cli: str, prompt: str, model: str, allowed_tools) -> List[str]:
        """构造执行器 CLI 的启动命令。

        - claude：`-p <prompt> --output-format stream-json --verbose --model <m>` + 允许的 tools；
          stream-json 逐事件输出，便于解析 assistant 文本与 tool_use。
        """
        model = self._normalize_cli_model(cli, model)
        if cli == "claude":
            cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose", "--model", model]
            for t in (allowed_tools or []):
                cmd.extend(["--allowedTools", t])
            return cmd
        raise RuntimeError(f"不支持的执行器 CLI：{cli}（仅支持 {SHELL_CLIS}）")

    async def _run_shell_stream(self, cli: str, cwd, dev_doc, allowed_tools, cli_provider,
                                override_model=None, edit_files: bool = False,
                                requirement_id: str = None, stage: str = None,
                                codebase_id: str = None):
        """经 LiteLLM 代理启动外部 CLI（claude）执行本阶段。

        把 claude_cli 供应商的 base_url / api_key / model 注入为对应的 *_BASE_URL / *_API_KEY
        环境变量，使 CLI 把请求发到 LiteLLM 代理（而非官方云）；模型名映射、协议翻译
        由 LiteLLM 服务端完成——所有 LLM 调用统一走 LiteLLM。"""
        if cli not in SHELL_CLIS:
            cli = "claude"
        if not (dev_doc or "").strip():
            # 空 prompt 传给 claude -p 只会得到
            # "Input must be provided either through stdin or as a prompt argument
            #  when using --print" 这类对用户毫无指引的报错；在启动 CLI 前快速失败。
            raise RuntimeError(
                "执行器 CLI 的 prompt 为空（dev_doc）：请检查该阶段提示词配置"
                "（multi_doc 阶段须有 phases[].prompt；doc 阶段须有顶层 prompt），"
                "或在「阶段定制」中补充。"
            )
        base = (cli_provider.get("base_url") or "").rstrip("/")
        model = override_model or cli_provider.get("default_model") or ""
        small = cli_provider.get("small_fast_model") or model
        api_key = cli_provider.get("api_key") or "local"
        if not model:
            raise RuntimeError("claude_cli 后端未配置 default_model，无法启动执行器 CLI。")
        if not base:
            raise RuntimeError("claude_cli 后端未配置代理地址（LiteLLM 代理地址）。")

        # B2: 子进程环境仅继承白名单（CLI_ALLOWED_ENV）+ 下方显式注入的 ANTHROPIC_* 变量，
        # 不再全量透传父进程环境——避免密钥 / 内部 host / 外部代理配置泄漏给 CLI 子进程。
        env = _build_cli_env(cli, base, model, small, api_key)

        full = ""
        # F7 取消钩子：子进程 key（执行器路径登记用）；先置 None，避免极端路径下 finally 引用未定义。
        _exec_key = None
        # F4 观测性：执行器对模型名的处理对上层不可见（claude 因客户端仅认档位名，
        # 被迫降级为 sonnet 再靠 ANTHROPIC_DEFAULT_SONNET_MODEL 映射回别名），实际请求的
        # LiteLLM 别名只能翻代理日志反推。这里显式输出「UI 选择 → 实际请求别名」，
        # 让运行面板可见，消除歧义。
        yield {"type": "notice", "text":
               f"\n🤖 执行器 {cli} 模型：UI 选择 `{override_model or cli_provider.get('default_model')}`"
               f" → 实际请求 LiteLLM 别名 `{model}`（经本地代理 127.0.0.1:4000 统一路由）\n"}
        cmd = self._build_cli_command(cli, dev_doc, model, allowed_tools)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

            # F7 取消钩子：把子进程登记进模块级注册表，供「停止」端点查表发 SIGTERM；
            # 仅在 (requirement_id, stage) 齐全时登记，避免污染注册表。
            # 键含 codebase_id：多代码库下各系统可并行运行同一阶段，取消须互不干扰。
            _exec_key = ((requirement_id, stage, codebase_id or "")
                         if requirement_id and stage else None)
            if _exec_key:
                _EXEC_PROCS[_exec_key] = proc
                _EXEC_CANCEL.pop(_exec_key, None)

            # F7: wall-clock 超时看门狗——失控 agent 子进程在超时后强制终止，
            # 避免关页 / 异常后仍在后台无限运行、持续烧 token（执行器路径此前缺失此保护，
            # 与自研路径的 read_timeout 不对称）。超时时长可由 FORGE_EXECUTOR_TIMEOUT
            # （秒，默认 1800）覆盖。
            _exec_timeout = float(os.environ.get("FORGE_EXECUTOR_TIMEOUT") or 1800)
            _timed_out = {"flag": False}

            async def _watchdog():
                try:
                    await asyncio.sleep(_exec_timeout)
                except asyncio.CancelledError:
                    return
                if proc.returncode is None:
                    _timed_out["flag"] = True
                    logger.warning(f"执行器 {cli} 超过 {_exec_timeout:.0f}s，强制终止子进程。")
                    try:
                        # B2: 先 SIGTERM 优雅退出，宽限 KILL_GRACE_SECONDS 后升级 SIGKILL，
                        # 避免子进程忽略 SIGTERM 后仍在后台无限运行、持续烧 token。
                        # ⚠️ 经 common 模块属性读取（而非 import 快照）：常量只有一个真实持有者，
                        # 运行时调整 / 测试缩短宽限才能全局生效。
                        proc.terminate()
                        await asyncio.sleep(common.KILL_GRACE_SECONDS)
                    except asyncio.CancelledError:
                        return
                    if proc.returncode is None:
                        _escalate_kill(proc)

            _wd = asyncio.ensure_future(_watchdog())
            if cli == "claude":
                # Claude：stream-json 逐行 JSON 事件，解析 assistant 文本与 tool_use
                buf = b""
                # 文档类阶段（non-build，edit_files=False）：正文只取最终 result 事件，
                # 丢弃 agentic 模式下的中间轮 text（Claude 的「先验证/调工具/复述」过程），
                # 避免执行过程信息污染产出文档；运行过程仍实时透传给前端做可见性展示。
                # 构建类阶段（build，edit_files=True）：保留逐块累加（中间 text + result 一并进草稿）。
                doc_mode = not edit_files
                final_result = ""      # 最终 result 事件正文（文档类阶段草稿来源）
                streamed_text = ""     # 兜底：若未产生 result 事件，用中间轮 text 拼接为正文
                while True:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        break
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for raw in lines:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            p = json.loads(line)
                        except json.JSONDecodeError:
                            # B1: 解析失败的行（非 JSON，如 CLI 诊断输出混入 stdout）作为过程提示
                            # 透传前端，绝不进草稿正文（notice 事件不计入 buf）。
                            if line:
                                yield _bad_line_event(line)
                            continue
                        for ev in _parse_claude_stream_event(p, doc_mode):
                            if isinstance(ev, str):
                                # 纯字符串 = 草稿正文：doc_mode 下仅 result 文本，build 下含工具/完成标记
                                if doc_mode:
                                    final_result = ev
                                else:
                                    full += ev
                                yield ev
                            else:
                                et = ev.get("type")
                                if et == "thought" and ev.get("src") == "assistant_text" and doc_mode:
                                    # doc_mode 兜底：无 result 事件时用中间轮 assistant 文本拼接正文
                                    streamed_text += ev["text"]
                                yield ev
                # 文档类阶段：正文仅用最终 result（丢弃 agentic 中间轮 text，避免执行过程污染文档）；
                # 若未产生 result 事件，则兜底用中间轮 text 拼接（退化路径，保证仍产出草稿）。
                if doc_mode:
                    full = final_result or streamed_text
                await proc.wait()
                if proc.returncode != 0:
                    err = (await proc.stderr.read()).decode("utf-8", errors="replace")
                    if err.strip():
                        yield f"\n⚠️ Claude Code 警告:\n```\n{err[:500]}\n```\n"
            # F7 取消钩子收尾：若子进程是用户「停止」终止的，抛 ExecutorCancelled，
            # 由 stage_run_manager._run 捕获并标记阶段为 error（提示已取消，可重跑）。
            if _exec_key and _EXEC_CANCEL.get(_exec_key):
                raise ExecutorCancelled(
                    f"执行器 {cli} 已被用户取消（子进程已终止）。可重新运行本阶段。")
        except FileNotFoundError:
            hint = (
                "未找到 `claude` 命令（需安装 Claude Code CLI）。\n"
                "安装：curl -fsSL https://claude.ai/install.sh | bash\n"
                "并确保 claude 在 PATH 中；执行器路径依赖它经 LiteLLM 代理直连本地模型。"
            )
            raise RuntimeError(hint)
        except Exception as e:
            if isinstance(e, ExecutorCancelled):
                raise
            logger.error(f"{cli} 执行失败: {e}", exc_info=True)
            raise RuntimeError(f"{cli} 执行异常: {e}")
        finally:
            _wd.cancel()
            # F7 取消钩子收尾：无论正常 / 异常 / 取消，都从注册表摘除本阶段子进程，避免残留句柄。
            if _exec_key:
                _EXEC_PROCS.pop(_exec_key, None)
                _EXEC_CANCEL.pop(_exec_key, None)
        if _timed_out["flag"]:
            yield (
                f"\n⚠️ 执行器已因超过 {_exec_timeout:.0f}s 超时而被强制终止"
                "（避免无限运行烧 token）。如需更长运行时间，调大环境变量 "
                "FORGE_EXECUTOR_TIMEOUT（秒）后重跑。\n"
            )
        self._last_build_result = full

