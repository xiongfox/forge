"""forge · 阶段确认门 / 人工确认 / stale 标记。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.stages / self.stage_order / self.state）由主类 __init__ 设置，
跨关注点方法（get_upstream_pending / get_own_pending / mark_downstream_stale）经 self 调用。
"""

import logging
from datetime import datetime
from typing import Dict, Any, Optional, List

from .stage_config import (BUILD_STAGE_ID, LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID,
                            RESEARCH_SECTIONS_KEY, REFLECTION_GATE_KEY, REFLECTION_STALE_KEY)
from .stage_sections import validate_required_sections
from .stage_store import _sys_suffix

logger = logging.getLogger(__name__)


class UpstreamPendingError(ValueError):
    """确认阶段门禁：其上游阶段仍存在未确认的待确认事项，阻止确认。

    上游（input_doc_types）产出中尚有 `- [ ]` 未勾选项即确认本阶段，等于把尚未
    拍板的输入固化进下游流水线；须先在对应上游阶段逐项确认后再确认本阶段。
    （与运行门禁 _pending_from_inputs 对称：运行查上游已确认产出，确认门禁查
    上游当前工作副本——draft 优先，覆盖「上游确认后被人工编辑又产生新待确认项」的场景。）

    pending: {上游阶段 id: {"name": 阶段名, "items": [待确认事项 dict, ...]}}
    """

    def __init__(self, pending: Dict[str, Dict[str, Any]]):
        self.pending = pending
        parts = [
            f"{info.get('name') or sid}（{sid}）尚有 {len(info.get('items') or [])} 项待确认"
            for sid, info in pending.items()
        ]
        super().__init__(
            "上一阶段待确认事项未全部确认：" + "；".join(parts) + "。请先逐项确认后再确认本阶段"
        )


