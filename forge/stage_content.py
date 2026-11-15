"""forge · 上下文构造（需求/代码库内容聚合）与阶段引用注入薄封装。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state / self.forge_db）由主类 __init__ 设置。仓库扫描纯函数见 stage_repo。
"""

import re
from pathlib import Path
from typing import Dict, Any, List, Optional

from .stage_references import (
    build_requirement_references_block,
    build_doc_references_block,
)
from .stage_constants import _BRANCH_STOP
from .stage_config import CONFIRM_EXEMPTIONS_KEY


class StageContentMixin:
    """需求内容、代码库上下文、已确认上游输入加载，以及引用块注入。"""

    # ============ 上下文构造 ============
    async def _requirement_content(self, requirement_id: str) -> str:
        requirement = await self.forge_db.get_requirement(requirement_id)
        if requirement:
            return f"## 需求: {requirement.get('name', '')}\n\n{requirement.get('content', '')}"
        return f"未找到需求 {requirement_id}"

    def _repo_budget(self, provider: str = None, cli: bool = False) -> Optional[int]:
        """按当前运行路径所用模型的窗口反算「代码库现状」注入预算（字符）。

        - cli=True（执行器 / Claude Code）：还要扣掉 CLI 固有开销（tools schema 等约 17k
          tokens）与 max_output_tokens，可用空间极小 → 预算会被压到下限。
        - cli=False（自研路径）：扣掉 max_tokens 的生成预留。
        - 供应商未配置 context_limit（云模型窗口足够大）→ 返回 None，沿用历史注入量。

        返回值一路透传到 ``_repo_summary(budget_chars=...)``，是「注入量随窗口缩放」的唯一入口。
        """
        try:
            # get_provider(None) 内部会回落 default_provider，与 run_agent_stream 的解析一致
            p = self.llm.get_provider(provider)
        except Exception:
            p = None
        if not p:
            return None
        if cli:
            from .runners.common import (
                CLI_FIXED_OVERHEAD_TOKENS, DEFAULT_CLI_MAX_OUTPUT_TOKENS,
            )
            output = int(p.get("max_output_tokens") or DEFAULT_CLI_MAX_OUTPUT_TOKENS)
            overhead = CLI_FIXED_OVERHEAD_TOKENS
        else:
            output = int(p.get("max_tokens") or 16384)
            overhead = 0
        return self._repo_context_budget(
            p.get("context_limit"), output_tokens=output, fixed_overhead_tokens=overhead)

    @staticmethod
    def _scope_boundary_block(included: List[dict], excluded: List[dict]) -> str:
        """「本次调研代码库范围」声明块（未注入系统禁止下结论）。

        为什么需要显式声明：模型无法区分「这个系统里确实没有」和「这个系统的代码我根本没看到」。
        按系统推进（filter_ids 只含一个系统）时，上下文里只有该系统的目录树与源码，而需求本身
        天然横跨多个系统——于是模型会把「没看到」当成「不存在」，输出「对端缺字段 / 需新增接口」
        这类会直接误导 Plan / Design 的缺口结论（实测：只扫支付系统，却判定订单系统的支付方式
        映射缺失，而订单系统其实早已实现）。

        excluded 为空（本次注入了全部绑定库）时返回空串，不产生任何副作用。
        included 为空（filter_ids 指向了不存在的绑定）时同样返回空串，交由调用方
        走「未绑定代码库」的兜底提示，避免凭空生成一个没有主体的范围声明。
        """
        if not excluded or not included:
            return ""
        inc = "、".join(f"「{b.get('name') or '未命名'}」" for b in included) or "（无）"
        exc = "、".join(f"「{b.get('name') or '未命名'}」" for b in excluded)
        return (
            "## 本次调研的代码库范围（强约束，违反即视为产出不合格）\n"
            f"- 本次**只注入并允许判定**以下代码库：{inc}。\n"
            f"- 本需求还绑定了{exc}，但本次**未注入其代码**（没有目录结构、源码、README）。\n"
            f"- 因此任何关于{exc}的「是否已实现 / 有无缺口 / 字段是否映射 / 接口是否存在」"
            "结论都属于**无代码依据的推测**，只能标注为「⚠️ 未验证（本次未调研该系统的代码）」：\n"
            "  · 不得写入「需求功能点 ↔ 现有实现对照表」的判定列（直接复用 / 需改造 / 缺口）；\n"
            "  · 不得表述为「缺失 / 缺口 / 需新增 / 未实现」；\n"
            "  · 不得据此把整体可行性结论降级——本系统主体已实现即判「已实现」，对端留待其单独调研。\n"
            "- 跨代码库数据交互章节仍必须写（对端系统名称与交互关系照常列出），但契约要点中"
            "对端侧的接口 / 字段须标注「待对端调研确认」，本系统侧须给真实"
            "`证据：<相对路径>:<类名/方法>`。\n"
            "- 若某个需求功能点必须依赖未调研系统才能回答，写入「待确认事项」，"
            "说明需在对端系统中单独调研确认，而不是直接判为缺口。\n"
        )

    async def _codebase_str(self, requirement_id: str, requirement_text: str = None,
                           filter_ids: Optional[List[str]] = None,
                           repo_budget_chars: Optional[int] = None) -> str:
        """构造注入给 LLM 的代码库上下文。

        来源：forge 绑定（requirement_codebases 表，可多个）——git 地址 / 分支 /
        可选本地路径（local_path 有真实目录时，递归抽取目录结构 + README 摘要 +
        与需求相关的关键源码片段，供调研/规划/设计阶段做「现状分析」与「已实现」判定）。

        filter_ids：可选，仅注入指定代码库（按绑定 id）。前端胶囊系统条选中某一「系统」
        后运行阶段时传入，使 research/plan/design 聚焦该代码库、而非跨库合一。缺省为全部。
        repo_budget_chars：仓库现状段落的字符预算（见 ``_repo_budget``）。None = 不限制。
        """
        lines: List[str] = []
        tokens = self._requirement_tokens(requirement_text) if requirement_text else []
        # 强特征词（分支名 / 绑定名派生）：只用于圈定特征包与「已存在实现」摘要。
        # 与 tokens 分开的原因：需求正文会产出几十个泛词（pay / service / 订单…），
        # 拿它们匹配路径会把半个仓库判成「与本需求相关」，摘要随即失去辨识力。
        feature_tokens: List[str] = []
        # 特征词：除需求正文外，额外把「绑定名 / 分支名」拆成词素。
        # 典型如分支 yas-master_jpy → jpy，可让检索优先注入该特征包（已实现代码），
        # 避免被通用词命中的大文件挤占预算、导致「已实现」判定失真。
        try:
            all_binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
        except Exception:
            all_binds = []
        binds = all_binds
        if filter_ids:
            _fset = set(filter_ids)
            binds = [b for b in all_binds if b.get("id") in _fset]
        # 本次注入的系统 vs 本需求绑定但未注入的系统：后者在上下文里完全不存在，
        # 模型对它们只能靠猜。必须显式告知边界，否则会给出「订单系统侧缺字段」这类
        # 无代码依据的缺口结论（实测发生过：未扫描订单系统却判定其支付方式映射缺失）。
        _inc_ids = {b.get("id") for b in binds}
        skipped = [b for b in all_binds if b.get("id") not in _inc_ids] if filter_ids else []
        scope_block = self._scope_boundary_block(binds, skipped)
        if scope_block:
            lines.append(scope_block)

        for cb in binds:
            # 仓库根目录名（如 jy-base-oms）自身片段（base/oms）过于通用，
            # 不能作为特征信号，否则会匹配全仓、淹没真正的特征包（如 jpy）。
            _root_name = (cb.get("local_path") or "").rstrip("/").rsplit("/", 1)[-1].lower()
            for src in (cb.get("name"), cb.get("branch")):
                if not src:
                    continue
                for seg in re.split(r"[_\-/.\s]+", str(src)):
                    s = seg.lower()
                    if len(s) >= 3 and s not in _BRANCH_STOP and s not in _root_name:
                        feature_tokens.append(s)
        tokens = tokens + [t for t in feature_tokens if t not in tokens]

        got_code = False
        # 预算是给整段 {codebase} 的，不是「每个代码库各一份」：多代码库需求必须均摊，
        # 否则 2 个库就是 2 倍注入量，预算缩放形同虚设。
        _n_dirs = max(1, sum(1 for cb in binds if Path(cb.get("local_path") or "").is_dir()))
        _per_budget = int(repo_budget_chars / _n_dirs) if repo_budget_chars else None
        for cb in binds:
            lines.append(
                f"- 名称: {cb.get('name') or '未命名'}\n"
                f"  git 地址: {cb.get('git_url') or '（未填写）'}\n"
                f"  分支: {cb.get('branch') or '默认分支'}"
            )
            # 本地路径可达时，附上仓库现状素材（现状分析 / 已实现判定用）
            p = Path(cb.get("local_path") or "")
            if p.is_dir():
                lines.append(self._repo_summary(p, tokens=tokens,
                                                budget_chars=_per_budget,
                                                feature_tokens=feature_tokens))
                got_code = True

        if not lines:
            return "（未绑定代码库。规划仍可进行，但缺少现状分析依据；建议用户在「需求原文」下方绑定代码库。）"
        if not got_code:
            lines.append(
                "（注：已绑定代码库但未检测到本地代码目录，无法提供源码现状；"
                "请确认「本地代码库地址」已填写且路径有效，否则调研阶段无法判断「已实现」。）"
            )
        return "\n".join(lines)

    async def _multi_codebase_guidance(self, requirement_id: str,
                                      filter_ids: Optional[List[str]] = None) -> str:
        """跨代码库调研专项指引（多代码库需求时注入 research 提示词）。

        filter_ids：前端选中单一「系统」运行时传入。
        **关键修复（跨系统契约台账的生产前提）**：早期实现在 filter_ids 非空时直接返回空串，
        即「按系统推进」时模型完全不知道还有别的系统存在、也不会产出跨系统交互章节——
        于是「各系统 Research → 归并成契约台账」在真实使用中永远取不到素材。现在改为：
          - 需求整体绑定 ≥2 个系统时，即便本次只跑单系统，也给出**定向版本**：
            说明「本次只调研 X，但有 Y / Z」，并要求单列一章交互清单表格；
          - 未限定系统（跨库合一运行）时，给完整的多库专项指引。
        """
        try:
            all_binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
        except Exception:
            all_binds = []
        # 需求整体不足 2 个系统 → 不存在「跨系统」，无需专项指引
        if len(all_binds) < 2:
            return ""
        binds = all_binds
        scoped_single = None
        if filter_ids:
            _fset = set(filter_ids)
            binds = [b for b in all_binds if b.get("id") in _fset]
            if not binds:
                binds = all_binds
            elif len(binds) == 1:
                scoped_single = binds[0]
        names = "、".join(f"「{b.get('name') or '未命名'}」" for b in binds)

        if scoped_single is not None:
            others = [b for b in all_binds if b.get("id") != scoped_single.get("id")]
            other_names = "、".join(f"「{b.get('name') or '未命名'}」" for b in others)
            return (
                "# 跨系统交互专项（本次调研聚焦单一系统，但本需求共绑定 "
                + str(len(all_binds)) + " 个系统）\n"
                f"本次只调研「{scoped_single.get('name') or '未命名'}」这一个系统的代码事实；"
                f"但本需求还绑定了{other_names}，系统之间必然存在数据交互——"
                "这部分是本阶段**必须交付**的内容（后续会与对端系统的调研结果合并成"
                "「跨系统交互契约台账」，供 Plan / Design 共用对齐）：\n\n"
                "1. 请在报告中**单列一章**，标题使用「跨代码库数据交互」"
                "（其中给出跨系统业务流的文字说明 + 交互清单）；\n"
                "2. 交互清单**必须用 Markdown 表格**，表头（三列，列名原样）为："
                "`接口/事件` | `对端系统` | `契约要点`；"
                "**不要**用 `数据流 | 方向 | 影响` 这类表头（缺对端系统与契约要点，系统无法解析）；\n"
                f"3. 「对端系统」列请填写上述对端系统的准确名称（{other_names}），"
                "不要写「外部系统」「上游」「下游」这类泛指；\n"
                "4. 只列与本系统相关的交互（本系统作为调用方或被调用方），"
                "每条给出触发时机、关键字段与幂等 / 补偿方式；无跨系统交互时，"
                "该章明确写「本系统无跨系统交互」并说明依据，不要省略该章；\n"
                "5. 每条**必须写明方向** `方向：调用方 → 被调方`（写在契约要点里，不要写进「对端系统」列）。"
                "方向按代码判定：Controller 所在侧是被调方，Feign / HTTP Client 所在侧是调用方；"
                "MQ 的 producer 是调用方、consumer 是被调方。**不要把「本系统做了这次调研」当成调用方**——"
                "本系统是被调用方时，方向应写成「对端 → 本系统」；\n"
                "6. 每条**必须给代码依据**：`证据：<相对路径>:<类名/方法>`，并覆盖接口定义侧与"
                "调用方 DTO / 请求体；字段名 / 类型以代码定义或参数校验逻辑为准，"
                "不得凭需求文档推测（代码里没有的字段放到「冲突识别」，不要写进契约表）。\n"
                f"7. **{other_names}的代码本次完全没有注入**：关于它们「是否已实现 / 有无缺口 / "
                "字段是否映射」的一切判断都属于无依据推测，只能标「⚠️ 未验证（本次未调研该系统）」，"
                "**不得**写成「缺失 / 缺口 / 需新增」，也**不得**进入「需求功能点 ↔ 现有实现对照表」"
                "的判定列。交互表格里对端侧的接口 / 字段标「待对端调研确认」，本系统侧照常给真实证据。\n"
            )

        return (
            "# 多代码库调研专项（已检测到本需求绑定了 "
            + str(len(all_binds))
            + " 个代码库："
            + names
            + "；本段由系统按绑定情况自动注入，单代码库时不会出现）\n"
            "本需求涉及多个代码库，调研必须按「先业务流程、后子系统代码事实」的顺序开展，"
            "且**跨代码库的数据交互是本次调研的最高优先级**：\n\n"
            "## 1. 先梳理「跨代码库的完整业务流程」（端到端，不急于钻进单仓实现）\n"
            "- 以业务动作为主线，刻画它如何跨多个系统流转：触发方 → 中间系统 → 落地系统，"
            "以及反向回执 / 补偿。\n"
            "- 用一张跨系统时序图 / 流程图呈现端到端业务流，在每条跨系统边界上标注"
            "「由谁发起、用什么方式（同步接口 / 异步消息 / 共享存储 / 定时任务）交互」。\n\n"
            "## 2. 重点厘清「代码库之间的数据交互」（本环节最高优先级，必须逐项给出代码证据）\n"
            "对每一对代码库之间的耦合点，至少覆盖以下类型，并在报告中给出**真实证据**"
            "（类名 / 方法 / 配置 / Topic 名 / 表名），不得臆测：\n"
            "- **同步接口调用**：HTTP/RPC 客户端（OpenFeign / RestTemplate / Dubbo / gRPC 的 "
            "Consumer·Stub）、对端暴露的 Controller / Provider / API；\n"
            "- **异步消息（MQ）**：生产者（send / publish）与消费者"
            "（@KafkaListener / @RocketMQMessageListener / @RabbitListener / 消费者组）、"
            "Topic / Exchange / Queue 名称、消息体关键字段；\n"
            "- **共享存储**：共用的数据库 / 表 / 缓存（Redis key 约定）/ 文件；\n"
            "- **定时同步 / 任务编排**：跨系统批处理、对账、拉取任务。\n"
            "对每个交互点给出「数据契约」：传什么字段、什么方向、什么时机、是否幂等 / 有补偿。\n"
            "**该交互清单必须单独成章（标题用「跨代码库数据交互」）并用 Markdown 表格给出**，"
            "表头（三列，列名原样）：`接口/事件` | `对端系统` | `契约要点`；"
            "**禁止**用 `数据流 | 方向 | 影响`、`接口 | 说明` 这类表头（缺对端系统与契约要点，"
            "系统解析不出条目、入账为 0），也禁止用纯文字 / 列表代替表格。"
            "本清单会被系统自动解析并入「跨系统交互契约台账」，散文式描述会导致入账失败。\n"
            "- **方向必须显式且正确**：「对端系统」列只写另一方系统，方向写在契约要点里，"
            "形如 `方向：调用方 → 被调方`。判定依据是代码：Controller 所在侧为被调方、"
            "Feign / Client 所在侧为调用方，MQ producer 为调用方、consumer 为被调方。"
            "同一对端可以出现两个方向的行（A 调 B / B 调 A），不要统一成一个方向；"
            "更不要用「谁做的调研」推断方向（本系统被调用时方向仍是「对端 → 本系统」）。\n"
            "- **字段必须有代码出处**：每条给 `证据：<相对路径>:<类名/方法>`，字段取自 DTO / "
            "请求体 / 消息体定义或参数校验逻辑（如 @NotNull / @Size / 自定义 Validator），"
            "代码里不存在的字段不得写进契约（作为需求缺口放到「冲突识别」）。\n\n"
            "## 3. 再对「涉及到的子系统」做基于代码事实的业务逻辑调研\n"
            "- 基于第 1、2 步锁定的端到端流程与交互边界，**逐个定位每个代码库中真正被本需求"
            "触及的子系统 / 模块**（入口类、关键方法、状态机 / 数据流）。\n"
            "- 对每个子系统仍以「代码事实为准」：给出真实类 / 方法 / 相对路径与证据，"
            "禁止凭空捏造；与「关联代码库现状」矛盾处必须标出。\n"
            "- 最终给出「跨系统业务流 ↔ 各子系统代码实现」对照，明确已实现 / 部分实现 / 缺失。\n\n"
            "注意：未检测到本地代码的代码库无法做代码事实调研，须在报告中明确标注缺依据，"
            "不得据此断言「已实现 / 未实现」。\n"
        )

    @staticmethod
    def _build_exemption_block(up_stage_id: str, up_name: str, exemptions: Dict[str, Any]) -> str:
        """F4 · 豁免传导：把上游「带责确认」的已知风险渲染为注入下游提示词的风险块。

        与 {interaction_ledger} 投影块同构——纯注入、不做门禁。下游阶段据此在自身
        设计 / 实现中主动规避该风险，或显式说明补偿方案。
        """
        unmet = exemptions.get("unmet_snapshot") or []
        reason = (exemptions.get("reason") or "").strip()
        if not unmet and not reason:
            return ""
        lines = [
            f"# ⚠️ 上游 {up_name}（{up_stage_id}）带责确认风险（人工已豁免）",
        ]
        for it in unmet:
            crit = it.get("criterion") or ""
            comment = f"（{it.get('comment')}）" if it.get("comment") else ""
            if crit or comment:
                lines.append(f"- 未满足：{crit}{comment}")
        if reason:
            lines.append(f"- 豁免理由：{reason}")
        lines.append(
            "要求：在设计 / 实现中主动规避上述风险，或在产出中显式说明补偿方案；"
            "不要视其为已闭环项。")
        return "\n".join(lines)

    async def _confirmed_inputs(self, requirement_id: str, stage: dict,
                                codebase_id: str = None) -> Dict[str, str]:
        """加载**同系统**上游「已确认」产出，作为下游输入（已剥离待确认事项章节，避免下游重复确认）。

        多代码库下各系统产出独立：运行「(阶段, 系统)」时只取同一系统的上游已确认内容，
        不会把 A 系统的设计文档喂给 B 系统的构建阶段。

        F4 · 豁免传导：若某上游阶段存在 `confirm_exemptions`（带责确认留痕），在其输入块
        末尾追加「已知风险」提示，供下游规避 / 补偿。
        """
        inputs = {}
        for up in stage.get("input_doc_types", []):
            content = await self.state.get_confirmed_input(requirement_id, up, codebase_id)
            if content:
                # 转换上游「待确认 / 已确认事项」章节为「已确认决策」块：下游不会把它们当
                # 新决策重复列出，同时保证用户填入的 `- 确认：<值>` 结论到达下游
                content = self.strip_pending_section(content)
            up_state = await self.state.get_state(requirement_id, up, codebase_id) or {}
            exemptions = up_state.get(CONFIRM_EXEMPTIONS_KEY)
            if exemptions:
                block = self._build_exemption_block(up, self.stages.get(up, {}).get("name", up), exemptions)
                if block:
                    content = (content or "") + "\n\n" + block
            if content:
                inputs[up] = content or f"（上游阶段 {up} 尚未确认，无法作为有效输入）"
        return inputs

    # ---- 需求级「文件引用」与阶段间文档引用（注入各阶段 prompt）----
    # 渲染逻辑已抽到 stage_references.py（纯函数，P1-D 拆分第一步），本处仅做
    # 薄封装 + 按需取需求记录（rec 可外部传入复用，见 _append_references / P0-C）。
    async def _requirement_references_block(self, requirement_id: str, rec: dict = None) -> str:
        """把需求级文件引用（外部接口 / 三方平台地址 / 参考文件）拼成「参考资料」章节。

        所有阶段共享同一份引用，模型按本阶段需要自行取用（需求点 1：在各阶段按需使用）。
        rec 可外部传入（run_stage 内取一次即可复用，见 _append_references / P0-C）。
        """
        if rec is None:
            try:
                rec = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                rec = None
        return build_requirement_references_block(rec)

    async def _doc_references_block(self, requirement_id: str, stage: dict, rec: dict = None) -> str:
        """显式声明「本阶段引用的文档」（需求点 2）：调研阶段引用需求文档，
        其余阶段引用全部上游（input_doc_types）已确认产出。
        rec 可外部传入（见 _append_references / P0-C）。"""
        if rec is None:
            try:
                rec = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                rec = None
        return build_doc_references_block(requirement_id, rec, stage)

    async def _append_references(self, prompt: str, requirement_id: str, stage: dict) -> str:
        """在渲染后的 prompt 末尾追加「本阶段引用的文档」与「参考资料」两块（按需）。

        P0-C：本阶段需求记录仅取一次，下传给两个 block 构造器，避免各自重复
        get_requirement（原实现每阶段重复读 2 次需求记录）。
        """
        try:
            rec = await self.forge_db.get_requirement(requirement_id)
        except Exception:
            rec = None
        doc_block = await self._doc_references_block(requirement_id, stage, rec)
        ref_block = await self._requirement_references_block(requirement_id, rec)
        blocks = [b for b in (doc_block, ref_block) if b]
        if not blocks:
            return prompt
        return prompt + "\n\n" + "\n\n".join(blocks) + "\n"
