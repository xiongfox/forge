"""
forge · 阶段编排器（Stage Orchestrator）—— 协调器 / 门面

「按阶段」的 AI Native SDLC 管道：Research → Plan → Design → Build → Review → Test。
每个阶段：校验上游已确认 → 加载已确认上游为输入 → 按 roles 依次调 LLM 流式产出 → 存为 draft；
人工在 UI 确认后，draft 固化为 confirmed，并解锁下游阶段。

本文件只保留「协调」职责：
  - `StageOrchestrator.__init__`：装配共享资源（llm / forge_db / state / sdlc 配置）；
  - `run_stage`：阶段运行主入口（门禁 → 运行 → 保存草稿 → token 记录），按 kind 派发给各运行器；
其余关注点（配置/确认门/提示词/内容/仓库扫描/research 判定/待确认/review/运行引擎）
已拆到独立 Mixin 模块（stage_config / stage_gate / stage_prompts / stage_content /
stage_repo / stage_research / stage_pending / stage_review / stage_runners /
stage_reflection），由本类多重继承组合——所有 `self.` 语义保持不变，对外公开 API 完全兼容。
"""

import asyncio
import logging
from pathlib import Path
from typing import Dict, Any, AsyncIterator, List

from .llm_client import LLMClient
from .stage_store import StageStateStore, ForgeDB
from .code_review import (
    format_code_changes,
    format_code_changes_multi,
    REVIEW_STAGE_ID,
)
from .stage_constants import _acc_usage
from .stage_config import StageConfigMixin, RESEARCH_STAGE_ID, BUILD_STAGE_ID, TEST_STAGE_ID, ITERATION_KEY, REFLECTION_STALLED_KEY, SECTION_FILL_KEY
from .stage_gate import StageGateMixin, UpstreamPendingError
from .stage_prompts import StagePromptsMixin
from .stage_content import StageContentMixin
from .stage_repo import StageRepoMixin
from .stage_research import StageResearchMixin
from .stage_pending import StagePendingMixin
from .stage_sections import validate_required_sections, extract_section_block
from .stage_review import StageReviewMixin
from .stage_runners import StageRunnersMixin
from .stage_reflection import StageReflectionMixin
from .stage_ledger import StageLedgerMixin
from .stage_pipeline import StagePipelineMixin

logger = logging.getLogger(__name__)

# 供内部 / 其它模块按原路径引用的阶段 id 常量（亦可从 stage_config 直接导入）。
__all__ = ["StageOrchestrator", "UpstreamPendingError", "RESEARCH_STAGE_ID", "BUILD_STAGE_ID"]