class StageGateMixin:
    """确认门校验、人工确认、下游/stale 标记。"""

    # ============ 确认门校验 ============
    async def check_gate(self, requirement_id: str, stage_id: str,
                         states: Dict[str, Dict[str, Any]] = None,
                         codebase_id: str = None,
                         pipeline: Dict[str, Any] = None) -> Dict[str, object]:
        """运行前校验：同系统（codebase_id）的上游阶段必须 confirmed。返回 {ok, missing:[...]}。

        多代码库下阶段按系统独立产出，门禁也按系统判定：运行 / 确认「(阶段, 系统)」时，
        只看同一系统上游是否已确认，不会因其它系统的上游未确认而误拦本系统。

        states: 可选，已预取的「聚焦系统」阶段状态（key=stage_id）。批量接口
        （如 /api/stages）一次性取好后透传，避免每个阶段各自再 list_states 一次
        （原实现在 check_gate 内重复全量拉取，阶段总览形成 N+1 读放大）。
        未传入时回退到按需求 + 系统取一次（list_states_for_system，含无系统共享记录兜底）。
        """
        # 有效管道：被停用 / 不存在的上游「透明通过」——需求不需要调研时，
        # plan 不应因 research 未确认而被永久卡住。调用方可传入已算好的 pipeline
        # （如 /api/stages 批量遍历），避免逐阶段重复读库形成 N+1。
        eff = pipeline or await self.effective_pipeline(requirement_id)
        active = eff["stages"]
        # 用有效定义（依赖已按编排顺序推导）而非 catalog 定义做门禁：
        # 改序 / 停用 / 插入自定义阶段后，前置关系自动跟着变。
        # 禁止回落 catalog 的第二份依赖：阶段不在有效管道（停用 / 已删除）时
        # 透明通过，绝不拿 get_stage() 里那份「无需求上下文的兜底依赖」做门禁。
        stage = active.get(stage_id)
        if stage is None:
            return {"ok": True, "missing": []}
        missing = []
        if states is None:
            states = await self.state.list_states_for_system(requirement_id, codebase_id)
        for up in stage.get("input_doc_types", []):
            if up not in active:
                continue
            st = states.get(up)
            if not self.state.is_confirmed(st):
                missing.append(up)
        return {"ok": len(missing) == 0, "missing": missing}

    # ============ 人工确认（含「未运行直接确认」） ============
    @staticmethod
    def allows_confirm_without_run(stage: dict) -> bool:
        """该阶段是否允许「未在 forge 内运行也可人工确认」（sdlc.yaml: confirm_without_run）。

        典型场景是 build：代码修改可能通过外部工具（使用者自有的 Claude Code 会话 / IDE）完成，
        从未在 forge 里跑过，但人工确认门不应因此被卡住。
        """
        return bool(stage.get("confirm_without_run"))

    async def get_upstream_pending(self, requirement_id: str, stage_id: str,
                                   codebase_id: str = None,
                                   pipeline: Dict[str, Any] = None) -> Dict[str, Dict[str, Any]]:
        """收集「同系统」上游阶段（input_doc_types）仍未确认的待确认事项。

        多代码库下各系统产出独立，故上游待确认项按系统维度收集：确认「(阶段, 系统)」
        时只看同一系统的上游，不被其它系统的待确认项误拦。

        口径与看板 pending_items 一致：draft_content 优先，否则 confirmed_content
        （上游被人工编辑后回到 draft，其新产生的待确认项同样会拦截下游确认）。
        返回 {上游阶段 id: {"name": 阶段名, "items": [事项 dict, ...]}}，
        只含有未确认项的上游；无上游（如首个阶段）或全部已确认时返回 {}。
        """
        result: Dict[str, Dict[str, Any]] = {}
        # 一次取全量（key = (stage_id, codebase_id)），避免逐上游 get_state 的 N+1 读
        all_states = await self.state.list_states(requirement_id)
        cb = codebase_id or ""
        # 停用 / 不存在的上游不参与待确认项收集（与 check_gate 透明跳过的口径一致）
        eff = pipeline or await self.effective_pipeline(requirement_id)
        active = eff["stages"]
        # 依赖按编排顺序推导后的有效定义（与 check_gate 同源）
        # 同 check_gate：禁止回落 catalog 的第二份依赖。
        stage = active.get(stage_id)
        if stage is None:
            return result
        for up in stage.get("input_doc_types", []):
            if up not in active:
                continue
            try:
                up_stage = self.get_stage(up)   # 内置 catalog 或自定义阶段缓存
            except KeyError:
                continue
            # 本系统独立记录优先，否则回落「无系统」共享记录（向后兼容升级前数据）。
            # _sys_suffix 兜底：历史文件记录的键可能只有文件名短后缀，与完整 id 对不上。
            st = (all_states.get((up, cb))
                  or (all_states.get((up, _sys_suffix(cb))) if cb else None)
                  or (all_states.get((up, "")) if cb else None)
                  or {})
            content = st.get("draft_content") or st.get("confirmed_content") or ""
            items = self.extract_pending_items(content)
            if items:
                # 与 get_own_pending 同口径：指向已删除台账条目的「契约修订：[C-x]」
                # 已无处置对象，不该继续把下游堵住（台账是动态的，清单一并动态）。
                items = await self._filter_stale_ledger_items(requirement_id, items)
            if items:
                result[up] = {"name": up_stage.get("label") or up_stage.get("name", up), "items": items}
        return result

    async def check_reflection_gate(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None) -> Dict[str, Any]:
        """验收反思确认门（F3 · P1/G2）：确认前检查反思是否过期 / 是否仍有未达标项。

        返回 {ok, blocked_by, items, suggestions, stale}：
        - reflection_stale=true（产出被人工编辑）→ 拦截（blocked_by=reflection_stale），
          应引导用户先 re-reflect；
        - reflection_policy.gate_on_confirm=true 且存在 unmet 项 → 拦截
          （blocked_by=reflection_unmet），unmet 条目与 suggestions 随门禁返回；
        - confirm_without_run 阶段（build 外部完成）无 reflection → 不拦截（尊重现状）。
        与既有 interaction/section 门禁并列、互不替代。豁免由 confirm_stage 用 exempt_reason 处理。
        """
        # 阶段定义与策略都取有效管道：自定义阶段的 reflection_policy 不再被
        # 「只读 catalog」静默丢弃成全局默认值。
        stage = await self.effective_stage(requirement_id, stage_id)
        policy = self.reflection_policy(stage_id, stage=stage)
        state = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        reflection = state.get("reflection")
        # 1) 反思过期：产出被人工编辑后，旧的反思结论已不代表当前产出 → 拦截并引导 re-reflect
        if state.get(REFLECTION_STALE_KEY):
            return {
                "ok": False, "blocked_by": "reflection_stale", "stale": True,
                "items": [{"text": "产出已被人工编辑，反思结果过期。请先点「重新反思」，或重新运行本阶段后再确认。"}],
                "suggestions": [],
            }
        # 2) 反思质量：开启 gate_on_confirm 且存在未达标项 → 拦截（带豁免逃生口）
        if policy.get("gate_on_confirm") and reflection:
            unmet = [it for it in (reflection.get("items") or []) if not it.get("met")]
            if unmet:
                return {
                    "ok": False, "blocked_by": "reflection_unmet", "stale": False,
                    "items": [
                        {"criterion": it.get("criterion", ""), "comment": it.get("comment", "")}
                        for it in unmet
                    ],
                    "suggestions": reflection.get("suggestions") or [],
                }
        return {"ok": True}

    async def confirm_stage(self, requirement_id: str, stage_id: str, by: str = None,
                            allow_without_run: bool = False,
                            codebase_id: str = None,
                            exempt_reason: str = None) -> Dict[str, Any]:
        """人工确认某阶段：draft 固化为 confirmed，解锁下游。

        确认门（前置）：
        1) 上一阶段（全部上游 input_doc_types）的待确认事项必须已全部确认；
        2) **本阶段自身**的待确认事项也必须已全部确认（目前仅 review：评审范围 4 要素
           + 产出中的待确认项）。自身事项没确认就确认整个阶段，等于把未拍板的范围 /
           决策直接固化，下游会拿它当既定事实。
        任一不满足即抛 UpstreamPendingError——结构化清单由调用方转为 409。

        常规路径（有 draft_content）：委托 state.confirm 固化。
        未运行路径（无 draft_content）：仅当 allow_without_run=True 且该阶段在 sdlc.yaml
        配置了 confirm_without_run 时放行——使用者可能已通过外部工具完成本阶段工作。
        此时合成一份占位确认产出，如实记录「外部完成」事实（不虚构任何过程细节），
        供下游阶段读取与界面展示；状态仍为 confirmed，解锁下游的语义不变。
        """
        # 有效管道预热：把该需求的自定义阶段注册进实例缓存，使后续同步的
        # get_stage(stage_id) / 章节契约 / 反思策略都能读到自定义定义；
        # 同时拦截「确认一个已停用阶段」这种状态倒挂。
        eff = await self.effective_pipeline(requirement_id)
        if stage_id not in eff["stages"]:
            raise ValueError(
                f"阶段 {stage_id} 不在当前需求的有效管道中（已停用或不存在），无法确认。")
        # 用有效定义：章节契约 / 反思策略等沿用原有字段，上游依赖取「按编排顺序」推导结果
        stage = eff["stages"][stage_id]
        # 确认门：上游 + 本阶段自身的待确认事项未全部确认 → 拦截（结构化清单由调用方转为 409）
        pending = await self.get_upstream_pending(requirement_id, stage_id, codebase_id,
                                                  pipeline=eff)
        own_pending = await self.get_own_pending(requirement_id, stage_id, codebase_id)
        if own_pending:
            pending[stage_id] = {"name": stage.get("label") or stage.get("name", stage_id), "items": own_pending}
        # research 产出格式门禁（把验收标准变成可执行检查）：绑定多代码库时，research 必须
        # 交付「跨代码库数据交互」专章 + `接口/事件 | 对端系统 | 契约要点` 表格。否则台账拿不到
        # 素材、下游 Plan/Design 无契约可对齐，而阶段却照样能确认——验收条款等于纸面文字。
        # 只在多库 + 台账启用 + 开关开启时生效，单库需求零感知。
        if stage_id == self.ledger_source_stage():
            fmt = await self.check_research_interaction_format(requirement_id, codebase_id)
            if not fmt.get("ok"):
                pending[LEDGER_RESEARCH_FORMAT_KEY] = {
                    "name": "研究产出的跨代码库交互清单",
                    "items": [{"text": s} for s in (fmt.get("issues") or [])],
                    "issues": fmt.get("issues") or [],
                }
        # 跨系统交互契约台账门禁：消费阶段在本系统尚有未闭环契约条目时，不允许确认——
        # 确认即把基于未拍板契约的产出固化进下游。与运行门禁（run_stage）同款开关。
        ledger_gate = await self.check_ledger_gate(requirement_id, stage_id, codebase_id)
        if not ledger_gate["ok"]:
            pending[LEDGER_STAGE_ID] = {
                "name": "跨系统交互契约", "items": ledger_gate["items"],
                # 结构化条目清单：服务端据此返回 {blocked_by:"interaction_ledger", entries:[...]}
                "entries": ledger_gate.get("entries") or [],
                # 台账已被清空且未重建：条目为空但门禁仍要拦，前端按 reason 提示「先重建」
                "cleared": ledger_gate.get("cleared") or False,
                "reason": ledger_gate.get("reason") or "",
            }
        # 章节契约（section contract，确定性结构校验）：本阶段在 sdlc.yaml 声明了
        # required_sections 时，确认前校验必备章节是否齐备（标题命中 / 表格形态 /
        # 关键判定词）。缺章即拦截，给出「缺哪章、怎么补」的精确 guidance——与
        # research_interaction_format 门禁并列、互不替代（后者查得更深：方向/证据）。
        # 无声明 / 未绑定 / 解析异常一律放行（见 stage_sections.validate_required_sections 降级）。
        if stage.get("required_sections"):
            sec_state = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            sec_content = sec_state.get("draft_content") or sec_state.get("confirmed_content") or ""
            sec_results = validate_required_sections(stage, sec_content)
            failed = [r for r in sec_results if not r["ok"]]
            if failed:
                pending[RESEARCH_SECTIONS_KEY] = {
                    "name": "章节契约（必备章节）",
                    "items": [{"text": r["guidance"]} for r in failed],
                    # 结构化条目清单：服务端据此返回 {blocked_by:"research_sections", entries:[...]}
                    # kind：missing=纯缺章（可自动补写）/ malformed=有标题但形态不符（转人工）
                    "entries": [{"section_id": r["id"], "guidance": r["guidance"], "kind": r.get("kind")}
                                for r in failed],
                }
        # 反思闭环确认门（F3）：反思过期 / 反思质量未达标（unmet>0）时拦截确认，带豁免逃生口。
        # 与 interaction/section 门禁并列、互不替代；豁免只解「反思域」这一条，其余阻塞仍照常拦截。
        refl_gate = await self.check_reflection_gate(requirement_id, stage_id, codebase_id)
        if not refl_gate["ok"]:
            pending[REFLECTION_GATE_KEY] = {
                "name": "验收反思",
                "blocked_by": refl_gate["blocked_by"],
                "stale": refl_gate.get("stale", False),
                "items": refl_gate.get("items") or [],
                "suggestions": refl_gate.get("suggestions") or [],
            }
        # 豁免逃生口：携带非空 exempt_reason 且仅「反思域」阻塞时，放行并留痕带责确认；
        # 若仍有其它阻塞（上游待确认 / 台账 / 章节），豁免不生效，照常 409。
        used_exempt = False
        exemptions = None
        exempt_val = (exempt_reason or "").strip()
        if exempt_val and REFLECTION_GATE_KEY in pending:
            refl_block = pending[REFLECTION_GATE_KEY]
            other_blocks = {k: v for k, v in pending.items() if k != REFLECTION_GATE_KEY}
            if not other_blocks:
                pending.pop(REFLECTION_GATE_KEY, None)
                used_exempt = True
                exemptions = {
                    "reason": exempt_val,
                    "unmet_snapshot": [
                        {"criterion": it.get("criterion"), "comment": it.get("comment")}
                        for it in (refl_block.get("items") or [])
                    ],
                    "by": by or "human",
                    "at": datetime.now().isoformat(),
                }
        if pending:
            raise UpstreamPendingError(pending)
        # 上游阶段状态门禁（构建阶段专属，与前端 buildUpstreamGate 同款）：
        # build 的确认 / 重新确认 / 外部直接确认，一律要求上游（设计阶段）已确认
        # （确定或重新确定）——构建产出以设计定稿为前提。运行门禁（check_gate）早已
        # 覆盖 build 的运行 / 重新运行；此处补齐确认侧。confirm_without_run 的外部
        # 完成路径同样不豁免：未确认设计就确认构建属于状态倒挂。
        if stage_id == BUILD_STAGE_ID:
            states = await self.state.list_states_for_system(requirement_id, codebase_id)
            # 与 check_gate 同口径：停用的上游透明跳过，否则「需求不需要设计」时
            # 构建永远无法确认。
            active = (await self.effective_pipeline(requirement_id))["stages"]
            unconfirmed = [
                up for up in stage.get("input_doc_types", [])
                if up in active and not self.state.is_confirmed(states.get(up))
            ]
            if unconfirmed:
                names = "、".join(
                    (active.get(up) or {}).get("label") or (active.get(up) or {}).get("name", up)
                    for up in unconfirmed
                )
                raise ValueError(
                    f"上游阶段尚未确认：{names}。请先在对应阶段卡片点「确认」"
                    "（设计阶段确定或重新确定）后，再确认构建阶段。"
                )
        # 按 (需求, 阶段, 系统) 主键定位本系统的产出（多系统各自独立确认）
        state = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        if state.get("draft_content"):
            res = await self.state.confirm(requirement_id, stage_id, by, codebase_id=codebase_id,
                                          confirm_exemptions=exemptions)
            # 定稿：本系统已确认内容变更 → 本系统下游应基于最新产出重审（防过期）
            await self.mark_downstream_stale(requirement_id, stage_id, codebase_id)
            await self._ingest_ledger_if_source(requirement_id, stage_id, codebase_id)
            return res
        if not (allow_without_run and self.allows_confirm_without_run(stage)):
            raise ValueError(f"阶段 {stage_id} 尚无 draft 产出，无法确认")
        # ---- 外部完成直接确认：合成占位产出 ----
        now = datetime.now().isoformat()
        by = by or "human"
        placeholder = (
            f"# {stage.get('name', stage_id)}\n\n"
            f"> 本阶段未在 forge 工作台内运行：使用者通过外部工具直接完成了本阶段工作，"
            f"并于 {now} 在此人工确认。\n\n"
            f"- 确认人：{by}\n"
            f"- 确认方式：外部完成后直接确认（sdlc.yaml `confirm_without_run`）\n"
        )
        state.update({
            "requirement_id": requirement_id,
            "stage_id": stage_id,
            "status": "confirmed",
            "draft_content": placeholder,
            "confirmed_content": placeholder,
            "confirmed_at": now,
            "confirmed_by": by,
            "external_confirm": True,
            "updated_at": now,
        })
        # 反思闭环：带责确认豁免留痕（见 used_exempt / exemptions 计算）
        if exemptions is not None:
            state["confirm_exemptions"] = exemptions
        else:
            state.pop("confirm_exemptions", None)
        # 清掉本阶段可能残留的「上游过期」标记（刚被确认，不再是过期下游）
        for k in ("stale", "stale_from", "stale_at"):
            state.pop(k, None)
        await self.state._persist(requirement_id, stage_id, state, codebase_id)
        # 与 run_stage / save_draft 保持一致：产出变化 → 同系统下游标记 stale
        await self.mark_downstream_stale(requirement_id, stage_id, codebase_id)
        await self._ingest_ledger_if_source(requirement_id, stage_id, codebase_id)
        logger.info(f"阶段 {stage_id} 外部完成直接确认（by={by}, codebase={codebase_id}）")
        return state

    async def _ingest_ledger_if_source(self, requirement_id: str, stage_id: str,
                                       codebase_id: str = None) -> None:
        """跨系统交互契约台账：来源阶段（默认 research）确认后解析其交互章节入账。

        只同步**本次确认的那个系统**（其余系统各自在自身确认时入账），入账失败不影响
        阶段确认本身（台账是横向增强，不能反过来阻断主流程）。
        """
        if not self.ledger_enabled() or stage_id != self.ledger_source_stage():
            return
        try:
            summary = await self.sync_ledger_from_research(requirement_id, codebase_id)
            logger.info(f"交互契约台账入账（codebase={codebase_id or '-'}）：{summary}")
        except Exception as e:
            logger.warning(f"交互契约台账入账失败（非致命, req={requirement_id}, "
                           f"codebase={codebase_id or '-'}）: {e}")

    async def _mark_state_stale(self, requirement_id: str, stage_id: str,
                                state: Dict[str, Any], codebase_id: str,
                                source: str, now: str) -> None:
        """把单条阶段状态就地标记为 stale 并落库（stale 传导的唯一底层写入口）。

        stale 只作「输入已变，需重跑 + 重确认」的提示标记，不改 status、不动 confirmed_content
        ——已确认产出的锁链由消费方（前端徽章 / 运行门禁）重新驱动，避免这里一把清空造成
        「下游突然失去上游输入」的连锁反应。
        """
        state["stale"] = True
        state["stale_from"] = source
        state["stale_at"] = now
        await self.state._persist(requirement_id, stage_id, state, codebase_id)
        logger.info(f"已标记 {stage_id} 为 stale（{source}, codebase={codebase_id or '-'}）")

    async def _mark_stages_stale(self, requirement_id: str, stage_ids: List[str],
                                 codebase_id: str = None, source: str = "interaction",
                                 from_plan: bool = False) -> int:
        """按「系统 + 阶段清单」标记 stale，返回标记数量（自 plan 起 / 指定清单共用）。

        from_plan=True 时按 `stage_order` 从 stale_from_stage（默认 plan）开始截取清单——
        契约修订只影响「按契约做事」的下游阶段，不该把作为台账来源的 research 标脏。
        """
        # 有效管道口径：顺序定制 / 阶段停用时，stale 目标也随需求变化；
        # 未定制需求 = catalog 原序，行为不变。
        eff = await self.effective_pipeline(requirement_id)
        order_ids = list(eff["order"])
        targets = list(stage_ids or [])
        if from_plan:
            start = self.ledger_stale_from_stage()
            idx = order_ids.index(start) if start in order_ids else min(1, len(order_ids))
            targets = order_ids[idx:]
        now = datetime.now().isoformat()
        states = await self.state.list_states_for_system(requirement_id, codebase_id)
        count = 0
        for sid in targets:
            # 台账是需求级共享产物，不参与「某阶段产出过期」语义（由重新入账刷新）
            if sid == LEDGER_STAGE_ID:
                continue
            st = states.get(sid)
            if not st or not (st.get("draft_content") or st.get("confirmed_content")):
                continue
            await self._mark_state_stale(requirement_id, sid, st, codebase_id, source, now)
            count += 1
        return count

    async def mark_systems_stale(self, requirement_id: str, systems: List[str],
                                 source: str = "interaction") -> int:
        """对指定系统列表标记 stale：自 plan 起（含 build / review / test）的已产出阶段。

        跨系统契约修订（含争议裁决）后调用：契约变了，对端系统基于旧契约做的规划 / 设计 /
        构建 / 评审 / 测试都需要重跑并重新确认。返回被标记的 (阶段, 系统) 数量。
        """
        total = 0
        for cb in [s for s in (systems or []) if s]:
            try:
                total += await self._mark_stages_stale(
                    requirement_id, [], codebase_id=cb, source=source, from_plan=True)
            except Exception as e:
                logger.warning(f"标记系统 {cb} 下游 stale 失败（req={requirement_id}）: {e}")
        return total

    async def mark_downstream_stale(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None):
        """某系统（codebase_id）某阶段产出变化（重跑 / 人工编辑）后，把该系统所有
        下游阶段标记为 stale，提示人工「上游已变更，需重新运行并再次确认」。

        多代码库下各系统产出独立，stale 只在同一系统内向下传导——A 系统重跑设计
        不会让 B 系统的构建产出变脏（二者输入本就不同）。
        """
        # 反向依赖图：下游 = 传递依赖本阶段的「仍生效」阶段（由 input_doc_types 推导）。
        # 相比旧的「按 order 索引切片」，天然支持自定义顺序 / 停用阶段 / 分支 DAG，
        # 且不会把停用阶段的产出标脏。未定制需求与旧行为等价。
        eff = await self.effective_pipeline(requirement_id)
        downstream = self.downstream_ids(eff["stages"], eff["order"], stage_id)
        if stage_id not in eff["stages"]:
            return
        now = datetime.now().isoformat()
        for down in downstream:
            st = await self.state.get_state(requirement_id, down, codebase_id)
            # 只标记已有产出（draft/confirmed）的下游；纯 pending 无意义。
            # 注意：get_state 含「无系统共享记录」兜底，若该阶段尚未按系统拆分，
            # 这里会把共享记录标脏——符合预期（共享记录即本系统当前展示的产出）。
            if st and (st.get("draft_content") or st.get("confirmed_content")):
                await self._mark_state_stale(requirement_id, down, st, codebase_id, stage_id, now)

    async def mark_all_stages_stale(self, requirement_id: str, source: str,
                                    codebase_id: str = None) -> int:
        """需求文档或代码库绑定变更后，把「已执行」阶段（有 draft/confirmed 产出）
        标记为 stale，提示人工「输入已变更，需重新运行并再次确认」。

        source ∈ {'requirement', 'codebase'}，记录到 stale_from 以便前端给出针对性提示。
        与 mark_downstream_stale 同口径：只标记已有产出的阶段（纯 pending 无意义）；
        stale 仅作「需要重跑+重确认」的提示标记，不改变 status（已确认阶段重跑时
        save_draft 会清掉本阶段 stale、confirm_stage 会再向下游传播 stale）。

        codebase_id：
        - 传入 → 只标记该系统各阶段的独立产出（代码库绑定变更：只影响这个库）；
        - 不传 → 标记本需求全部 (阶段, 系统) 记录（需求文档变更：影响所有系统）。

        返回被标记的阶段数量。
        """
        now = datetime.now().isoformat()
        count = 0
        cb_filter = codebase_id or ""
        # 只标「仍生效」的阶段：已停用 / 已删除自定义阶段的遗留产出不该被
        # 全量扫描误标脏（它与当前管道无关，也不该继续影响进度口径）。
        eff = await self.effective_pipeline(requirement_id)
        active_ids = set(eff["order"])
        all_states = await self.state.list_states(requirement_id)
        for (sid, key_cb), st in all_states.items():
            # 台账是需求级共享产物，不参与「某阶段产出过期」语义（它由 research 重新入账刷新）
            if sid == LEDGER_STAGE_ID or sid not in active_ids:
                continue
            if cb_filter and key_cb != cb_filter:
                continue
            # 仅当该阶段确已执行过（有产出）才标记：需求/代码库变了，这些产出都是基于
            # 旧输入生成的，全部需要重跑并重新确认；纯 pending（未跑过）无需提示。
            if st and (st.get("draft_content") or st.get("confirmed_content")):
                await self._mark_state_stale(requirement_id, sid, st, key_cb or None, source, now)
                count += 1
        return count

    async def reconcile_pipeline_stale(
        self, requirement_id: str,
        before_stages: Dict[str, Dict[str, Any]],
        source: str = "pipeline",
    ) -> int:
        """流程结构变更（改序 / 启停 / 增删自定义阶段）后重算受影响阶段的 stale。

        stale 是落在 stage_states 上的字段，原本只有「产出变化」才写；结构变更
        本身不写，于是停用期间下游残留的脏不清、重新启用后该补的脏不补、
        插入阶段后下游也不会重审。这里按「变更前后上游集合是否一致」精确补写，
        覆盖全部系统维度；未产出过的阶段不标脏（与既有口径一致）。
        """
        eff = await self.effective_pipeline(requirement_id)
        after = eff["stages"]
        changed: set = set()
        for sid, st in after.items():
            new_ups = list(st.get("input_doc_types") or [])
            old_ups = list((before_stages.get(sid) or {}).get("input_doc_types") or [])
            if sid not in before_stages or new_ups != old_ups:
                changed.add(sid)
        if not changed:
            return 0
        now = datetime.now().isoformat()
        all_states = await self.state.list_states(requirement_id)
        count = 0
        for (sid, key_cb), st in all_states.items():
            if sid not in changed or sid == LEDGER_STAGE_ID:
                continue
            if not (st.get("draft_content") or st.get("confirmed_content")):
                continue
            await self._mark_state_stale(requirement_id, sid, st, key_cb or None,
                                         source, now)
            count += 1
        return count
