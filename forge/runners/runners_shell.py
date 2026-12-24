"""外部 CLI 执行器运行阶段（claude / codebuddy / trae / dsh）。

差异（命令形态 / 环境注入 / 输出解析）全部由 forge/cli_executors.py 的执行器描述符表达，
本模块只负责「起进程、读流、取正文、超时与取消」这套与具体 CLI 无关的骨架。
"""

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time

from pathlib import Path
from typing import (
    Dict,
    List,
    AsyncIterator,
)
from ..stage_constants import SHELL_CLIS
from ..stage_purpose import stage_writes_code
from ..stage_context import StageContextMixin
from ..facts.common import stamp_facts_injection
from ..executor_guard import build_guard_kwargs
from ..executor_login import login_guidance, looks_like_login_error
from ..cli_executors import (
    build_dsh_gateway_patch,
    get_executor,
    is_known_cli,
    native_shell_model,
    uses_gateway,
)
from .cli_parsers import (
    extract_final_text,
    parse_stream_event,
    try_parse_json_line,
)

from . import common
from .watchdog import ExecWatchdog
from .common import (
    DEFAULT_CLI_MAX_OUTPUT_TOKENS,
    ExecutorCancelled,
    _EXEC_CANCEL,
    _EXEC_PROCS,
    _bad_line_event,
    _build_cli_env,
    _escalate_kill,
    _terminate_exec,
    _parse_claude_stream_event,
    _phase_scratch_dir,
    estimate_tokens,
)
from .cli_parsers import is_tool_permission_denial
from .guidance import (
    _DOC_OUTPUT_RULES,
    _PENDING_FORMAT_GUIDE,
    _SHELL_DOC_OUTPUT_RULES,
)
from .phase_graph import PhaseFatalError, run_phase_graph

logger = logging.getLogger(__name__)

# doc 类阶段执行器产出的「伪工具调用标记」检测（2026-11-24 事故防线）：
# 模型把拟执行的探索写成 <Grep>/<Read> 文本标签（而非真实 tool_use 事件）时，
# 产出必是「计划独白」而非交付文档。在 doc 分支收尾处拦截——宁可 run 判失败让
# 用户重跑，也不能把空话落库标 success。只匹配 CLI 工具名形态，正文合法的
# <br/> / HTML 标签不受影响。
_PSEUDO_TOOL_TAG_RE = re.compile(
    r"</?(?:Grep|Glob|Read|Edit|Write|Bash|TaskCreate|TaskUpdate|TodoWrite)\b[^>]*>"
)
# 伪授权求助话术检测（2026-11-26 事故防线）：CLI 非交互 default 权限拒工具时，
# 模型把「请 bypass / 加 allow list」当最终答案吐出（用户实测贴文）。从源头加
# --permission-mode bypassPermissions 后本 shouldn't 再发生，但保留产出侧检测兜底——
# 这类文本只可能是 CLI 授权求助、业务调研报告正文不会写，命中即判产出无效。
_PERMISSION_PLEA_RE = re.compile(
    r"(permission\s+denials?|permissions\.allow|"
    r"re-run\s+with\s+permissions\s+bypassed|codebuddy\s+-p\s+-y|"
    r"dangerously-skip-permissions|permission-mode\s+bypass)",
    re.IGNORECASE,
)