class StageOrchestrator(
    StageConfigMixin,
    StageGateMixin,
    StagePromptsMixin,
    StageContentMixin,
    StageRepoMixin,
    StageResearchMixin,
    StagePendingMixin,
    StageReviewMixin,
    StageRunnersMixin,
    StageReflectionMixin,
    StageLedgerMixin,
    StagePipelineMixin,
):
    """多阶段 SDLC 编排器（协调 / 门面）。

    组合各关注点 Mixin；共享资源在 __init__ 装配，所有子方法经 self 互调，
    对外暴露的公开 API 与拆分前完全一致（server.py 无需改动调用点）。
    """

    def __init__(self, agents_config: str = None, sdlc_config: str = None,
                 state_store: StageStateStore = None, provider: str = None):
        self.sdlc_config_path = Path(
            sdlc_config or (Path(__file__).parent.parent / "config" / "sdlc.yaml")
        )
        self.agents_config = agents_config or str(
            Path(__file__).parent.parent / "config" / "agents.yaml"
        )
        # LLM 调用层：OpenAI 兼容多供应商（providers.yaml）+ 角色注册表（agents.yaml）
        self.llm = LLMClient(self.agents_config, provider=provider)
        self.default_provider = self.llm.default_provider
        forge_db = ForgeDB()
        self.forge_db = forge_db
        self.state = state_store or StageStateStore(forge_db=forge_db)

        self._load_sdlc()

    # ============ 阶段执行主入口 ============
    def _objective_verifications_for_reflection(self, codebase_id: str = None) -> List[Dict[str, Any]]:
        """把构建 / 测试等客观验证的结果整理为反思可用的「硬证据」列表。

        返回形如 [{"label": "本地构建/编译（repo）", "passed": bool, "command": str,
        "detail": str}]；跳过项（skipped）不计入。供 _reflect_on_acceptance 作为事实证据注入提示词，
        使反思无法对「编译不通过 / 测试不通过」之类的事实视而不见。

        codebase_id: 选中单一「系统」时传入，仅取该系统槽位的验证结果（C2 按系统隔离）。
        """
        outs: List[Dict[str, Any]] = []
        cb_key = codebase_id or ""
        for bc, kind_label in (
            (getattr(self, "_build_check_by_cb", {}).get(cb_key, None), "本地构建/编译"),
            (getattr(self, "_test_check_by_cb", {}).get(cb_key, None), "自动化测试"),
        ):
            if not bc or not bc.get("checked"):
                continue
            for r in bc.get("per_repo", []):
                if r.get("skipped"):
                    continue
                detail = (r.get("output_tail") or r.get("error") or "")[:1500]
                outs.append({
                    "label": f"{kind_label}（{r.get('repo')}）",
                    "passed": bool(r.get("passed")),
                    "command": r.get("command"),
                    "detail": detail,
                })
        return outs

    # ============ F7 分级自动修复决策（G1）============
    # 反思未达标项按 source 标签归类：三类「格式类」可由确定性检查覆盖，可安全自动修复；
    # 其余（llm / met）属实质质量判定，禁止自动修复（应交人工按钮 F2）。
    _FORMAT_SOURCES = ("section_contract", "interaction_gate", "objective")

    def _auto_fix_decision(self, stage_id: str, reflection: Dict[str, Any],
                          stalled: bool, auto_fix_depth: int) -> tuple:
        """F7：判断本轮产出后是否应自动发起一次修复性重跑。

        返回 (should: bool, reason: str)。触发须同时满足：
        - reflection_policy.auto_fix != off；
        - 本次自动修复深度（auto_fix_depth+1）未超过 max_auto_fix 上限；
        - 存在未达标项；
        - 未陷入停滞（连续两轮 unmet 不降 → 停下交人工，避免空转烧 token）；
        - 全部未达标项均为「格式类」（source ∈ _FORMAT_SOURCES）。

        source 标签由后端确定性归类（_classify_reflection_sources）兜底，不依赖 LLM 运气。
        """
        policy = self.reflection_policy(stage_id)
        if policy.get("auto_fix") == "off":
            return False, "策略关闭(auto_fix=off)"
        max_auto = int(policy.get("max_auto_fix") or 0)
        next_depth = auto_fix_depth + 1
        if next_depth > max_auto:
            return False, f"已达自动修复上限(max_auto_fix={max_auto})"
        if not reflection:
            return False, "无反思结论"
        unmet = [i for i in (reflection.get("items") or []) if not i.get("met")]
        if not unmet:
            return False, "无未达标项"
        if stalled:
            return False, "已停滞(连续两轮未收敛)"
        if not all((i.get("source") in self._FORMAT_SOURCES) for i in unmet):
            return False, "存在质量类未达标项(需人工修复)"
        return True, f"检测到 {len(unmet)} 条格式类验收缺陷"

    # ============ 缺章自愈环（第三批）辅助 ============
    def _build_section_fill_block(self, missing: List[Dict[str, Any]], prev_draft: str,
                                 max_prev: int = 8000) -> str:
        """构造「缺章自愈」提示词块：列出缺失章节（纯 kind=missing）+ 上一轮产出。

        约束模型**仅补写缺失章节、不得改动其余内容**（结构性保障由 _merge_fill 兜底：
        落库时只从补写产出中抽取缺失章节区块、锚定回原文，模型即使改写其它部分也不入库）。
        prev_draft 无内容时退化为空串（不注入反馈）。
        """
        if not missing:
            return ""
        lines = [
            "# 章节契约自动补写（本次为章节补全任务）",
            "以下必备章节在既有产出中**完全缺失**（标题都不存在）。请基于下方既有产出，",
            "**仅补写这些缺失章节**；**不得改动、删除或重写其余任何已有章节与内容**：",
        ]
        for i, m in enumerate(missing, 1):
            lines.append(f"{i}. 缺失章节【{m.get('id')}】—— {m.get('guidance', '')}")
        lines.append("")
        prev = (prev_draft or "").strip()
        if prev:
            if len(prev) > max_prev:
                prev = prev[:max_prev] + "\n…(已截断)"
            lines.append("# 既有产出（请仅在其后追加缺失章节，勿改动以下正文）")
            lines.append("<PREVIOUS_OUTPUT>")
            lines.append(prev)
            lines.append("</PREVIOUS_OUTPUT>")
        return "\n".join(lines)

    def _merge_fill(self, original: str, filled: str, missing_defs: List[Dict[str, Any]]) -> str:
        """按锚点合并：从「补写产出」filled 中仅抽取缺失章节区块，锚定回 original 末尾。

        结构性保证「不得改动其余内容」——无论模型是否在 filled 里重写了其它章节，
        最终入库内容 = 原文 + 仅缺失章节。任一缺失章节在 filled 中未产出则跳过（不强行插入空块）。
        original / filled 为空时退化返回 original。
        """
        if not original:
            return filled or ""
        if not filled or not missing_defs:
            return original  # 补写无产出 → 合并无变化
        extracted: List[str] = []
        for sec in missing_defs:
            m = extract_section_block(filled, sec.get("match") or sec.get("id") or "")
            if m:
                extracted.append(m.strip())
        if not extracted:
            return original  # 补写未产出任何缺章 → 不改动原文
        return original.rstrip() + "\n\n" + "\n\n".join(extracted)

    # ============ 运行前代理探活（F8）============
    def _probe_proxy(self) -> bool:
        """探测本地 LiteLLM 代理是否在线（/health/liveliness，免鉴权）。

        运行阶段前调用，避免代理挂掉时执行器要跑很久才在首次 API 调用失败、白白消耗时间。
        返回 True 表示代理可达。
        """
        from .llm_client import DEFAULT_PROXY_URL
        import urllib.request
        root = DEFAULT_PROXY_URL.rstrip("/")
        root = root[:-3] if root.endswith("/v1") else root
        try:
            # 探活目标永远是本地代理（127.0.0.1:4000）。必须绕过 HTTP_PROXY/HTTPS_PROXY
            # 等环境代理：否则会被沙箱 / 企业出口代理转发到不存在的端口，导致「代理明明在跑
            # 却误报未响应」。ProxyHandler({}) 强制直连，与 llm_client 主调用的 trust_env=False 一致。
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(root + "/health/liveliness", timeout=5) as r:
                return 200 <= r.status < 300
        except Exception as e:
            logger.warning(f"代理探活失败: {e}")
            return False

    async def run_stage(self, stage_id: str, requirement_id: str,
                        provider: str = None, model: str = None,
                        mode: str = None, shell_cli: str = None,
                        codebase_id: str = None, fix_mode: str = None,
                        auto_fix_depth: int = 0) -> AsyncIterator[str]:
        """运行某阶段，流式产出；结束时把结果存为该阶段的 draft。

        provider: 自研(self)模式使用的 LLM 供应商（覆盖全局默认/阶段配置）；
                  优先级：调用参数 > 阶段 sdlc.yaml 的 provider 字段 > 全局默认供应商。
        model:    自研模式使用的模型（覆盖供应商默认模型），未指定则取供应商 default_model。
        mode:     执行模式（self 自研 / shell 执行器）；缺省按 需求覆盖 > 阶段配置 > 默认 解析。
        shell_cli: 执行器模式借用的外部 CLI（claude）；仅 mode=shell 时生效。
        codebase_id: 前端选中的「系统」（代码库）id——多代码库下阶段产出按系统独立，
                     本次运行只针对该系统（代码扫描范围 + 产出落库主键）。
        """
        # 有效管道：一次解析同时完成「自定义阶段缓存预热」「停用阶段拦截」「门禁口径复用」。
        eff = await self.effective_pipeline(requirement_id)
        if stage_id not in eff["stages"]:
            yield {"type": "banner", "text":
                   f"⛔ 阶段 `{stage_id}` 不在当前需求的有效管道中（已停用或不存在）。"
                   "请到「流程定制」中启用该阶段。"}
            return
        # 门禁按系统判定：只看同一系统上游是否已确认（多系统互不阻塞）
        gate = await self.check_gate(requirement_id, stage_id, codebase_id=codebase_id,
                                     pipeline=eff)
        if not gate["ok"]:
            yield {"type": "banner", "text":
                   f"⛔ 确认门拦截：阶段 `{stage_id}` 依赖的未完成 / 未确认上游：{gate['missing']}。请先确认上游阶段。"}
            return

        # 用有效定义：依赖（input_doc_types）已由 effective_pipeline 按编排顺序推导，
        # 下游 runner 的上下文注入 / 待确认扫描 / 门禁都据此走同一口径。
        stage = eff["stages"][stage_id]
        # F1 闭环：修复性重跑（fix_mode=reflection_fix）时，读取上一轮产出与反思，构造反馈块注入提示词。
        # 上一轮产出以 <PREVIOUS_OUTPUT> 包裹注入，让模型在既有稿上修订而非空白重写（见 _build_fix_feedback_block）。
        # 缺章自愈环（fix_mode=section_fill）时，把缺失的必备章节清单 + 上一轮产出注入，让模型**仅补写缺章**；
        # 运行后再做锚点合并（_merge_fill）与复检，确保「不得改动其余内容」「最多 1 次」（见 SECTION_FILL_KEY）。
        fix_feedback = ""
        section_fill_original = None   # 自愈合并锚点：本轮运行前的既有产出
        section_fill_missing = []      # 待补写的缺章定义（含 match 正则），供合并时抽取
        if fix_mode == "reflection_fix":
            prev = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            prev_draft = prev.get("draft_content") or prev.get("confirmed_content") or ""
            fix_feedback = self._build_fix_feedback_block(prev.get("reflection"), prev_draft)
        elif fix_mode == "section_fill":
            prev = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            prev_draft = prev.get("draft_content") or prev.get("confirmed_content") or ""
            # 自愈上限：已执行过一次（SECTION_FILL_KEY=True）则拒绝，避免无限循环。
            if prev.get(SECTION_FILL_KEY):
                yield {"type": "banner", "text":
                       "⛔ 缺章自愈已达上限（每阶段最多自动补章 1 次）。可手动补写缺失章节，"
                       "或「重新运行」整篇产出后再次尝试自愈。"}
                return
            # 仅把「纯缺章」（kind=missing，标题完全不存在）纳入自愈；有标题但形态不符
            # （malformed）属内容质量问题，不自动补写，转人工（避免模型乱改已有章节）。
            results = validate_required_sections(stage, prev_draft)
            missing = [r for r in results if (not r["ok"]) and r.get("kind") == "missing"]
            if not missing:
                yield {"type": "banner", "text":
                       "ℹ️ 当前无「纯缺章」可自动补写（缺失项均为内容形态问题或已齐全），请人工补写。"}
                return
            # 取缺章定义（含 match 正则）以便合并时抽取补写区块
            missing_ids = {r["id"] for r in missing}
            sec_defs = stage.get("required_sections") or []
            section_fill_missing = [s for s in sec_defs if s.get("id") in missing_ids]
            section_fill_original = prev_draft
            fix_feedback = self._build_section_fill_block(missing, prev_draft)
            # 缺章自愈播报：同样是「状态播报」而非文档正文，以 banner 事件透传，不提前收起思考过程
            yield {"type": "banner", "text": (
                "🩹 缺章自愈：正在基于既有产出**仅补写**以下缺失章节（不得改动其余内容）…\n"
                + "\n".join(f"- {m['id']}" for m in missing))}
        # 待确认事项门禁：扫描**同系统**上游已确认产出，若存在未勾选的「待确认事项」，
        # 拒绝执行本阶段，并把待确认项透传给前端弹窗（结构化事件）。
        pending = await self._pending_from_inputs(requirement_id, stage, codebase_id)
        if pending:
            yield {
                "type": "blocked_pending",
                "stage": stage_id,
                "count": len(pending),
                "message": (
                    f"⛔ 待确认事项门禁：检测到上游存在 {len(pending)} 项未确认事项，"
                    "须先在对应阶段产出中确认 / 勾除（将 `- [ ]` 改为 `- [x]` 或删除该条目）后，"
                    "再运行本阶段。"
                ),
                "items": pending,
            }
            return

        # 自身待确认事项门禁（所有阶段通用）：阶段产出里尚有未勾选的决策项时，禁止
        # 「运行 / 重新运行」（首次运行无产出 → 自然放行；有 draft 的重新运行会被拦，
        # 须先逐项确认）。与确认门禁（confirm_stage → get_own_pending）共用同一判定，
        # 保证「运行 / 重新运行 / 确认 / 重新确认」四种操作只受「本阶段待确认事项
        # 是否全部确认」这一个条件约束。
        own_pending = await self.get_own_pending(requirement_id, stage_id, codebase_id)
        if own_pending:
            yield {
                "type": "own_pending_blocked",
                "stage": stage_id,
                "count": len(own_pending),
                "message": (
                    f"⛔ 待确认事项门禁：{stage.get('name', stage_id)} 产出尚有 {len(own_pending)} 项未确认决策，"
                    "须先在卡片逐项确认 / 勾除（将 `- [ ]` 改为 `- [x]`）后，"
                    "再运行或重新运行本阶段。"
                ),
                "items": own_pending,
            }
            return

        kind = stage.get("kind", "doc")
        # 跨系统交互契约台账门禁：消费阶段（默认 plan / design）在本系统存在未闭环
        # （待确认 / 争议）的契约条目时拒绝运行——否则下游会把还没拍板的跨系统接口
        # 当作既成事实设计进去。开关见 sdlc.yaml → sdlc.policies.interaction_ledger.gate。
        ledger_gate = await self.check_ledger_gate(requirement_id, stage_id, codebase_id)
        if not ledger_gate["ok"]:
            cleared = bool(ledger_gate.get("cleared"))
            yield {
                "type": "interaction_ledger_blocked",
                "stage": stage_id,
                "count": len(ledger_gate["items"]),
                "cleared": cleared,
                "message": (
                    f"⛔ 跨系统交互契约门禁：{ledger_gate['reason']}" if cleared else
                    f"⛔ 跨系统交互契约门禁：台账中尚有 {len(ledger_gate['items'])} 条未闭环条目"
                    "（待确认 / 争议），须先在「跨系统交互契约」中逐条确认后再运行本阶段。"
                ),
                "items": ledger_gate["items"],
            }
            return
        # 解析实际供应商：参数 > 需求覆盖 > 阶段配置 > 全局默认
        stage_provider, stage_model = await self._effective_llm(
            stage, requirement_id, param_provider=provider, param_model=model
        )
        # 解析执行模式（自研 self / 执行器 shell）与执行器 CLI（claude）
        stage_mode, stage_shell_cli = await self._effective_mode(
            stage, requirement_id, param_mode=mode, param_shell_cli=shell_cli
        )

        # F8: 运行前代理探活（fail-fast）。代理挂掉时执行器要跑很久才在首次 API 调用失败，
        # 故在真正拉起执行器 / LLM 之前先确认本地 LiteLLM 代理在线。
        proxy_ok = await asyncio.to_thread(self._probe_proxy)
        if not proxy_ok:
            yield {"type": "banner", "text":
                   "⛔ 本地 LLM 代理（LiteLLM，127.0.0.1:4000）未响应。\n"
                   "   请先启动代理：`python run_litellm.py`（或 `bash start.sh`）。\n"
                   "   若已启动仍报错，检查 4000 端口是否被占用、或代理日志是否异常"
                   "（密钥未配置 / 上游不可达）。"}
            return

        # ---- Review 阶段前置：从「需求绑定的代码库」读取分支，按「整条分支 + 需求名称关键词」
        #      自动确定评审范围并采集 git 变更 ----
        # 无可用代码库绑定 / 采集失败都发结构化事件（前端引导绑定代码库 / 提示错误），
        # 不进入 LLM 调用、不保存草稿——评审必须有真实的被评审对象，杜绝「无代码空评审」。
        code_changes = ""
        review_scope_note = ""
        if stage_id == REVIEW_STAGE_ID:
            # 分支信息来自需求绑定的代码库（requirement_codebases），不再单独维护评审配置
            pairs = await self.collect_review_scope(
                requirement_id, with_diff=True, codebase_id=codebase_id)
            if not pairs:
                yield {
                    "type": "review_config_required",
                    "stage": stage_id,
                    "missing": ["codebase"],
                    "message": ("⛔ 评审需要先绑定代码库并填写本地路径：请在导航条「代码库」中绑定本需求的 "
                                "git 仓库（含本地路径与分支），评审将自动按「整条分支 + 需求名称关键词」"
                                "确定评审范围。"),
                }
                return
            collecteds: list = []
            for b, collected in pairs:
                if not collected.get("ok"):
                    yield {
                        "type": "review_collect_failed",
                        "stage": stage_id,
                        "error": collected.get("error"),
                        "message": f"⛔ 代码采集失败（{b.get('name') or b['local_path']}）：{collected.get('message')}",
                    }
                    return
                collecteds.append(collected)
            # ---- 评审范围确认门禁：build 结束后，4 个评审范围要素（代码分支 / 本地代码库地址 /
            #      代码时间范围 / 提交记录匹配关键字）作为 review 阶段自身的待确认事项，
            #      须逐项确认后方可运行评审；未确认则拦截并透传事项清单（含建议值 / 需输入项），
            #      前端用与其它阶段一致的 PendingItemCard 渲染。绑定 / 需求变更导致签名
            #      不一致 → 自动全部失效，需重新确认。 ----
            scope_items, scope_state = await self.resolve_review_scope_items(
                requirement_id, collecteds, codebase_id=codebase_id)
            unconfirmed = [it for it in scope_items if not it.get("confirmed")]
            if unconfirmed:
                yield {
                    "type": "review_scope_unconfirmed",
                    "stage": stage_id,
                    "message": ("⛔ 评审范围待确认：build 已结束，请先在评审卡片确认本次评审范围"
                                "（代码分支 / 本地代码库地址 / 代码时间范围 / 提交记录匹配关键字）后，再运行评审。"),
                    "items": unconfirmed,
                    "all_items": scope_items,
                }
                return
            # 用用户「确认事项」中填入的自定义值（关键字 / 时间范围）覆盖自动解析值，
            # 确保实际评审使用的是用户确认的值，而非需求名称自动抽取的建议值。
            collecteds = self._apply_confirmed_scope_overrides(collecteds, scope_state)
            if len(collecteds) == 1:
                collected = collecteds[0]
                code_changes = format_code_changes(collected)
                review_scope_note = (
                    f"\n# 📦 评审范围：{collected['repo']} @ {collected['branch']}"
                    f"（{collected.get('since') or '分支最早提交'} ~ {collected.get('until') or '当前'}）\n"
                    f"# 匹配关键词：{', '.join(collected.get('keywords') or []) or '无（纳入全部提交）'}\n"
                    f"# 时间窗内 {collected.get('total_commits')} 提交 → 匹配纳入 {collected.get('matched_commits')}"
                    f"，排除 {collected.get('excluded_commits')}；"
                    f"采集 {collected['commit_count']} 个提交、{collected['file_count']} 个文件变更"
                    f"（+{collected['insertions']} / -{collected['deletions']} 行，跨提交累计）"
                    + ("\n# ⚠️ diff 体积超限，已按「保留较新提交」截断，评审覆盖范围以实际注入内容为准"
                       if collected.get("truncated") else "")
                    + "\n\n"
                )
            else:
                code_changes = format_code_changes_multi(collecteds)
                tot_c = sum(c.get("commit_count", 0) for c in collecteds)
                review_scope_note = (
                    f"\n# 📦 评审范围：{len(collecteds)} 个代码库（整条分支 + 需求名称关键词）\n"
                    f"# 共采集 {tot_c} 个提交（详见下方各代码库分区）\n\n"
                )

        mode_label = (f"执行器(shell) · {stage_shell_cli}" if stage_mode == "shell"
                      else f"自研(self) · {stage_provider}{('/' + stage_model) if stage_model else ''}")
        # 阶段入口 / 评审范围说明属于「状态播报」而非文档正文：以独立 banner 事件透传前端，
        # 不计入草稿（本就不在 buf 内），且前端不把它当作「实时产出」——避免刚进入阶段就
        # 因这行播报把思考过程（S0）提前收起，思考过程应保留到真正的文档正文开始生成。
        yield {"type": "banner", "text": f"🚦 进入阶段：{stage['name']}（执行模式：{mode_label}）"}
        if review_scope_note:
            # 原本是 Markdown 源码（`# 📦 …`）直接贴在实时产出里；改为状态条后去掉
            # 行首的标题标记，让播报读起来是自然语言而非 Markdown 源码。
            scope_lines = [ln.strip().lstrip("#").strip()
                           for ln in review_scope_note.strip().splitlines()]
            yield {"type": "banner", "text": "\n".join(ln for ln in scope_lines if ln)}

        full = ""
        # 本次构建（kind=claude_code 执行器直接改码）检测到的变更文件：
        # 仅在 build 阶段 shell 模式下由 _run_shell_stage 填充；其余阶段保持 None，
        # save_draft 不写该字段，前端据此回落为「展示构建文档」。
        self._build_changes_by_cb = getattr(self, "_build_changes_by_cb", {})
        # 本次构建结束后自动验证的「本地构建/编译是否通过」客观结果：
        # 仅在 build 阶段 shell 模式下由 _run_shell_stage 填充；其余阶段保持 None。
        self._build_check_by_cb = getattr(self, "_build_check_by_cb", {})
        # 本次测试阶段结束后自动验证的「自动化测试是否通过」客观结果：
        # 仅在 test 阶段由 run_stage 统一触发填充；其余阶段保持 None。
        self._test_check_by_cb = getattr(self, "_test_check_by_cb", {})
        # 逐轮清理本系统槽位：这三个字典挂在进程级单例上、按系统分槽（多系统可并行），
        # 但**同一系统重跑**时必须从干净槽位开始——否则本轮未产生验证结果时（如构建
        # 提前失败 / 走了自研路径），save_draft 与反思会读到上一轮的旧结论。
        _cb_slot = codebase_id or ""
        self._build_changes_by_cb.pop(_cb_slot, None)
        self._build_check_by_cb.pop(_cb_slot, None)
        self._test_check_by_cb.pop(_cb_slot, None)
                # 本次运行的 token 消耗累计（multi_doc 会串行调用多次 LLM，需累加）
        usage_acc: Dict[str, Any] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0,
                                "cache_read_tokens": 0, "cache_creation_tokens": 0}
        # 运行后「验收反思」结构化结论：产出草稿后、保存前依据验收标准评审生成，
        # 随草稿一并持久化（反思失败 / 无验收标准时为 None，不写该字段）。
        reflection: Dict[str, Any] = None
        # 运行期错误文本（如提示词体量预检拦截 / 模型侧错误事件）。运行器把这类错误当正文
        # 流给前端看，但上层 run_manager 只收到字符串、无法判定失败——故单独记录，
        # 在收尾时补一条结构化终态事件（详见下方 run_failed）。
        run_error: Optional[str] = None
        try:
            if stage_mode == "shell":
                # 执行器：借用外部 CLI（claude）的执行能力执行本阶段
                buf = []
                async for chunk in self._run_shell_stage(
                    stage, requirement_id, provider, model, stage_shell_cli,
                    code_changes=code_changes, codebase_id=codebase_id,
                    fix_feedback=fix_feedback
                ):
                    # 区分事件（dict，如 notice/thought/usage）与正文（str）：
                    # 正文进草稿 buf；usage 事件由 _acc_usage 累加（token/cost 落库通道，
                    # 与 doc/multi_doc/claude_code 分支一致）；其余事件仅透传前端展示、不进草稿。
                    if isinstance(chunk, dict):
                        et = chunk.get("type", "content")
                        if et == "usage":
                            _acc_usage(usage_acc, chunk)
                            continue
                        if et == "error":
                            run_error = chunk.get("text") or chunk.get("error") or "运行失败"
                        yield chunk
                    else:
                        buf.append(chunk)
                        yield chunk
                full = self.strip_narration("".join(buf))
                logger.warning(f"[diag] shell 分支 buf 项数={len(buf)} 拼接长度={len(''.join(buf))}")
            elif kind == "doc":
                buf = []
                async for ev in self._run_doc(stage, requirement_id, stage_provider, stage_model,
                                              code_changes=code_changes, codebase_id=codebase_id,
                                              fix_feedback=fix_feedback):
                    et = ev.get("type", "content")
                    if et == "content":
                        buf.append(ev["text"])
                        yield self._render_run_chunk(ev)
                    elif et == "usage":
                        _acc_usage(usage_acc, ev)
                    elif et == "thought":
                        # 思考过程：透传给前端做可折叠展示（不计入草稿正文）
                        yield {"type": "thought", "text": ev.get("text", ""), "stage": stage_id}
                    elif et == "notice":
                        # 过程性提示（如提示词来源 / 工具调用）：只作状态播报、不进草稿，
                        # 也**不计入实时产出**（否则阶段刚启动就把思考过程提前收起）。
                        # 否则 LLM 失败 / 被拦截时 banner 会成为草稿唯一内容，
                        # 把已确认阶段降级成草稿并误标下游 stale。
                        yield {"type": "banner", "text": ev.get("text", "")}
                    else:
                        if et == "error":
                            run_error = ev.get("text") or ev.get("error") or "运行失败"
                        yield self._render_run_chunk(ev)
                full = self.strip_narration("".join(buf))
            elif kind == "multi_doc":
                buf = []
                async for ev in self._run_multi_doc(stage, requirement_id, stage_provider, stage_model,
                                                    code_changes=code_changes, codebase_id=codebase_id,
                                                    fix_feedback=fix_feedback):
                    et = ev.get("type", "content")
                    if et == "content":
                        buf.append(ev["text"])
                        yield self._render_run_chunk(ev)
                    elif et == "usage":
                        _acc_usage(usage_acc, ev)
                    elif et == "thought":
                        # 思考过程：透传给前端做可折叠展示（不计入草稿正文）
                        yield {"type": "thought", "text": ev.get("text", ""), "stage": stage_id}
                    elif et == "notice":
                        # 过程性提示：只作状态播报、不进草稿、不计入实时产出（同 doc 分支）
                        yield {"type": "banner", "text": ev.get("text", "")}
                    else:
                        if et == "error":
                            run_error = ev.get("text") or ev.get("error") or "运行失败"
                        yield self._render_run_chunk(ev)
                full = self.strip_narration("".join(buf))
            elif kind == "claude_code":
                # 自研构建：forge 自带 LLM 产出「构建方案」文档（不实际改码）；
                # 若要 Claude Code 直接改码，请在定制入口把执行模式切到「执行器」。
                buf = []
                async for ev in self._run_build_self(stage, requirement_id, stage_provider, stage_model,
                                                     code_changes=code_changes,
                                                     fix_feedback=fix_feedback):
                    et = ev.get("type", "content")
                    if et == "content":
                        buf.append(ev["text"])
                        yield self._render_run_chunk(ev)
                    elif et == "usage":
                        _acc_usage(usage_acc, ev)
                    elif et == "thought":
                        # 思考过程：透传给前端做可折叠展示（不计入草稿正文）
                        yield {"type": "thought", "text": ev.get("text", ""), "stage": stage_id}
                    elif et == "notice":
                        # 过程性提示：只作状态播报、不进草稿、不计入实时产出
                        yield {"type": "banner", "text": ev.get("text", "")}
                    else:
                        if et == "error":
                            run_error = ev.get("text") or ev.get("error") or "运行失败"
                        yield self._render_run_chunk(ev)
                full = self.strip_narration("".join(buf))
            else:
                # 不允许静默空跑：未知 kind 若只发一条 banner 就 return，阶段会显示
                # 「执行完成」却没有任何产出，用户无从察觉。直接抛出，由运行链路
                # 统一转成可见的失败事件。
                raise RuntimeError(
                    f"未知阶段类型 {kind}：有效类型为 doc / multi_doc / claude_code。"
                    "请检查阶段定义（自定义阶段 kind 已在创建时校验）。")
            # ---- 运行失败要如实上报：运行器把错误文本当正文流给前端看（用户能看到原因），
            #      但上层 run_manager 只接到字符串，会把「什么都没产出」误判成「完成」——
            #      并行视图里表现为「某系统显示完成、实际没有产出」。这里在**没有可保存产出**时
            #      补一条结构化终态事件：前端忽略未知类型，run_manager 据此把会话标为 error。
            if run_error and not full:
                first_line = (run_error.strip().splitlines() or ["运行失败"])[0]
                # 字段名刻意用 reason 而不是 error：前端把带 error 键的事件当**终止**信号，
                # 会把后续 done 事件吞掉（既不刷新阶段列表、又多弹一个重复 toast）。
                # 这里只需让 run_manager 拿到「本轮失败」这一事实。
                yield {"type": "run_failed", "reason": first_line[:300], "stage": stage_id}
            # research 阶段：系统依据代码事实预判定可行性档位；若模型偏离（如把已实现的主体功能
            # 误判为「有条件实现」/「可实现」），在草稿顶部强制覆盖为系统权威结论，
            # 保证「本地已实现 → 调研结论必为已实现」这一硬规则不依赖模型随机性。
            if stage_id == RESEARCH_STAGE_ID:
                sys_verdict = await self._realized_verdict(requirement_id)
                if sys_verdict and not self._verdict_realized(full):
                    full = self._prepend_verdict_banner(full, sys_verdict)
            # ---- 测试阶段客观验证：阶段产出草稿后、保存前，在真实代码库目录自动执行
            # 「自动化测试」命令，采集「测试是否通过」的客观证据（与 build 的编译验证同构）。
            # 仅 test 阶段触发；无可用绑定代码库时 checked=False，前端回落不展示。
            # 该证据会作为「已执行自动化测试」「通过率达标」等验收标准的硬事实喂给运行后反思。
            if stage_id == TEST_STAGE_ID:
                try:
                    valid = await self._list_valid_codebases(
                        requirement_id, codebase_id=codebase_id)
                    self._test_check_by_cb[codebase_id or ""] = await asyncio.to_thread(
                        self._run_test_verification_sync, valid)
                except Exception as e:
                    logger.warning(f"测试验证执行失败（非致命）: {e}")
                    self._test_check_by_cb[codebase_id or ""] = {"checked": False, "per_repo": []}
            # ---- 运行后验收反思：产出草稿后、保存前，依据本阶段验收标准逐条反思检查 ----
            # 让用户在「运行结束之前」看到产出是否满足验收标准；结论随草稿持久化到
            # 阶段状态 reflection 字段（看板常驻展示）。反思是检查而非门禁：不影响草稿
            # 保存、不阻塞运行，失败只降级为 notice（_reflect_on_acceptance 内部已消化异常）。
            # ---- 待确认/已确认分离兜底：模型可能在「待确认事项」标题下误写 `- [x]` 已确认项，
            #      造成「标题叫待确认、内容却已确认」的歧义（反思/门禁/下游都会误读）。
            #      落库前统一迁到独立的「已确认事项」章节，确保反思与保存都基于语义纯净、
            #      两章分离的文档（待确认章节只剩 `- [ ]`，已确认内容只在已确认章节）。
            #      放在反思之前：评审员读到的就是分离后的文档，范围排除判定更准确。
            try:
                full = self.separate_confirmed(full)
            except Exception as e:
                logger.warning(f"待确认/已确认分离失败（按原文继续）: {e}")
            # ---- research 专用：剔除「自问自答」型待确认项 ----
            # 模型偶尔在正文已把某代码标识符型事实陈述为既定结论（枚举值 / 配置项 / 常量），
            # 却又在待确认事项里以「是否已…/是否正确…」的核实口吻重新提问，制造无意义的确认阻塞。
            # 落库前把这类「正文已给答案」的待确认项自动移除（高精召，不影响真正需决策的待确认项）。
            if stage_id == RESEARCH_STAGE_ID:
                try:
                    full = StagePendingMixin.cleanup_self_answered_pending(full)
                except Exception as e:
                    logger.warning(f"自问自答待确认项清洗失败（按原文继续）: {e}")
            # ---- 重跑对齐（满足「已确认过的事项不需要再次确认」）：把前序多轮已确认事项
            #      与本次新产出对齐——本次新产出若把某已确认项重新列为 `- [ ]` 就地勾除为 `[x]`；
            #      前序已确认但本次模型未复述的条目回填进「## 已确认事项」，决策台账不丢；
            #      章节内按文案去重避免重复。此时 state 仍是上一次产出，正好取「前序已确认项」。
            try:
                if full:
                    full = await self.reconcile_prior_confirmed(full, requirement_id, stage_id, codebase_id)
            except Exception as e:
                logger.warning(f"重跑已确认项对齐失败（按原文继续）: {e}")
            # ---- 跨阶段兜底（满足「已确认的事项不能在下一阶段或后面的阶段再次确认」）：
            #      下游 / 后续阶段产出若把某上游已确认决策重新列为 `- [ ]`，就地自动勾除并归并到
            #      「## 已确认事项」标注继承，用户无需再次确认。
            try:
                if full:
                    full = await self.reconcile_upstream_confirmed(full, requirement_id, stage_id, codebase_id)
            except Exception as e:
                logger.warning(f"跨阶段已确认项对齐失败（按原文继续）: {e}")
            if full:
                acceptance = await self._effective_acceptance(stage, requirement_id)
                if acceptance:
                    # 构建 / 测试等客观验证的结果作为硬证据喂给反思（仅对应阶段有值，其余阶段为空）。
                    # 例如构建/编译失败、或自动化测试未通过时，反思必须把对应的验收标准判定为未满足。
                    verifications = self._objective_verifications_for_reflection(codebase_id)
                    async for ev in self._reflect_on_acceptance(
                            stage, requirement_id, full, acceptance,
                            stage_provider, stage_model, verifications=verifications):
                        et = ev.get("type", "content")
                        if et == "content":
                            # 反思 Markdown：仅进控制台实时展示，不计入草稿 full
                            yield self._render_run_chunk(ev)
                        elif et == "usage":
                            _acc_usage(usage_acc, ev)
                        elif et == "reflection_result":
                            # 本轮反思结论随事件流返回（不再读单例属性）：同一阶段的多系统
                            # 可并行运行，实例属性会被并发运行互相覆盖。
                            reflection = ev.get("data")
                        else:
                            # notice 等过程事件：透传前端展示
                            yield ev
        except Exception as e:
            # 不可恢复的前置错误（缺 design / 缺代码库 / 缺 claude CLI 等）
            # 不应保存为可确认草稿，避免误导人工确认一个失败的阶段。
            logger.error(f"阶段 {stage_id} 执行失败: {e}", exc_info=True)
            yield {"type": "banner", "text": f"❌ 阶段执行失败（未保存草稿）：{e}"}
            full = ""
        finally:
            logger.warning(f"[diag] finally full 类型={type(full).__name__} 长度={len(full) if isinstance(full, str) else 'n/a'} 落库={'Y' if full else 'N'}")
            if full:
                # 迭代版本号：首次运行（之前无任何产出）→ V1.0（minor=0）；
                # 重跑（已有 draft/confirmed 产出）→ minor 递增（V1.1、V1.2…），
                # 供下载文件名区分同一阶段的多次迭代。
                # 按 (需求, 阶段, 系统) 读取本系统既有产出，决定版本号是否递增
                st = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
                had_output = bool(st.get("draft_content") or st.get("confirmed_content"))
                new_minor = (st.get("minor_version", 0) + 1) if had_output else 0
                # 反思闭环：迭代计数。修复性重跑（fix_mode=reflection_fix）+1；全新重跑归零。
                prev_iter = st.get(ITERATION_KEY, 0) or 0
                new_iteration = (prev_iter + 1) if fix_mode == "reflection_fix" else 0
                # build 阶段（执行器直接改码）把检测到的变更文件随草稿一并持久化，
                # 供前端以「变更文件清单」替代全量构建文档展示。
                changed_files = self._build_changes_by_cb.get(codebase_id or "")
                # build 阶段（执行器直接改码）把「本地构建/编译验证」的客观结果随草稿一并持久化，
                # 供前端展示客观验证证据、并喂给运行后反思作为硬事实。
                build_check = self._build_check_by_cb.get(codebase_id or "")
                # test 阶段把「自动化测试验证」的客观结果随草稿一并持久化（与 build_check 同构）。
                test_check = self._test_check_by_cb.get(codebase_id or "")
                # ---- 缺章自愈环（第三批）：本次为 section_fill 时，把 LLM 补写产出按锚点
                # 合并回既有正文（仅抽取缺失章节、绝不改动其余内容），再复检；通过则入库，
                # 仍缺则停止自愈（SECTION_FILL_KEY 置位，最多 1 次）转人工。 ----
                section_fill_applied = False
                if fix_mode == "section_fill" and section_fill_original is not None:
                    merged = self._merge_fill(section_fill_original, full, section_fill_missing)
                    reval = validate_required_sections(stage, merged)
                    still = [r for r in reval if not r["ok"]]
                    if still:
                        yield {
                            "type": "notice",
                            "text": (f"\n⚠️ 自动补章后仍有 {len(still)} 项章节未达标"
                                     f"（{', '.join(r['id'] for r in still)}），已停止自愈（每阶段最多 1 次），请人工补写。\n"),
                        }
                    else:
                        yield {
                            "type": "notice",
                            "text": "\n✅ 自动补章完成，缺失章节已合并入产出并通过结构校验。\n",
                        }
                    full = merged
                    section_fill_applied = True
                try:
                    await self.state.save_draft(
                        requirement_id, stage_id, full,
                        minor_version=new_minor, changed_files=changed_files,
                        build_check=build_check, test_check=test_check, reflection=reflection,
                        # 反思闭环：迭代计数与产出来源标记（run_stage 计算后透传）
                        iteration=new_iteration, fix_mode=(fix_mode or "run"),
                        # 缺章自愈标记：已执行过一次自动补章（最多 1 次），禁止二次自愈
                        section_fill_applied=section_fill_applied,
                        # 记录本次产出所基于的代码库（系统），供前端按系统维度展示进度
                        codebase_id=codebase_id)
                    logger.warning("[diag] save_draft 成功 落库长度=%d", len(full))
                except Exception as _save_err:
                    # D1: 兜底捕获落库异常——此前 save_draft 在 finally 中直接 await，
                    # 一旦抛错会冒泡出 finally 而不留痕，导致「有产出却查不到草稿」难定位。
                    logger.warning("[diag] save_draft 异常: %r", _save_err)
                    yield {"type": "banner", "text": f"❌ 草稿落库失败：{_save_err}"}
                # 记录本次运行的 token 消耗（累加到该阶段的累计值，供看板展示）
                # 单独兜底：统计写库失败绝不能污染「草稿已保存」这一既成事实——
                # 此前它与 save_draft 同在 finally 且无保护，一旦抛错会冒泡出 finally，
                # 草稿明明已入库、前端却只看得到断流，误判成「跑完没产出」。
                try:
                    await self._record_token_usage(requirement_id, stage_id, usage_acc,
                                                   codebase_id=codebase_id)
                except Exception as _usage_err:
                    logger.warning("[diag] token 统计写入失败（不影响草稿）: %r", _usage_err)
                # 注意：重跑到「草稿」阶段不再向下游传播 stale——下游输入取自上游的
                # 「已确认」内容，上游仅草稿变更不影响下游输入；待上游「确认（定稿）」时
                # 再由 confirm_stage 标记下游，避免每次草稿重跑误打扰。
                yield {"type": "banner", "text":
                       f"✅ 阶段 `{stage_id}` 产出已保存为草稿（draft），请在右侧审阅后点击「确认」解锁下一阶段。"}

                # ---- F7 分级自动修复（G1）：本轮反思存在「格式类」未达标项且策略允许时，
                # 自动发起一次修复性重跑（受 max_auto_fix 上限约束；已停滞则停下交人工）。
                # 递归复用 run_stage(fix_mode="reflection_fix")，所有事件经本生成器一并吐出，
                # 与前端既有 SSE 通道一致（不新开会话、不破坏 running 状态机）。----
                saved_state = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
                stalled = bool(saved_state.get(REFLECTION_STALLED_KEY))
                # 缺章自愈（section_fill）本身不级联触发反思自动修复，避免两轮自动运行叠加、违背「最多 1 次」预期
                should, why = self._auto_fix_decision(
                    stage_id, reflection, stalled, auto_fix_depth) if fix_mode != "section_fill" else (False, "section_fill 不级联反思自动修复")
                if should:
                    max_auto = self.reflection_policy(stage_id).get("max_auto_fix")
                    n_unmet = len([i for i in (reflection.get("items") or []) if not i.get("met")])
                    yield {
                        "type": "notice",
                        "text": (
                            f"\n🔁 检测到 {n_unmet} 条格式类验收缺陷，自动修复重跑"
                            f"（第 {auto_fix_depth + 1}/{max_auto} 次）…\n"
                        ),
                    }
                    async for ev in self.run_stage(
                        stage_id, requirement_id,
                        provider=provider, model=model, mode=mode, shell_cli=shell_cli,
                        codebase_id=codebase_id,
                        fix_mode="reflection_fix", auto_fix_depth=auto_fix_depth + 1,
                    ):
                        yield ev
            else:
                yield {"type": "banner", "text": "⚠️ 阶段未产生有效产出（或执行失败），未保存可确认草稿。"}