class RunnersShellMixin(StageContextMixin):
    """外部 CLI 执行器运行阶段（多种 CLI，按描述符分派形态）。"""

    async def _build_upstream_design(self, requirement_id: str, stage: dict,
                                     codebase_id: str = None) -> str:
        """构建阶段的上游定稿：按有效管道的前驱倒序取最近一份已确认产出。

        不写死 "design"：design 被停用 / 改序 / 换成自定义阶段时，依然取到
        正确的上游依据，而不是绕开编排硬取某个内置阶段 id。

        **必须剥待确认章节**：这份正文会原样写进工作区的 `CLAUDE.md`「开发任务」段，
        而 build 提示词明写「上游待确认事项已闭环、不再出现在本阶段输入」。不剥的话
        `- [x]` 已闭环项会跟着进去，模型据提示词与正文的冲突重列一遍待确认——
        这正是「确认过了还再问」的直接成因。口径与注入下游的上下文保持一致
        （`confirmed_inputs` 同样走 `_strip_pending`）。
        """
        for up in reversed(list(stage.get("input_doc_types") or [])):
            text = await self.state.get_confirmed_input(requirement_id, up, codebase_id)
            if text:
                return self.strip_pending_section(text)
        return ""

    @staticmethod
    def _build_shell_instruction(stage_prompt: str, sandboxed: bool) -> str:
        """build 阶段下发给执行器的指令：已渲染的阶段提示词 + 固定收尾要求。

        技术方案正文由 build.prompt.md 的 `{inputs.design}` 注入 stage_prompt（shell 渲染前
        已做隔离路径改写），self 模式走同一份模板，因此不再在两处重复拼装技术方案。
        """
        head = (stage_prompt or "").strip()
        tail = (
            "以上即本阶段完整指令；工作区根目录的 CLAUDE.md 含同一份技术方案与代码库目录映射"
            "（可按需查阅）。请严格按照技术方案直接完成代码修改，不要只输出方案或总结。"
        )
        workspace_note = (
            "本工作区通过符号链接映射**隔离副本**（git worktree），修改不会立即影响原检出，"
            "人工确认构建后才会合入原分支。"
            if sandboxed else
            "本工作区通过符号链接映射真实代码库，所有修改会直接写回真实代码库。"
        )
        return (head + "\n\n" if head else "") + tail + workspace_note

    async def _run_shell_stage(self, stage: dict, requirement_id: str,
                               provider: str = None, model: str = None,
                               shell_cli: str = "claude",
                               code_changes: str = "", codebase_id: str = None,
                               fix_feedback: str = "", test_evidence: str = "") -> AsyncIterator[str]:
        """外部 CLI 执行器：借用 Claude Code CLI 的执行能力执行本阶段。

        - kind=claude_code（构建）：构建统一工作区（符号链接聚合真实代码库）+ 注入技能，
          CLI 在工作区内直接改码（edit_files=True）；
        - kind=multi_doc（design/review/test）：按 phases 逐个串行执行，每个子阶段独立一次
          CLI 调用（scratch 空目录、edit_files=False 仅捕获文本产出），后置子阶段经
          {phase.<role>} 引用前置子阶段产出——与自研 _run_multi_doc 同构；
        - 其余 kind（research/plan 等 doc 阶段）：顶层 prompt 单次执行（edit_files=False）。
        LLM 出口按执行器类型分派：claude 经 LiteLLM 代理（ANTHROPIC_BASE_URL）统一路由；
        native 执行器（codebuddy / trae / dsh）按 uses_gateway 决定：走网关时经各自通道
        注入端点/模型，不走网关时完全交给 CLI 自身账号与模型配置（codebuddy 默认 native
        + 免费模型 hy4flash-free）。

        code_changes: 评审（review）阶段采集的 git 变更，透传给各子阶段提示词的
            {code_changes} 占位符（与自研 _run_multi_doc 一致）。
        """
        # 执行器归一化：未知 id 回落默认（claude），其余一律以描述符为准
        ex = get_executor(shell_cli)
        shell_cli = ex.id
        # 构建/写码判定走用途判据（writes_code 优先，kind 兜底），与零产出豁免、
        # 契约回归门禁同口径；不再把「执行器类型」当「是不是构建阶段」。
        is_build = stage_writes_code(stage)

        # 解析执行器后端（provider 须为 claude_cli 类型，经 LiteLLM 代理）
        cli_provider_name, cli_model = await self._effective_llm(
            stage, requirement_id, param_provider=provider, param_model=model)
        try:
            cli_provider = self.llm.get_provider(cli_provider_name)
        except KeyError:
            cli_provider = None
        # 执行器后端解析：看板执行器模式下前端不持久化 provider（仅持久化模型别名），
        # 传入的 provider 往往是自研路径的全局默认（如 ollama，openai 类型）——此时
        # 忽略它，回退到本阶段 sdlc.yaml 配置的 claude_cli 后端。
        # ⚠️ 关键：模型（cli_model）一律尊重显式选择（参数 / 需求覆盖 / 阶段模型别名），
        # 即使后端回退也【不】在此清零——用户显式选的模型别名仍由 LiteLLM 统一路由。
        # 仅当完全未指定模型时，_run_shell_stream 才会用后端 default_model。
        if uses_gateway(ex):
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
        else:
            # native 执行器（codebuddy / trae / dsh）自带账号体系与模型配置，
            # **不经 LiteLLM 代理**：不做 claude_cli 后端解析与回退，provider 仅用于
            # 预算估算与展示；模型留空即用 CLI 自身的默认模型。
            #
            # 这里的模型名有两套**互不通用**的语义，不能混：
            #   ov["shell_model"]   CLI 内建模型 ID（deepseek-v4-pro / custom-local:chat），
            #                       前端「执行器模型」下拉写入，claude-tier 之外的 CLI 才认识；
            #   cli_model           自研 / 代理路径的模型名（LiteLLM 别名 chat、qwen3:14b），
            #                       历史阶段配置里可能是它 —— **绝不能透传给 CLI**，
            #                       codebuddy 会直接以未知模型拒绝，比忽略更糟。
            # 因此回落顺序刻意不含 cli_model：新字段 > executors.yaml > CLI 自身默认。
            cli_provider = None
            _ov = {}
            if requirement_id:
                try:
                    _ov = await self.state.forge_db.get_stage_override(
                        requirement_id, stage.get("id")) or {}
                except Exception:
                    _ov = {}
            cli_model = native_shell_model(_ov, ex)

        # 阶段提示词（与 doc / multi_doc 阶段共用同一套覆盖优先级）
        requirement_content = await self._requirement_content(requirement_id)
        # 注入预算随模型窗口缩放。执行器路径必须按 cli=True 计算：CLI 固有开销不参与
        # 提示词，却真占窗口，不扣就会把仓库素材注入到把窗口撑爆。开销按**执行器描述符**
        # 取（dsh 无工具 schema，6k 而非 Claude 的 17k），否则同一个模型、dsh 拿到的
        # 上下文比自研路径少一大截，产出质量自然偏低。
        repo_budget = self._repo_budget(
            cli_provider_name if cli_provider else provider, cli=True,
            cli_overhead=ex.fixed_overhead_tokens)
        # 代码事实清单：先算再渲染仓库段——清单非空时要关掉后者的「声明行号索引」，
        # 免得同一份可抄行号在提示词里出现两遍（口径见 stage_repo._repo_summary 的 line_index）。
        code_facts = await self.render_code_facts(
            requirement_id, codebase_id=codebase_id, stage_id=stage.get("id") or "",
            stage=stage, repo_budget=repo_budget)
        # 注入水位线：确认门据此判断「这份产出当时有没有真清单可抄」（存量豁免）
        stamp_facts_injection(self, code_facts, codebase_id)
        codebase = await self._codebase_str(
            requirement_id, requirement_content,
            filter_ids=[codebase_id] if codebase_id else None,
            repo_budget_chars=repo_budget, line_index=not code_facts)
        inputs = await self._confirmed_inputs(requirement_id, stage, codebase_id)
        # 需求级事实投影（RQ 校验视图 / 调研测试视图 / 构建变更）：与台账同口径，按需求
        # 直接取定稿产出，不看 input_doc_types——否则依赖没连的需求永远拿不到，模板里的
        # 占位符会原样漏进提示词。取不到时返回写明原因的提示串（不是空串）。
        research_views = await self._research_views(
            requirement_id, codebase_id=codebase_id)
        rq_view = research_views.get("rq_view", "")
        research_test_view = research_views.get("research_test_view", "")
        build_change = research_views.get("build_change", "")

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
            # ---- 构建依据按有效管道的 input_doc_types 取最近一份已确认上游产出 ----
            # 注意口径：需求级 input_doc_types = **显式 needs**（未声明即无上游），不是
            # catalog 的顺序切片——所以在编排面板里没连 design 的需求，这里会取不到并
            # 直接报错，不会悄悄退化成「拿不到也照跑」。
            # 取在渲染之前是因为：下面的上下文清单核对要以它为输入，而「没有已确认设计」
            # 这种硬失败没必要先把提示词渲染一遍。
            design = await self._build_upstream_design(requirement_id, stage, codebase_id)
            if not design:
                raise RuntimeError(
                    "Build 阶段需要已确认的上游设计产出，但未取到。请确认前置阶段已定稿"
                    "（或检查流程编排中是否停用了上游阶段）。")
            # 设计声明要加载的文件 vs 此刻仓库真实状态：漂移只提示、不拦（判据与措辞
            # 全在服务层，见 CodeFactsService.build_context_check）。
            ctx_check = await self.check_build_context_files(
                requirement_id, design_text=design, codebase_id=codebase_id,
                stage_id=stage.get("id") or "", stage=stage)
            if (ctx_check or {}).get("gone"):
                yield {"type": "notice", "text": (
                    f"\n⚠️ 设计《上下文文件引用清单》有 {len(ctx_check['gone'])} 条在当前仓库"
                    "核不到，已随提示词下发核对结果（不阻断构建）\n")}
            binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
            valid = [cb for cb in binds
                     if cb.get("local_path") and Path(cb["local_path"]).exists()]
            if not valid:
                raise RuntimeError(
                    "未找到带可用本地路径的绑定代码库。请先在「代码库绑定」中为当前需求"
                    "添加代码库并填写本地路径（local_path）。"
                )
            # ---- 轻量隔离（git worktree 副本）：执行器只改副本，原检出一行不动 ----
            # 失败降级（非 git / 游离 HEAD / git 不可用）不阻断构建，但要如实告知——
            # 「以为隔离了其实没有」比不隔离更危险。
            # 例外：上一轮副本里还有未合入改动 → 拒绝静默丢弃，也不得降级成直接写真实目录，
            # 必须明确中止并告知先合入/丢弃（见 build_sandbox.PendingSandboxError）。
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
            # 技术方案正文通过 `{inputs.design}` 注入 build 提示词（build.prompt.md 的
            # 「已确认的技术方案」段），不再依赖模型主动去读工作区 CLAUDE.md：CLAUDE.md
            # 自动进上下文只是 claude / codebuddy 系约定，trae / dsh / 灵犀都不认；self 模式
            # 更是没有工作区（2026-12-21 实测 build 因拿不到方案原地打转盲猜）。
            # 在 sandbox 准备之后渲染，是为了让设计文档里的原仓库绝对路径走同一份
            # `_rewrite_workspace_doc` 改写到 `./slug` —— 隔离副本时原路径若留在提示词里，
            # 等于给执行器指了一条绕过副本的路。提示词模板可在 sandbox 准备后渲染：
            # 上面只依赖 design/ctx_check（已算完），与绑定校验无耦合。
            _link_preview = self._workspace_link_mapping(valid_for_build)
            mapped_design = self._rewrite_workspace_doc(
                design, _link_preview,
                self._workspace_path_aliases(valid_for_build, _link_preview))
            render_inputs = dict(inputs or {})
            for _up_key, _up_val in list(render_inputs.items()):
                if _up_val == design:
                    render_inputs[_up_key] = mapped_design
            render_inputs["design"] = mapped_design
            stage_prompt = self._render(
                prompt_tpl,
                requirement_content=requirement_content,
                codebase=codebase, inputs=render_inputs,
                code_changes=code_changes,
                # 构建同样注入台账：改码时不得违反已冻结的跨系统契约
                interaction_ledger=await self.render_interaction_ledger(
                    requirement_id, codebase_id=codebase_id,
                    stage_id=stage.get("id") or ""),
                # 多代码库专项指引：build 提示词里也引用了该占位符，此前漏传会原样漏出
                # `{multi_codebase_guidance}` 字样（_render 对未知占位符保留原文）。
                multi_codebase_guidance=await self._multi_codebase_guidance(
                    requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                # 已核验的代码引用白名单（改码时路径 / 行号以此为准，不再靠记忆）
                code_facts=code_facts,
                # 设计上下文清单的失效核对（无话可说时整段为空，不占提示词预算）
                context_file_check=(ctx_check or {}).get("text") or "",
                # 需求条目校验视图：仅用于自检「改动覆盖了哪些需求点」，模板已写明
                # 「不是实现依据、禁止据此扩展」——注入的是视图而非调研原文，口径见 §1.1
                rq_view=rq_view,
                # 另外两个视图主要给 test 用；这里一并传入，避免自定义提示词引用时漏出字面量
                research_test_view=research_test_view,
                build_change=build_change,
                pending_format_guide=_PENDING_FORMAT_GUIDE,
                test_evidence=test_evidence,
            )
            engineer_config = self.llm.config.get("dev_engineer", {})
            allowed_tools = engineer_config.get("allowed_tools", [])
            workspace_path, link_mapping = self._build_unified_workspace(
                requirement_id, valid_for_build, design, stage_prompt=stage_prompt,
                codebase_id=codebase_id)
            # 把本阶段引用的技能复制到统一工作区的 .claude/skills，使 CLI 像原生技能一样发现并调用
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
                yield f"\n# 🛠️ Build 正在处理代码库: {cb.get('name', cb.get('path'))}\n\n"
            else:
                yield f"\n# 🛠️ Build — 统一 Workspace 模式（聚合 {len(link_mapping)} 个代码库）\n\n"
            # 下发指令 = 已渲染的阶段提示词（含技术方案正文 / 骨架 / 上下文）+ 固定收尾要求。
            # 技术方案已由 `{inputs.design}` 进入 stage_prompt（与 self 模式同一份模板）。
            short_prompt = self._build_shell_instruction(stage_prompt, bool(sandboxed))
            # ⚠️ 内联技能方法论正文：build 路径把技能名塞进提示词、并依赖 .claude/skills
            # 目录注入；此处再内联一份正文，确保 CLI 无论以何种方式消费技能都能拿到方法论。
            # 同样按已渲染提示词的剩余窗口给预算：build 的技能组合最多（5 份），
            # 不设上限时同样会顶破小窗口，表现为「构建一跑就被预检拦下」。
            skills_ctx = await self._stage_skills_context(
                stage, requirement_id,
                budget_chars=self._skills_budget(
                    short_prompt, cli_provider_name if cli_provider else provider,
                    cli=True, cli_overhead=ex.fixed_overhead_tokens))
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
                                                          codebase_id=codebase_id, stage_def=stage):
                    yield chunk
            finally:
                self._cleanup_workspace(workspace_path)
                yield "\n> 🧹 临时工作区已清理\n"
            # ---- 构建结束：检测真实代码库的变更文件（新增 / 修改 / 删除）----
            # git 是磁盘真实状态，不依赖 CLI 事件格式（claude 通用），作为
            # 「构建产出仅列变更文件」的权威来源。非 git 仓库 / git 不可用则跳过
            # （前端回落为展示构建文档）。仅 kind=claude_code 且执行器直接改码时触发。
            cb_key = codebase_id or ""
            # 本次 run 的运行态（见 stage_context.RunState）：并发/重跑各自独立，
            # 读写的永远是「这一次构建」的槽位，不会读到上一轮或另一个需求的结论。
            run = self.ctx.run
            try:
                # 用 valid_for_build：隔离时这里指向副本，git status 才能看到构建改动
                # （原检出没被碰过，对它跑 status 恒为空）。
                run.build_changes[cb_key] = await self._detect_build_changes(valid_for_build)
            except Exception as e:
                logger.warning(f"构建变更文件检测失败（非致命，前端回落展示文档）: {e}")
                run.build_changes[cb_key] = {"checked": False, "added": [], "modified": [], "deleted": [], "per_repo": []}
            # ---- 构建结束后自动验证「本地构建/编译通过」：在真实代码库目录执行探测到的构建命令 ----
            # 作为「构建阶段验收标准」的客观证据，喂给运行后反思；失败仅标记违规、不阻断确认。
            # C2 隔离：验证结果按系统槽位写入（不再用实例单例，避免多系统并行 build 交叉覆盖）。
            yield {"type": "notice", "text": "\n🔧 正在对各绑定代码库执行本地构建/编译验证（配置的 verify 命令优先，否则自动探测）…\n"}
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
                    "内置阶段请检查 config/sdlc.yaml 的 phases 声明与 config/stage_content 文件；"
                    "自定义阶段请在流程编排面板补齐子阶段（每个子阶段需有 role 与提示词）。"
                )
            # 过程性提示改为 notice 事件：仅前端展示、不计入草稿正文（避免执行过程污染产出文档）
            yield {"type": "notice", "text":
                   f"🐚 执行器执行（{shell_cli}）· 仅捕获最终文本产出（不改动任何文件），"
                   "运行过程流不计入最终文档\n"}
            acceptance = await self._effective_acceptance(stage, requirement_id)
            # 技能正文不再在调度前一次性拼装：各子阶段提示词体量不同，预算须按**本子阶段
            # 已渲染提示词**实测反算，故下沉到 execute 内（读本地 SKILL.md，成本可忽略）。
            realized = await self._realized_implementation(
                requirement_id, codebase_id=codebase_id)
            # 重跑时把此前多轮确认过的决策带进上下文（模型据此直接采用、不再重新列为待确认）
            prior_confirmed = await self.get_own_confirmed_items(requirement_id, stage["id"], codebase_id)
            # 上游阶段已确认决策：下游 / 后续阶段直接采用、严禁再次列为待确认
            up_confirmed = await self.get_upstream_confirmed_items(requirement_id, stage["id"], codebase_id)
            accept_block = (
                "\n\n# 验收标准（产出须满足，供人工确认）\n"
                + "\n".join(f"- {c}" for c in acceptance)
                + "\n\n" + _DOC_OUTPUT_RULES
                + "\n\n请直接输出完整 Markdown 文档。"
            )

            async def execute(node: dict, ctx: Dict[str, str], emit) -> str:
                """单个子阶段的执行体：组装提示词 → 起一次 CLI → 正文经 emit 回传调度器。

                `ctx` 是依赖子阶段已完成的正文（供 `{phase.<role>}` 渲染），由调度器按
                needs 图提供；默认依赖全部前置子阶段，与改造前的串行累积语义一致。
                """
                role = node["role"]
                label = node["label"]
                prompt_tpl, prompt_src = await self._prompt_tpl(stage, role, requirement_id)
                # 自定义覆盖若缺系统注入占位符，自动补回（否则多代码库指引 / 已实现注入会静默丢失）
                prompt_tpl = self._patch_missing_placeholders(stage, role, prompt_tpl)
                emit({"type": "notice", "text":
                      f"\n📝 子阶段「{label}」提示词生效来源：{self._prompt_source_label(prompt_src)}"
                      "（修改提示词后重跑即生效；若此处非你期望的来源，请检查「阶段定制」是否覆盖）\n"
                      + self._prompt_health_notice(stage, role)})
                prompt = self._render(
                    prompt_tpl,
                    requirement_content=requirement_content,
                    codebase=codebase, inputs=inputs,
                    code_changes=code_changes,
                    phase=ctx,
                    realized=realized,
                    # 执行器 multi_doc（design/review/test）：同样注入台账投影
                    interaction_ledger=await self.render_interaction_ledger(
                        requirement_id, codebase_id=codebase_id,
                        stage_id=stage.get("id") or ""),
                    # design 子阶段提示词引用了 {multi_codebase_guidance}，此前漏传会原样漏出占位符
                    multi_codebase_guidance=await self._multi_codebase_guidance(
                        requirement_id, filter_ids=[codebase_id] if codebase_id else None),
                    # 执行器 multi_doc（design/review/test）同样只给已核验的可引用清单
                    code_facts=code_facts,
                    # 需求级投影：test 子阶段要的是「需求锚点 + 实际变更 + 调研缺口」，
                    # 与 build 共用同一份渲染值（改一次服务、两条执行路径同步生效）
                    rq_view=rq_view,
                    research_test_view=research_test_view,
                    build_change=build_change,
                    pending_format_guide=_PENDING_FORMAT_GUIDE,
                    test_evidence=test_evidence,
                )
                # 注入本阶段引用的技能方法论（SKILL.md 正文），与自研 _run_multi_doc 一致。
                # 预算按本子阶段已渲染提示词（含随后拼接的验收块）实测反算，小窗口下自动收敛。
                skills_ctx = await self._stage_skills_context(
                    stage, requirement_id,
                    budget_chars=self._skills_budget(
                        prompt + accept_block,
                        cli_provider_name if cli_provider else provider, cli=True,
                        cli_overhead=ex.fixed_overhead_tokens))
                if skills_ctx:
                    prompt += "\n\n" + skills_ctx
                # 注入「本阶段历史已确认事项」：重跑时把此前多轮确认过的决策带进上下文
                if prior_confirmed:
                    prompt += self._format_confirmed_reference(prior_confirmed)
                # 注入「上游阶段已确认决策」：下游 / 后续阶段直接采用、严禁再次列为待确认
                if up_confirmed:
                    prompt += self._format_upstream_confirmed_reference(up_confirmed)
                prompt += accept_block
                if not prompt.strip():
                    # 提示词为空属配置级错误：不能被当成「该子阶段未完成」静默继续，
                    # 否则并发时会低调产出一份缺章草稿，问题被掩盖。
                    raise PhaseFatalError(
                        f"子阶段 `{label}` 的提示词为空：请在阶段定义的 "
                        f"phases[{role}].prompt 或「阶段定制」中补充后再以执行器模式运行。"
                    )
                # C3: 每个子阶段分配独立 scratch 目录（带 stage/role/codebase 维度，
                # 可追溯到具体阶段·子阶段），并行执行时互不交叉污染工作区。
                scratch = _phase_scratch_dir(stage.get("id"), role, codebase_id)
                text = ""
                try:
                    async for chunk in self._run_shell_stream(
                            shell_cli, scratch, prompt, [], cli_provider, cli_model,
                            edit_files=False,
                            requirement_id=requirement_id, stage=stage.get("id"),
                            codebase_id=codebase_id, stage_def=stage):
                        if isinstance(chunk, dict):
                            # thought/notice 等事件：仅前端展示，不计入本子阶段正文
                            emit(chunk)
                        else:
                            text += chunk
                            emit(chunk)
                finally:
                    try:
                        shutil.rmtree(scratch)
                    except Exception:
                        pass
                return text

            # 依赖图调度：默认串行（与改造前一致），声明 needs: [] 的子阶段才会并发。
            # 正文按声明顺序落稿（执行器路径用裸字符串，故 header 也给字符串），
            # 过程事件即时交错，由 run_phase_graph 保证。
            async for ev in run_phase_graph(
                    stage, phases, execute,
                    # 喂给下游子阶段的上下文用「已确认决策」块，避免重复确认
                    postprocess=self.strip_pending_section,
                    header_format=lambda label: f"\n## {label}\n"):
                yield ev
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
            ledger_text = await self.render_interaction_ledger(
                requirement_id, codebase_id=codebase_id,
                stage_id=stage.get("id") or "")
            realized_text = await self._realized_implementation(
                requirement_id, codebase_id=codebase_id)
            guidance_text = await self._multi_codebase_guidance(
                requirement_id, filter_ids=[codebase_id] if codebase_id else None)
            stage_prompt = self._render(
                prompt_tpl,
                requirement_content=requirement_content,
                codebase=codebase, inputs=inputs,
                code_changes=code_changes,
                # 执行器 doc 阶段（research/plan 等）同样注入台账投影
                interaction_ledger=ledger_text,
                # research 引用 {realized}、research/plan 引用 {multi_codebase_guidance}：
                # 此前该分支均未传，占位符会原样漏进交付文档（_render 保留未知占位符原文）。
                realized=realized_text,
                multi_codebase_guidance=guidance_text,
                code_facts=code_facts,
                # 需求级投影（同 build / multi_doc）：自定义阶段提示词引用时也能拿到
                rq_view=rq_view,
                research_test_view=research_test_view,
                build_change=build_change,
                pending_format_guide=_PENDING_FORMAT_GUIDE,
                test_evidence=test_evidence,
            )
            # 执行器 doc 阶段同样注入关联技能方法论与可用技能清单（与 build / multi_doc 路径一致：
            # research/plan 在提示词中「披露」关联技能，模型才能按需调用其方法论；此前仅自研 / build /
            # multi_doc 注入，执行器 doc 分支遗漏，导致该阶段即使关联了 skill 也拿不到方法论正文）。
            # doc 阶段不改码、无 .claude/skills 工作区，故只把方法论正文内联进提示词。
            # 预算按**已渲染提示词**实测反算：技能正文此前无上限（research 内联 12,980 字符），
            # 小窗口下会与 CLI 17k 固有开销一起把预算挤穿。
            skills_ctx = await self._stage_skills_context(
                stage, requirement_id,
                budget_chars=self._skills_budget(
                    stage_prompt + _DOC_OUTPUT_RULES,
                    cli_provider_name if cli_provider else provider, cli=True,
                    cli_overhead=ex.fixed_overhead_tokens))
            if skills_ctx:
                stage_prompt += "\n\n" + skills_ctx
            skill_names = await self._effective_skills(stage, requirement_id)
            if skill_names:
                stage_prompt += (
                    "\n\n本阶段已关联技能（方法论正文见上方内联内容）："
                    + "、".join(skill_names)
                    + "。请在执行调研时按需调用其方法论。"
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
            # ---- 只读探索模式（2026-11-24）----
            # 旧行为：空 scratch 目录 + 不传工具 + 「本阶段没有给你工具」文案——三者互相矛盾
            # （CLI 系统提示带工具 schema，模型只能把拟执行的探索写成伪工具标签、产出空话），
            # 且绑定代码库根本不在工作区，模型没代码可读，research 必然臆造。
            # 新行为：绑定代码库 symlink 进只读工作区 + readonly_tools 只读集 + 允许真实探索
            # 的规则块；无可挂载库时回落旧行为（文案保持自洽）。
            try:
                binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
            except Exception:
                binds = []
            if codebase_id:
                binds = [cb for cb in binds if cb.get("id") == codebase_id] or binds
            ro_workspace, mounted = self._prepare_readonly_workspace(
                requirement_id, binds, codebase_id)
            if ro_workspace and mounted and ex.readonly_tools:
                # 提示词注入「挂载事实 + 目录名」，规则块换成允许只读探索的版本
                stage_prompt += (
                    "\n\n# 绑定代码库已挂载（只读）\n"
                    "当前工作区下已挂载绑定代码库（以代码库名为目录名）："
                    + "、".join(f"`./{n}/`" for n in mounted)
                    + "\n请直接用 Read / Grep / Glob 探索这些目录里的真实代码来落实每一处"
                    "引用（路径、类名、方法签名、行号），不要凭记忆或语义猜测。\n"
                )
                stage_prompt += "\n\n" + _SHELL_DOC_OUTPUT_RULES
                allowed_tools = list(ex.readonly_tools)
                work_dir = ro_workspace
            else:
                stage_prompt += "\n\n" + _DOC_OUTPUT_RULES
                allowed_tools = []
                work_dir = tempfile.mkdtemp(prefix="forge_shell_")
            # F1 闭环：修复性重跑时注入上一轮未达标项 + 上一轮产出（CLI 在既有稿上修订）
            if fix_feedback:
                stage_prompt += "\n\n" + fix_feedback
            # 可观测性：提示词体量分段。超窗预检只报总数，看不出是哪一块撑爆的，
            # 故把模板 / 需求 / 多库指引 / 台账 / 已实现 / 技能逐项记进日志，便于定位压缩点。
            logger.debug(
                "[diag] %s 提示词分段: 总 %d 字符 ≈ %d tokens ｜ 模板 %d / 需求 %d / "
                "多库指引 %d / 台账 %d / 已实现 %d / 技能 %d / 输出规范 %d ｜ 只读探索=%s",
                stage["id"], len(stage_prompt), estimate_tokens(stage_prompt),
                len(prompt_tpl), len(requirement_content or ""),
                len(guidance_text), len(ledger_text), len(realized_text),
                len(skills_ctx), len(_SHELL_DOC_OUTPUT_RULES if allowed_tools else _DOC_OUTPUT_RULES),
                bool(allowed_tools))
            if not stage_prompt.strip():
                # 快速失败：空 prompt 传给 claude -p 只会得到
                # "Input must be provided either through stdin or as a prompt argument"，
                # 对用户毫无指引；这里直接给出可操作的错误。
                raise RuntimeError(
                    f"阶段 `{stage['id']}` 的提示词为空：请在 config/sdlc.yaml 的 prompt "
                    "或「阶段定制」中补充后再以执行器模式运行。"
                )
            # 过程性提示改为 notice 事件：仅前端展示、不计入草稿正文（避免执行过程污染产出文档）
            yield {"type": "notice", "text":
                   f"🐚 执行器执行（{shell_cli}）· "
                   + ("只读探索模式：绑定代码库已挂载工作区（Read/Grep/Glob 可用），仅捕获最终文本产出\n"
                      if allowed_tools else
                      "仅捕获最终文本产出（不改动任何文件），运行过程流不计入最终文档\n")}
            # 伪工具标签防线：模型若仍输出 <Grep>/<Read> 类文本标签（而非真实 tool_use），
            # 产出必是「计划独白」——run 判失败让用户重跑，绝不把空话落库标 success。
            buf: List[str] = []
            try:
                async for chunk in self._run_shell_stream(shell_cli, work_dir, stage_prompt,
                                                          allowed_tools, cli_provider, cli_model, edit_files=False,
                                                          requirement_id=requirement_id, stage=stage.get("id"),
                                                          codebase_id=codebase_id, stage_def=stage):
                    if isinstance(chunk, str):
                        buf.append(chunk)
                    yield chunk
                _out = "".join(buf)
                if _PSEUDO_TOOL_TAG_RE.search(_out):
                    raise RuntimeError(
                        "执行器产出包含未执行的伪工具调用标记（<Grep>/<Read> 等）：模型没有真正"
                        "探索代码库，本轮产出已判无效。"
                        + ("只读工作区与工具已就绪仍出现该形态，请检查模型能力或重跑；"
                           if allowed_tools else
                           "绑定代码库未挂载（无可用的本地路径），只能依赖提示词内注入的摘要，"
                           "请确认绑定代码库的 local_path 后重跑；")
                        + "可重跑本阶段。")
                if _PERMISSION_PLEA_RE.search(_out):
                    raise RuntimeError(
                        "执行器产出是「请求工具授权」的说明而非调研文档：CLI 拒绝了工具调用，"
                        "模型把授权求助当最终答案输出，本轮产出已判无效。"
                        "只读探索模式应以 --permission-mode bypassPermissions 免确认运行；"
                        "若仍出现，请确认执行器支持该参数或改用支持只读工具集的执行器后重跑。")
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)

    @staticmethod
    def _normalize_cli_model(cli: str, model: str) -> str:
        """归一化传给执行器 CLI 的 --model 参数。

        CLI 对模型名的客户端校验策略完全不同，按描述符的 `model_style` 分派：

        - `claude-tier`（claude）：客户端白名单校验，只认 opus/sonnet/haiku 档位别名或
          claude-* 全名。LiteLLM 别名（如 vllm 运行时的 "chat"）会被 unrecognized_model
          拦截，请求根本不会发到代理——因此 --model 只传档位别名，实际请求名由已注入的
          ANTHROPIC_DEFAULT_SONNET_MODEL（= LiteLLM 别名）在发请求时映射。
        - `raw`（codebuddy / trae / dsh）：没有客户端白名单，模型 ID 原样传。
          空字符串表示「用 CLI 自身的默认模型」，此时不追加 --model。
        """
        if not is_known_cli(cli):
            # 未登记的执行器：不做任何模型名改写（保持改造前「原样透传」的行为，
            # 也不在这里拦截——拦截交给 _build_cli_command，避免两处报错口径不一）
            return model or ""
        ex = get_executor(cli)
        if ex.model_style != "claude-tier":
            return (model or "").strip()
        if not model:
            raise RuntimeError("执行器 CLI 的模型名为空，无法启动。")
        if not (model.startswith("claude-") or model in ("opus", "sonnet", "haiku")):
            logger.warning(
                f"执行器模型别名 `{model}` 不是 Claude Code 认识的档位名，"
                "已降级为 --model sonnet（实际请求名由 ANTHROPIC_DEFAULT_SONNET_MODEL 映射）"
            )
            return "sonnet"
        return model

    def _build_cli_command(self, cli: str, prompt: str, model: str, allowed_tools,
                           edit_files: bool = False,
                           disable_tools: bool = False,
                           final_file: str = None,
                           gateway_ctx: dict = None,
                           permission_mode: str = None) -> List[str]:
        """构造执行器 CLI 的启动命令（差异全部由执行器描述符表达）。

        各 CLI 的非交互形态并不统一：claude / codebuddy 用 `-p PROMPT`，
        trae 是独立子命令 `exec` 且提示词为位置参数，dsh 是 `--profile headless PROMPT`。
        把提示词放错位置会被 CLI 当成交互式启动、卡住不返回——这是适配层存在的首要原因。

        `gateway_ctx` 由 _run_shell_stream 在网关模式构造（base/model/key 环境变量名/patch 路径），
        交给描述符的 build_argv 按 gateway_inject 形态注入。
        """
        if not is_known_cli(cli):
            raise RuntimeError(f"不支持的执行器 CLI：{cli}（仅支持 {SHELL_CLIS}）")
        ex = get_executor(cli)
        exe = ex.command_name()
        model = self._normalize_cli_model(cli, model)
        argv = ex.build_argv(exe, prompt, model=model or None,
                             allowed_tools=allowed_tools, edit_files=edit_files,
                             disable_tools=disable_tools,
                             final_file=final_file, gateway_ctx=gateway_ctx,
                             permission_mode=permission_mode)
        extra = ex.configured_extra_args()
        if extra:
            # config/executors.yaml 的追加参数：位置参数型执行器必须插在提示词之前，
            # 否则提示词会被当成追加参数的取值。
            if ex.prompt_style == "positional":
                idx = len(argv) - 1
            elif "--model" in argv:
                idx = argv.index("--model")
            else:
                idx = len(argv)
            argv[idx:idx] = list(extra)
        return argv

    async def _run_shell_stream(self, cli: str, cwd, dev_doc, allowed_tools, cli_provider,
                                override_model=None, edit_files: bool = False,
                                requirement_id: str = None, stage: str = None,
                                codebase_id: str = None, stage_def: dict = None):
        # stage_def：完整阶段定义 dict（`stage` 参数只传 id 字符串，两者并存）。
        # 阶段级超时覆盖（exec_timeout / idle_timeout）从它读取；缺省 {} 回落 env/默认。
        """启动外部 CLI 执行器执行本阶段。

        按执行器描述符决定「怎么起、怎么注环境、怎么取正文」：

        - `env_kind=anthropic`（claude）：把 claude_cli 供应商的 base_url / api_key / model
          注入为 ANTHROPIC_*，请求发到 LiteLLM 代理，模型名映射与协议翻译由代理完成；
        - `env_kind=native`（codebuddy / trae / dsh）：按 uses_gateway 决定——trae / dsh
          默认走网关（端点/模型经各自通道注入）；codebuddy 默认 native（免费模型
          hy4flash-free，完全交给 CLI 自身配置），仅显式 use_gateway: true 才走网关；
        - `output_mode`：`stream-json` 逐行解析事件（含思考 thought）/ `text` 逐行累积
          stdout / `last-message-file` 结束后从落盘文件取最终正文（stdout 仅作过程展示）。
        """
        ex = get_executor(cli)
        cli = ex.id
        cli_provider = cli_provider or {}
        if not (dev_doc or "").strip():
            # 空 prompt 传给 `-p` 只会得到
            # "Input must be provided either through stdin or as a prompt argument
            #  when using --print" 这类对用户毫无指引的报错；在启动 CLI 前快速失败。
            raise RuntimeError(
                "执行器 CLI 的 prompt 为空（dev_doc）：请检查该阶段提示词配置"
                "（multi_doc 阶段须有 phases[].prompt；doc 阶段须有顶层 prompt），"
                "或在「阶段定制」中补充。"
            )
        base = (cli_provider.get("base_url") or "").rstrip("/")
        if uses_gateway(ex):
            model = override_model or cli_provider.get("default_model") or ""
            small = cli_provider.get("small_fast_model") or model
        else:
            # 未开启网关的 native 执行器：模型只认它自己的命名空间（CLI 内建模型 ID）。
            # `override_model` 在上游已按「需求覆盖 shell_model > executors.yaml」算好，
            # 这里再兜一次描述符默认值，兼容直接调用本方法的路径（如采纳修复）。
            # 注意它**不是** forge 的 LiteLLM 别名——别名在 native 分支上游就被丢弃了。
            model = (str(override_model or "").strip() or ex.default_model)
            small = model
        api_key = cli_provider.get("api_key") or "local"
        # 未走代理的执行器不要求后端：模型留空即「用 CLI 自身默认模型」，不传 --model。
        if uses_gateway(ex):
            if not model:
                raise RuntimeError("claude_cli 后端未配置 default_model，无法启动执行器 CLI。")
            if not base:
                raise RuntimeError("claude_cli 后端未配置代理地址（LiteLLM 代理地址）。")

        # 上下文预算预检（执行器路径此前完全缺失，是 research「跑完却答非所问」的根因）：
        # 自研路径有 provider.context_limit 拦截（见 llm_client），执行器路径只检查 prompt
        # 非空、对体量毫无概念。CLI 会把「工具 schema + system + 整个提示词」一次性送进
        # 模型，超出 Ollama num_ctx 后服务端静默截断——任务描述位于消息末尾，首当其冲被整段
        # 丢弃，模型只看到 system，于是复述工具清单、反问用户要做什么；这段反问还会被当作
        # result 正文落库、污染草稿。故在启动子进程前按预算快速失败，并给出可操作建议。
        # 未配置 context_limit 的后端（云厂商窗口大 / native CLI 未知窗口）不启用该预检。
        ctx_limit = cli_provider.get("context_limit")
        max_output = int(cli_provider.get("max_output_tokens")
                         or DEFAULT_CLI_MAX_OUTPUT_TOKENS)
        overhead = ex.fixed_overhead_tokens
        est_prompt = estimate_tokens(dev_doc)
        est_total = overhead + est_prompt + max_output
        if ctx_limit:
            if est_total > int(ctx_limit):
                raise RuntimeError(
                    f"执行器上下文预算超限，已阻止运行（避免截断后跑偏 + 长时间挂起）。\n"
                    f"   预算 ≈ {est_total:,} tokens = CLI 固有开销 "
                    f"{overhead:,}（工具 schema + system）"
                    f" + 本阶段提示词 {est_prompt:,} + 输出上限 {max_output:,}，"
                    f"超过 {cli_provider.get('label', '执行器后端')} 的窗口 {int(ctx_limit):,}。\n"
                    f"   可选处理：\n"
                    f"   ① 该阶段改用「自研」执行模式——纯文档阶段用不到 CLI 的工具能力，"
                    f"自研路径没有那 {overhead // 1000} 千 tokens 的固定开销，且同样有超限预检；\n"
                    f"   ② 换用大上下文的云 / 网关模型，或在 providers.yaml 的 claude_litellm "
                    f"上调大 context_limit；\n"
                    f"   ③ 精简本阶段提示词、减少关联技能（当前提示词已占 {est_prompt:,} tokens）；\n"
                    f"   ④ 如确需强行尝试，可调小 claude_litellm.max_output_tokens "
                    f"腾出空间（产出会被压短，质量无保证）。"
                )

        # B2: 子进程环境仅继承白名单（CLI_ALLOWED_ENV）+ 按执行器类型注入的变量，
        # 不再全量透传父进程环境——避免密钥 / 内部 host / 外部代理配置泄漏给 CLI 子进程。
        norm_model = self._normalize_cli_model(cli, model)
        env = _build_cli_env(cli, base, model, small, api_key, norm_model, max_output)

        full = ""
        # F7 取消钩子：子进程 key（执行器路径登记用）；先置 None，避免极端路径下 finally 引用未定义。
        _exec_key = None
        # F4 观测性：执行器对模型名的处理对上层不可见（claude 因客户端仅认档位名，
        # 被迫降级为 sonnet 再靠 ANTHROPIC_DEFAULT_SONNET_MODEL 映射回别名），实际请求的
        # LiteLLM 别名只能翻代理日志反推。这里显式输出「UI 选择 → 实际请求」，消除歧义。
        if uses_gateway(ex):
            # claude 的客户端只认档位名，实际别名靠 ANTHROPIC_DEFAULT_*_MODEL 映射；
            # codebuddy 等 raw 风格的 CLI 直接把别名发过去即可 —— 文案随之分叉。
            mapped = ex.model_style == "claude-tier"
            yield {"type": "notice", "text":
                   f"\n🤖 执行器 {cli} 模型："
                   + (f"UI 选择 `{override_model or cli_provider.get('default_model')}`"
                      f" → 实际请求 LiteLLM 别名 `{model}`" if mapped
                      else f"`{model}`")
                   + f"（经本地代理 {base or 'LiteLLM 代理'} 统一路由）\n"
                   f"📐 上下文预算：CLI 固有 {overhead:,} + 提示词 {est_prompt:,}"
                   f" + 输出上限 {max_output:,} ≈ {est_total:,} tokens"
                   + (f"（窗口 {int(ctx_limit):,}）\n" if ctx_limit
                      else "（未配置窗口上限，不做拦截）\n")}
        else:
            yield {"type": "notice", "text":
                   f"\n🤖 执行器 {ex.label}：模型 `{model or '（CLI 自身默认）'}`，"
                   f"鉴权与模型路由由 CLI 自身配置（不经 LiteLLM 代理）\n"
                   f"📐 提示词体量 ≈ {est_prompt:,} tokens"
                   f"{'（未配置窗口上限，不做拦截）' if not ctx_limit else f'，窗口 {int(ctx_limit):,}'}\n"}

        # 未安装快速失败：与其让 create_subprocess_exec 抛裸 FileNotFoundError
        # （用户只看到 "No such file or directory: '<bin>'"），不如在此给出安装与配置路径。
        if not ex.is_installed():
            raise RuntimeError(
                f"未找到执行器 {ex.label}（尝试过：{' / '.join(ex.bins)}）。\n"
                f"   安装：{ex.install_hint}\n"
                f"   若已装在非 PATH 位置：设置环境变量 {ex.env_bin_var()}，"
                f"或在 config/executors.yaml 写 overrides.{ex.id}.bin"
            )
        # last-message-file 型执行器（若有）需要把「智能体最后一条消息」落盘再读，
        # 因为它的 stdout 是过程流、事件格式未公开承诺稳定。当前四个执行器均已不用此模式。
        final_file = None
        if ex.output_mode == "last-message-file":
            fd, final_file = tempfile.mkstemp(prefix="forge_cli_final_", suffix=".md")
            os.close(fd)
        # 模型若已通过环境变量 / -c 参数 / patch 下发，就**不要**再传 --model：
        # 这类 CLI 的 --model 带内建模型名白名单校验（`--help` 里那句 "Currently
        # supported: (...)"），喂一个 LiteLLM 别名会被客户端直接拒绝，请求根本发不到
        # 代理；而网关通道不做该校验，别名由代理侧解析。
        argv_model = model
        gw_ctx: dict = {}
        patch_file = None
        if uses_gateway(ex):
            if ex.gateway_env.get("model") or ex.gateway_inject in (
                    "config-args", "profile-patch"):
                argv_model = ""
            if ex.gateway_inject in ("config-args", "profile-patch"):
                key_var = ex.gateway_env.get("api_key") or ""
                gw_ctx = {"base": base, "model": model, "api_key_var": key_var}
                if ex.gateway_inject == "profile-patch":
                    # dsh：把指向 LiteLLM 的 provider patch 写到临时文件，--patch 注入。
                    # 真实密钥不落盘（patch 里只有 apiKeyEnv 变量名），退出即删。
                    fd, patch_file = tempfile.mkstemp(
                        prefix="forge_dsh_gateway_", suffix=".yml")
                    with os.fdopen(fd, "w", encoding="utf-8") as pf:
                        pf.write(build_dsh_gateway_patch(base, model, key_var))
                    gw_ctx["patch_path"] = patch_file
        # 权限模式分两类，都只为解决「非交互 -p 下 default 模式一律拒工具」：
        #   · 只读探索（doc 阶段 + 只读白名单，非 build）：用 readonly_permission_mode；
        #   · build（edit_files=True，执行器直接改码）：用 build_permission_mode——2026-12-18
        #     实测不传时 Edit / Write / Bash 全被 CLI 以「权限被拒」挡回，构建 0 文件落地。
        #     工具范围仍由 --allowedTools（dev_engineer.allowed_tools）约束。
        _readonly_mode = (allowed_tools and not edit_files) or None
        if edit_files:
            perm_mode = ex.build_permission_mode
        else:
            perm_mode = ex.readonly_permission_mode if _readonly_mode else None
        cmd = self._build_cli_command(cli, dev_doc, argv_model, allowed_tools,
                                      edit_files=edit_files,
                                      # 文档阶段只读，CLI 不得写文件——但**显式传入只读集**
                                      # （readonly_tools，2026-11-24 只读探索模式）时不全禁：
                                      # `--tools ""` 与 `--allowedTools Read,...` 同时出现时
                                      # 禁用语义会覆盖授权，模型被迫把探索写成伪工具标签。
                                      disable_tools=not edit_files and not allowed_tools,
                                      final_file=final_file,
                                      gateway_ctx=gw_ctx or None,
                                      permission_mode=perm_mode)
        _guard_profile = None  # Seatbelt 策略临时文件路径；未启用沙箱时为 None
        # 看门狗在子进程起来之后才创建；提前占位，供 finally / 收尾段安全引用
        _wd = None
        _wd_state = None
        try:
            # stdin 必须显式置 DEVNULL：不传时子进程继承后端进程的 stdin， traecli
            # （Codex 系）检测到「有 stdin 但不是 tty」就打印
            # "Reading additional input from stdin..." 并等待输入，while 后端永远不发
            # 数据 → 表现为卡住 + 误导性提示。四个执行器的 prompt 都走参数/位置参数，
            # 没有任何一个依赖 stdin 传任务，置 DEVNULL 对它们全部安全。
            # 阶段 0 · 执行沙箱：资源限额（RLIMIT_*）+ 可选 macOS Seatbelt 沙箱。
            # 降级不阻断——任何不可用都回退到「无限额 / 无沙箱」直跑，防护是增强项。
            _guard = build_guard_kwargs(cmd, cwd)
            _guard_profile = _guard.get("_guard_profile_path")
            proc = await asyncio.create_subprocess_exec(
                *_guard["argv"], cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                # 自成会话首进程（pgid == pid）：CLI 会 fork 出 bash/git/node 干活，
                # 不独立成组的话「停止 / 超时」只能杀到直接子进程，孙进程继续写工作区、
                # 继续烧 token。与 start_new_session 配套的整组信号见 common._signal_exec_group。
                start_new_session=True,
                preexec_fn=_guard["preexec_fn"])

            # F7 取消钩子：把子进程登记进模块级注册表，供「停止」端点查表发 SIGTERM；
            # 仅在 (requirement_id, stage) 齐全时登记，避免污染注册表。
            # 键含 codebase_id：多代码库下各系统可并行运行同一阶段，取消须互不干扰。
            _exec_key = ((requirement_id, stage, codebase_id or "")
                         if requirement_id and stage else None)
            if _exec_key:
                _EXEC_PROCS[_exec_key] = proc
                _EXEC_CANCEL.pop(_exec_key, None)

            # F7: 看门狗——两条独立判据，缺一不可：
            #
            # ① wall-clock（`FORGE_EXECUTOR_TIMEOUT`，默认 1800s）：失控 agent 子进程在总时长
            #    上限后强制终止，避免关页 / 异常后仍在后台无限运行、持续烧 token。
            # ② 静默（`FORGE_EXECUTOR_IDLE_TIMEOUT`，默认 600s）：**无 stdout 输出**超过阈值即终止。
            #    这是与总时长不同的失效形态，也是本路径相对自研路径的既有缺口：自研走 httpx，
            #    read timeout 天然是「两次读到数据的最长间隔」；执行器走子进程直读，此前只有
            #    总时长兜底，于是「卡住但没死」（等 stdin / 等网络 / 工具调用无返回）要空等满
            #    1800s，期间持续计费且没有任何可读诊断。默认值取 600s 而非自研的 180s：执行器
            #    内部还可能串工具调用与长思考，阈值过紧会把正常长尾误杀。
            #
            # 两种终止都只做「SIGTERM → 宽限 → SIGKILL」，并把原因留在看门狗实例上，由收尾段
            # 转成 fatal 事件（reason=timeout，reason_detail 说明是静默还是总时长）——
            # 否则正文非空时会被上层当成功保存，重演「假成功」。
            # 超时三层覆盖（与 pending_scope 等声明式开关同构）：阶段定义 exec_timeout /
            # idle_timeout > 环境变量 > 默认。build 挂 5 个技能、要装依赖 + 编译，是最长
            # 的阶段，全局 1800s 对它偏紧；而把全局值调大又会让失控的轻量阶段空等。
            def _stage_or_env_timeout(stage_def: dict, key: str, env_key: str, default: float) -> float:
                raw = stage_def.get(key)
                try:
                    v = float(raw) if raw is not None and str(raw).strip() != "" else None
                except (TypeError, ValueError):
                    v = None
                if v is None:
                    try:
                        v = float(os.environ.get(env_key) or default)
                    except (TypeError, ValueError):
                        v = default
                return max(0.001, v)

            _exec_timeout = _stage_or_env_timeout(stage_def or {}, "exec_timeout", "FORGE_EXECUTOR_TIMEOUT", 1800)
            _idle_timeout = _stage_or_env_timeout(stage_def or {}, "idle_timeout", "FORGE_EXECUTOR_IDLE_TIMEOUT", 600)

            async def _on_watchdog_stop(why: str):
                logger.warning(
                    f"执行器 {cli} 被看门狗终止：{why}（"
                    + (f"总时长 {_exec_timeout:.0f}s" if why == "timeout"
                       else f"{_idle_timeout:.0f}s 无任何输出") + "）")
                try:
                    # B2: 先 SIGTERM 优雅退出，宽限 KILL_GRACE_SECONDS 后升级 SIGKILL，
                    # 避免子进程忽略 SIGTERM 后仍在后台无限运行、持续烧 token。
                    # 信号发**整组**（不是 proc.terminate）：CLI 起的工具子进程会继承
                    # 工作区写入权，只杀父进程会让它们变成孤儿继续跑。
                    # ⚠️ 经 common 模块属性读取（而非 import 快照）：常量只有一个真实持有者，
                    # 运行时调整 / 测试缩短宽限才能全局生效。
                    _terminate_exec(proc)
                    await asyncio.sleep(common.KILL_GRACE_SECONDS)
                except asyncio.CancelledError:
                    raise
                if proc.returncode is None:
                    _escalate_kill(proc)

            _wd_state = ExecWatchdog(
                exec_timeout=_exec_timeout, idle_timeout=_idle_timeout,
                is_alive=lambda: proc.returncode is None,
                on_stop=_on_watchdog_stop)
            _wd = asyncio.ensure_future(_wd_state.run())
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
                tool_denied = False    # CLI 写文件被拒后只回权限说明：不能当正文存草稿
                n_result_events = 0    # D1: 诊断——统计捕获到的 result 事件数（判解析是否命中）
                n_parsed_lines = 0     # P0-1/M1-1：成功 json.loads 的行数（判解析是否整体未命中）
                total_bytes = 0        # P0-1/M1-1：stdout 累计字节数（parse_miss 判据的分子）
                first_chunk_ts = None  # D1: 首包时间，判 claude 是否真的在产出
                while True:
                    try:
                        chunk = await proc.stdout.read(65536)
                    except asyncio.CancelledError:
                        # D1: 前端断流会取消本 generator；记录以免误判为「跑完了但没产出」
                        logger.warning(
                            f"[{cli}] 流式读取被取消（疑似前端 SSE 断流）："
                            f"final_result长度={len(final_result)} streamed_text长度={len(streamed_text)} "
                            f"result事件数={n_result_events}")
                        raise
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    # 静默看门狗的活性信号：拿到任何 stdout 字节就算「在动」。
                    # 只认 stdout 不认 stderr：stderr 由子进程独立缓冲、本路径结束时才读，
                    # 拿它当活性信号会在「日志走 stderr」的 CLI 上把正常长跑误杀。
                    _wd_state.touch()
                    if first_chunk_ts is None:
                        first_chunk_ts = time.monotonic()
                        logger.info(f"[{cli}] 收到首包 stdout（doc_mode={doc_mode}），开始解析流")
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for raw in lines:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            p = json.loads(line)
                            n_parsed_lines += 1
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
                                    n_result_events += 1
                                    if is_tool_permission_denial(ev):
                                        tool_denied = True
                                        logger.error(
                                            "[%s] 最终文本是「写文件权限被拒」的说明而非报告，判 zero_output", cli)
                                        yield {"type": "error", "fatal": True, "reason": "zero_output",
                                               "text": "\n❌ 执行器尝试把报告写入文件但写入权限被拒，最终只返回了"
                                                       "权限说明，不能作为阶段产出。文档阶段已禁用 CLI 工具，"
                                                       "请重跑让模型直接输出 Markdown。\n"}
                                        continue  # 拒绝说明只作过程播报，不下发为正文
                                else:
                                    full += ev
                                yield ev
                            else:
                                et = ev.get("type")
                                if et == "thought" and ev.get("src") == "assistant_text" and doc_mode:
                                    # doc_mode 兜底：无 result 事件时用中间轮 assistant 文本拼接正文
                                    streamed_text += ev["text"]
                                yield ev
                # D1: 流入诊断：确认 result 事件是否真的被解析到（Claude 2.x stream-json 格式兼容）
                logger.info(
                    f"[{cli}] 流读取结束 doc_mode={doc_mode} result事件数={n_result_events} "
                    f"final_result长度={len(final_result)} streamed_text长度={len(streamed_text)}")
                # P0-1 / M1-1：解析未命中判定 —— 有字节产出却一行 JSON 都没解析出来，
                # 说明 stdout 是 CLI 的版本提示 / 错误堆栈 / 非 stream-json 文本。
                # 此前会把这种垃圾回落到 streamed_text（中间轮叙述）当正文，产出一份看似正常
                # 实则全是过程日志的草稿。现在直接判 parse_miss 失败，禁止兜底。
                parse_miss = total_bytes > 0 and n_parsed_lines == 0
                if parse_miss:
                    logger.error(
                        f"[{cli}] 解析未命中：stdout 收到 {total_bytes} 字节，但 0 行可解析的 "
                        f"stream-json（result事件数={n_result_events}）——判 parse_miss，不回落到中间轮叙述")
                    yield {"type": "error", "fatal": True, "reason": "parse_miss",
                           "text": f"\n❌ 执行器输出无法解析（收到 {total_bytes} 字节，但无有效 stream-json 事件）。"
                                   "请检查 CLI 版本与 stream-json 输出格式是否兼容。\n"}
                if doc_mode and not final_result and not streamed_text and not parse_miss:
                    logger.warning(
                        f"[{cli}] doc_mode 未捕获任何正文（final_result 与 streamed_text 均为空），"
                        f"草稿将为空——疑似 Claude stream-json 解析未命中 result 事件，"
                        f"请检查 Claude Code 版本与 _parse_claude_stream_event 兼容性")
                # 文档类阶段：正文仅用最终 result（丢弃 agentic 中间轮 text，避免执行过程污染文档）；
                # 若未产生 result 事件，则兜底用中间轮 text 拼接（退化路径，保证仍产出草稿）。
                # P0-1：解析未命中时禁止回落（parse_miss 已经 yield fatal，正文应为空）。
                if doc_mode:
                    full = "" if (parse_miss or tool_denied) else (final_result or streamed_text)
                await proc.wait()
                if proc.returncode != 0:
                    err = (await proc.stderr.read()).decode("utf-8", errors="replace")
                    # D1: 同时写进 forge.log，断流时也能看到 claude 的真实报错
                    if err.strip():
                        logger.warning(f"[{cli}] 子进程退出码={proc.returncode}，stderr:\n{err[:800]}")
                        yield f"\n⚠️ Claude Code 警告:\n```\n{err[:500]}\n```\n"
            else:
                # 非 claude 执行器：按描述符的 output_mode 取正文。
                # 各家 CLI 的 stream-json 事件形状不同（codebuddy 用 type:"message" +
                # content[].output_text），统一交给 cli_parsers 归一化；
                # 认不出的行只作过程提示，绝不当作正文（正文宁缺勿脏）。
                doc_mode = not edit_files
                clean_text_mode = ex.output_mode == "text"
                final_result = ""
                streamed_text = ""
                buf = b""
                # 本机未登录（CLI 的 `-p` 退出码仍为 0，报错只出现在事件/文本里）——
                # 必须显式识别：否则报错文本会被当草稿正文或判成 parse_miss。
                login_required = False
                while True:
                    try:
                        chunk = await proc.stdout.read(65536)
                    except asyncio.CancelledError:
                        logger.warning(f"[{cli}] 流式读取被取消（疑似前端 SSE 断流）")
                        raise
                    if not chunk:
                        break
                    _wd_state.touch()
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for raw in lines:
                        line = raw.decode("utf-8", errors="replace").rstrip()
                        if not line.strip():
                            continue
                        if clean_text_mode:
                            # 纯文本执行器（dsh headless）：stdout 即最终响应，逐行进正文
                            if looks_like_login_error(line):
                                login_required = True
                                continue
                            full += line + "\n"
                            yield line + "\n"
                            continue
                        if ex.output_mode == "last-message-file":
                            # 最终正文从落盘文件取；stdout 只是过程日志 → 仅前端可见
                            yield {"type": "thought", "text": line, "src": "cli_stdout"}
                            continue
                        if login_required:
                            # 已判定未登录：后续事件（含报错文本 / result）不再透传，
                            # 既不进正文也不当思考过程——统一由收尾处的引导事件说明。
                            continue
                        if looks_like_login_error(line):
                            login_required = True
                            logger.error(
                                f"[{cli}] 执行器未登录（输出命中登录提示）：{line[:300]}")
                            continue
                        p_ev = try_parse_json_line(line)
                        if p_ev is None:
                            yield _bad_line_event(line)
                            continue
                        for ev in parse_stream_event(p_ev, doc_mode):
                            if isinstance(ev, str):
                                if doc_mode:
                                    final_result = ev
                                else:
                                    full += ev
                                yield ev
                            else:
                                if (ev.get("type") == "thought"
                                        and ev.get("src") == "assistant_text" and doc_mode):
                                    streamed_text += ev["text"]
                                yield ev
                # 行缓冲区残留（最后一行没有换行符）
                tail = buf.decode("utf-8", errors="replace").strip()
                if tail and looks_like_login_error(tail):
                    login_required = True
                    tail = ""
                if tail:
                    if clean_text_mode:
                        full += tail
                        yield tail
                    elif ex.output_mode != "last-message-file":
                        p_tail = try_parse_json_line(tail)
                        if p_tail is not None:
                            for ev in parse_stream_event(p_tail, doc_mode):
                                if isinstance(ev, str):
                                    if doc_mode:
                                        final_result = ev
                                    else:
                                        full += ev
                                    yield ev
                                else:
                                    if (ev.get("type") == "thought"
                                            and ev.get("src") == "assistant_text" and doc_mode):
                                        streamed_text += ev["text"]
                                    yield ev
                await proc.wait()
                # stderr 兜底：部分版本只在 stderr 打登录提示（事件流里没有）。
                err = ((await proc.stderr.read()).decode("utf-8", errors="replace")
                       if proc.stderr else "")
                if not login_required and err and looks_like_login_error(err):
                    login_required = True
                if login_required:
                    # 未登录：报错文本不是模型产出，绝不能落成草稿；直接判致命失败并给出
                    # 可照做的登录步骤（与 API / 门禁同一份文案：executor_login）。
                    g = login_guidance(
                        ex.id, ex.label, command=(ex.bins[0] if ex.bins else ex.id))
                    full = ""
                    logger.error(
                        f"[{cli}] 检测到本机未登录（退出码={proc.returncode}），"
                        f"已拦截并给出登录引导；stderr:\n{err[:500]}")
                    yield {"type": "error", "fatal": True, "reason": "upstream_error",
                           "login_required": True,
                           "text": "\n" + str(g["text"]) + "\n"}
                elif ex.output_mode == "last-message-file":
                    file_text = extract_final_text(final_file or "")
                    if file_text:
                        # CLI 未落文件时退回 stdout 兜底拼接（部分版本参数可能不生效）
                        full = file_text
                        yield file_text
                    else:
                        logger.warning(
                            f"[{cli}] 未读到 --output-last-message 落盘内容（{final_file}），"
                            f"stdout 长度={len(full)}")
                elif doc_mode and not clean_text_mode:
                    # 纯文本执行器（dsh）的正文已逐行累加进 full，不能再按「result 事件」
                    # 的口径覆盖成空——那会让 run.last_build_result 丢失（测试据它断言
                    # 「正文提取正确」；构建变更检测本身读的是 git 状态，不依赖它）。
                    full = final_result or streamed_text
                    if not full:
                        # P0-1 / M1-1：解析不出正文即失败（此前只 warning，随后正文为空却被
                        # orchestrator 当成功保存）。非 claude 执行器格式各异，统一按 parse_miss 记。
                        logger.error(
                            f"[{cli}] doc_mode 未捕获任何正文（result 与 assistant 文本均为空）——"
                            f"疑似事件格式未命中，判 parse_miss，请核对 {ex.label} 的输出格式")
                        yield {"type": "error", "fatal": True, "reason": "parse_miss",
                               "text": f"\n❌ {ex.label} 输出无法解析出正文，判为失败。"
                                       "请核对该执行器的输出格式与 stream-json 兼容性。\n"}
                if proc.returncode != 0 and not login_required:
                    if err.strip():
                        logger.warning(f"[{cli}] 子进程退出码={proc.returncode}，stderr:\n{err[:800]}")
                        yield f"\n⚠️ {ex.label} 警告:\n```\n{err[:500]}\n```\n"
            # F7 取消钩子收尾：若子进程是用户「停止」终止的，抛 ExecutorCancelled，
            # 由上层（forge_agent.run_stage_task / 执行节点）捕获并标记阶段为 error（提示已取消，可重跑）。
            # `not _wd_state.reason`：看门狗主动终止的进程不能记成「用户取消」——那是两种归因，
            # 混在一起会让「卡死 10 分钟」在统计里显示为用户主动放弃。
            if _exec_key and _EXEC_CANCEL.get(_exec_key) and not (_wd_state and _wd_state.reason):
                raise ExecutorCancelled(
                    f"执行器 {cli} 已被用户取消（子进程已终止）。可重新运行本阶段。")
        except FileNotFoundError:
            hint = (
                f"未找到执行器 {ex.label}（尝试过：{' / '.join(ex.bins)}）。\n"
                f"安装：{ex.install_hint}\n"
                f"若已装在非 PATH 位置：设置环境变量 {ex.env_bin_var()}，"
                f"或在 config/executors.yaml 写 overrides.{ex.id}.bin"
            )
            raise RuntimeError(hint)
        except Exception as e:
            if isinstance(e, ExecutorCancelled):
                raise
            logger.error(f"{cli} 执行失败: {e}", exc_info=True)
            raise RuntimeError(f"{cli} 执行异常: {e}")
        finally:
            # 看门狗可能还没建起来就异常退出（如 CLI 未安装），不能无条件 cancel。
            if _wd is not None:
                _wd.cancel()
            if final_file:
                try:
                    os.unlink(final_file)
                except OSError:
                    pass
            if patch_file:
                try:
                    os.unlink(patch_file)
                except OSError:
                    pass
            # 阶段 0：清理 Seatbelt 策略临时文件（子进程已结束，策略文件不再需要）
            if _guard_profile:
                try:
                    os.unlink(str(_guard_profile))
                except OSError:
                    pass
            # F7 取消钩子收尾：无论正常 / 异常 / 取消，都从注册表摘除本阶段子进程，避免残留句柄。
            if _exec_key:
                _EXEC_PROCS.pop(_exec_key, None)
                _EXEC_CANCEL.pop(_exec_key, None)
        if _wd_state is not None and _wd_state.reason:
            # 两类终止分别给可执行的排查建议：静默多半是「等输入 / 等网络 / 工具无返回」，
            # 总时长多半是「任务本身太大」。混成一句「超时了」会让人不知道调哪个变量。
            if _wd_state.reason == "stalled":
                notice = (
                    f"\n⚠️ 执行器 {cli} 连续 {_idle_timeout:.0f}s 没有任何输出，已按「静默卡死」"
                    "强制终止（避免无限运行烧 token）。常见原因：等待交互输入、网络请求挂起、"
                    "工具调用无返回。如需更宽松的阈值，调大环境变量 "
                    "FORGE_EXECUTOR_IDLE_TIMEOUT（秒）后重跑。\n"
                )
                detail = f"执行器 {cli} 连续 {_idle_timeout:.0f}s 无 stdout 输出，已终止"
            else:
                notice = (
                    f"\n⚠️ 执行器已因超过 {_exec_timeout:.0f}s 超时而被强制终止"
                    "（避免无限运行烧 token）。如需更长运行时间，调大环境变量 "
                    "FORGE_EXECUTOR_TIMEOUT（秒）后重跑。\n"
                )
                detail = f"执行器 {cli} 超过总时长 {_exec_timeout:.0f}s，已终止"
            yield notice
            # 只给前端看文案不够：正文可能非空（卡死前已产出半截），不显式判 fatal 就会被
            # 上层当成功保存，正是「假成功」的成因。reason 复用闭集成员 timeout，
            # 具体是静默还是总时长写进 reason_detail，不新增 failure_reason 取值。
            yield {"type": "error", "fatal": True, "reason": "timeout",
                   "text": notice, "reason_detail": detail}
        # 交给本次 run 的运行态（供测试断言「正文提取正确」等）；属 RunState 而非
        # 实例属性——两个需求并发跑 shell 执行器时不会互相覆盖。
        self.ctx.run.last_build_result = full

