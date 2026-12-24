"""已确认事项归并与单条确认。"""

import logging
import re

from datetime import datetime
from typing import (
    List,
    Dict,
    Any,
    Optional,
)
from ..code_review import REVIEW_STAGE_ID
from ..stage_config import HUMAN_CONFIRMED_ITEMS_KEY, LEDGER_STAGE_ID
from ..pending_text import HUMAN_CONFIRMED_CAP, item_main_text
from ..stage_constants import (
    _PENDING_SECTION_RE,
    _PENDING_UNCHECKED_RE,
    _PENDING_CHECKED_RE,
    _PENDING_PLAIN_RE,
    _PENDING_IMPACT_RE,
    _ECHO_QUESTION_OVERLAP,
    _ECHO_QUESTION_VERY_HIGH,
    bigram_coverage,
    same_question_strong,
    decision_echoed_in,
    match_decision_text,
    decision_text_matches,
    is_pending_heading,
    is_confirmed_heading,
)
from ..ledger import (
    ledger_entry_id_in_text,
    parse_ledger_rows,
    parse_ledger_status,
    purge_ledger_entry_refs,
    resync_ledger_table,
)

from .pending_separate import PendingSeparateMixin

logger = logging.getLogger(__name__)


def _echo_repeat_hit(item_text: str, block_text: str,
                     priors: List[tuple]) -> str:
    """找出被本条待确认项「换问法重复提问」的已确认条目（返回其文案，未命中返回空串）。

    `priors` 为 `[(条目文案, 决策意见), ...]`。分两档判定（问句相似度是主信号）：
      - **强档**：`same_question_strong` —— 问句几乎是把已确认那条换个措辞重写
        （二元组覆盖 ≥70% 且较短一方 ≥20 字），直接判重复。模型经常**不复述决策**、
        只用另一种写法把同一问题再问一遍（真实案例覆盖 0.784 而决策回声为 False），
        只认双信号的旧判据会漏判，用户就看到「已确认过的又被问一遍」。
      - **中档**：覆盖 ≥50% + 决策回声（`decision_echoed_in`：`block_text` 里该决策意见
        的字符有 ≥85% 按顺序出现，且决策 ≥12 字）。这一档专门覆盖「复述了结论、但故意
        换个问法」的情形。
      - **极高覆盖档**：覆盖 ≥85% 即判重复，不看长度、不看决策回声。强档的 20 字门槛
        挡的是「共享前缀的不同问题」（实测覆盖 0.78），但覆盖到 0.85+ 的短句已是同一句
        的词序重排（如「接口超时时间取哪个值, 扣款相关的」vs「扣款接口超时时间取哪个值」
        覆盖 0.909）——短决策（如「改成 3s」）又够不着中档的 12 字门槛，没有这档，
        这类重跑换问法就会漏判、反复要求用户确认同一条。
    低于 50% 一律不摘：以已确认决策为前提、追加新问题的条目覆盖率落在 0.35~0.47，
    必须保留给用户拍板（宁可漏判也不误摘真实新问题）。
    """
    if not item_text or not priors:
        return ""
    for text, decision in priors:
        if not text:
            continue
        if same_question_strong(item_text, text):
            return text
        cov = bigram_coverage(item_text, text)
        if cov >= _ECHO_QUESTION_VERY_HIGH:
            return text
        if (decision and decision_echoed_in(decision, block_text)
                and cov >= _ECHO_QUESTION_OVERLAP):
            return text
    return ""

class PendingConfirmMixin:
    """已确认事项归并与单条确认。"""

    async def reconcile_prior_confirmed(self, full: str, requirement_id: str, stage_id: str,
                                       codebase_id: str = None) -> str:
        """重跑阶段时，把「前序多轮已确认事项」与本次新产出对齐，保证已确认决策不丢、且
        无需用户再次确认（满足「已确认过的事项不需要再次确认」）：

          1) 新产出若把某已确认项重新列为 `- [ ]`，整块改写为已确认形态（结论以**用户此前
             拍板的决策意见**为准，不用本轮模型的「建议」顶掉）并迁入 `## 已确认事项`；
          2) 前序已确认但本次模型未复述的条目，回填进 `## 已确认事项`（决策台账不丢）；
          3) `## 已确认事项` 章节按文案去重（多次重跑不产生重复条目）。

        返回对齐后的文档；首次运行（无历史已确认）或 full 为空时原样返回。
        """
        prior = await self.get_own_confirmed_items(requirement_id, stage_id, codebase_id)
        if not full or not prior:
            return full
        prior_map = {it["text"].strip(): it for it in prior if it["text"].strip()}
        if not prior_map:
            return full
        lines = full.splitlines()
        # 1) 新产出把已确认项重新列为 `- [ ]` → 整块改写为已确认形态并迁入「## 已确认事项」。
        #    匹配走规范化 + 相似度兜底：模型复述同一决策时标点 / 空白 / 个别字词的
        #    微调不应导致「已确认项再次出现在待确认清单」。
        #    **结论以用户此前拍板为准**（prior 的决策意见），不能用本轮模型新写的
        #    `- 建议：` 顶掉——否则重跑一次，用户已确认的结论就被模型的临时建议覆盖，
        #    下游拿到的「决策」其实是模型自说自话（这是「重跑后决策结论丢失」的根因）。
        #    只勾 `[x]` 原地不改写也不行：那样 `- 建议：` 会残留在已确认块里，与
        #    「已确认只展示决策意见」的口径冲突。
        to_remove: set = set()
        to_add: List[List[str]] = []
        i, n = 0, len(lines)
        while i < n:
            m = _PENDING_UNCHECKED_RE.match(lines[i])
            if m:
                hit = match_decision_text(m.group(1), prior_map)
                if hit is not None:
                    block, end = self._collect_item_block(lines, i)
                    to_remove.update(range(i, end))
                    it = prior_map[hit]
                    prior_dec = (it.get("decision") or it.get("confirmation") or "").strip()
                    top = re.sub(r"\[\s\]", "[x]", block[0], count=1)
                    # _to_confirmed_block：prior 决策意见优先；prior 无结论时才回退到
                    # 本轮块内自带的结论（建议 / 确认），不编造结论。
                    to_add.append(self._to_confirmed_block([top] + block[1:], prior_dec))
                    i = end
                    continue
            i += 1
        if to_remove:
            lines = [ln for k, ln in enumerate(lines) if k not in to_remove]
            for blk in to_add:
                self._append_confirmed_section(lines, [blk])
        # 1b) 「换问法重复提问」：本轮待确认项把某条已确认的**决策结论**原样抄进「建议」，
        #     又在问同一件事 → 模型读到了注入的历史决策，却当成「建议」再请用户拍一次。
        #     该项没有任何新信息，**直接摘除**（而不是迁入已确认事项）：原条目已在本文档的
        #     「已确认事项」里，再迁一条会让已确认列表出现两张同义卡片，看着像重复确认。
        #     判据见 stage_constants.decision_echoed_in / bigram_coverage（双信号，宁漏勿误）。
        dropped: set = set()
        echo_priors = [(it["text"].strip(),
                        (it.get("decision") or it.get("confirmation") or "").strip())
                       for it in prior_map.values()]
        echo_priors = [(t, d) for t, d in echo_priors if t and d]
        if echo_priors:
            i, n = 0, len(lines)
            while i < n:
                m = _PENDING_UNCHECKED_RE.match(lines[i])
                if m:
                    block, end = self._collect_item_block(lines, i)
                    text = m.group(1).strip()
                    echo_of = _echo_repeat_hit(text, "\n".join(block), echo_priors)
                    if echo_of:
                        logger.info(f"重跑对齐：待确认项复述已确认决策，按重复提问摘除"
                                    f"（req={requirement_id}, stage={stage_id}）: {text[:60]}")
                        dropped.update(range(i, end))
                        i = end
                        continue
                i += 1
            if dropped:
                lines = [ln for k, ln in enumerate(lines) if k not in dropped]
        # 2) 收集对齐后已出现的文案，避免重复回填（同样走鲁棒匹配）。
        #    必须基于对齐后的文本：第 1 步已把复述项迁入「已确认事项」，用原始 full 取
        #    待确认清单会把它仍算作「待确认」，虽然不影响结果，但口径应与落库文档一致。
        merged = "\n".join(lines)
        cur_pending = [it["text"].strip() for it in self.extract_pending_items(merged)]
        cur_confirmed = [it["text"].strip() for it in self.extract_confirmed_items(merged)]
        present_texts = [t for t in (cur_pending + cur_confirmed) if t]
        missing = [prior_map[t] for t in prior_map
                   if match_decision_text(t, present_texts) is None]
        if missing:
            blocks: List[List[str]] = []
            for it in missing:
                blk = [f"- [x] {it['text'].strip()}"]
                # 回填同样只写「决策意见」：已确认台账里不再保留「建议 / 确认」两套口径
                dec = (it.get("decision") or it.get("confirmation") or "").strip()
                if dec:
                    blk.append(f"  - 决策意见：{dec}")
                if it.get("impact"):
                    blk.append(f"  - 影响：{it['impact']}")
                blocks.append(blk)
            # _append_confirmed_section 原地修改 lines，返回的是各块首行下标，不能直接赋回 lines
            self._append_confirmed_section(lines, blocks)
        # 3) `## 已确认事项` 章节按文案去重（重跑多次不产生重复条目）
        lines = self._dedup_confirmed_section(lines)
        if to_remove or dropped:
            # 迁走 / 摘除后「待确认事项」可能只剩标题 → 交给统一分离逻辑清掉，避免草稿里
            # 留一个空章节（「两章语义纯净」是落库不变量，空壳会让用户以为还有未决事项）。
            try:
                lines = self.separate_confirmed("\n".join(lines)).rstrip("\n").splitlines()
            except Exception as e:
                logger.warning(f"空待确认章节清理失败（按原文继续）: {e}")
        return "\n".join(lines)

    async def reconcile_upstream_confirmed(self, full: str, requirement_id: str, stage_id: str,
                                          codebase_id: str = None) -> str:
        """落库前兜底：下游 / 后续阶段产出若把某**上游已确认决策**重新列为 `- [ ]` 待确认，
        就地自动勾除并归并到「## 已确认事项」，标注「自动继承上游确认」，用户无需再次确认
        （满足「已确认的事项不能在下一阶段或后面的阶段再次确认」）。

        命中条件二选一，命中即视为同一事项的复述，自动闭环：
          1) 文案与上游已确认决策高度相似（`match_decision_text` ≥阈值）；
          2) 问句换了措辞、但「建议」原样复述了上游决策意见（`_echo_repeat_hit` 双信号）。
        无命中 / 无上游已确认 / full 为空时原样返回。
        """
        up = await self.get_upstream_confirmed_items(requirement_id, stage_id, codebase_id)
        if not full or not up:
            return full
        up_map = {it["text"].strip(): it for it in up if it["text"].strip()}
        if not up_map:
            return full
        up_keys = list(up_map.keys())
        up_echo = [(t, (it.get("decision") or "").strip()) for t, it in up_map.items()]
        lines = full.splitlines()
        to_remove: set = set()
        to_add: List[List[str]] = []
        i, n = 0, len(lines)
        while i < n:
            m = _PENDING_UNCHECKED_RE.match(lines[i])
            if m:
                text = m.group(1).strip()
                block, end = PendingSeparateMixin._collect_item_block(lines, i)
                hit = match_decision_text(text, up_keys)
                if hit is None:
                    # 换问法复述上游决策（问句措辞差异大到文本匹配认不出）：同一判据兜底，
                    # 否则「已确认的事不再确认」在跨阶段侧会漏掉这类重复提问。
                    hit = _echo_repeat_hit(text, "\n".join(block), up_echo) or None
                if hit is not None:
                    to_remove.update(range(i, end))
                    up_it = up_map[hit]
                    decision = (up_it.get("decision") or "").strip()
                    stage_name = up_it.get("stageName", up_it.get("stage", ""))
                    # 重写块为已确认形态：决策值优先用上游已确认结论，否则沿用本行文本
                    decision_val = decision or PendingSeparateMixin._block_decision(block) or text
                    top = re.sub(r"\[\s\]", "[x]", block[0], count=1)
                    confirmed_block = [top,
                                       f"  - 决策意见：{decision_val}"
                                       f"（自动继承上游「{stage_name}」已确认结论，无需再次确认）"]
                    impact = PendingSeparateMixin._block_subline(block, _PENDING_IMPACT_RE)
                    if impact:
                        confirmed_block.append(f"  - 影响：{impact}")
                    to_add.append(confirmed_block)
                    i = end
                    continue
            i += 1
        if not to_remove and not to_add:
            return full
        kept = [ln for k, ln in enumerate(lines) if k not in to_remove]
        for blk in to_add:
            PendingSeparateMixin._append_confirmed_section(kept, [blk])
        kept = PendingSeparateMixin._dedup_confirmed_section(kept)
        return "\n".join(kept)

    @staticmethod
    def _format_confirmed_reference(items: List[Dict[str, Any]]) -> str:
        """把已确认事项渲染为提示词参考块：明确告知模型这些决策已闭环、本次直接采用，
        不要重新列为「待确认事项」。返回 Markdown 字符串。"""
        if not items:
            return ""
        lines = [
            "\n\n# 本阶段历史已确认事项（前序多轮运行 / 确认的已闭环决策，本次无需再次确认）",
            "以下事项此前已由用户确认，请直接采用并在产出中体现；",
            "**不要将其重新列为「待确认事项」**。若你判断某项已不再适用，请在产出正文中说明，",
            "但不得以「待确认」形式要求用户再次拍板：",
        ]
        for it in items:
            # 统一用「决策意见」表述（= 用户填写值，未填写即建议原文）：下游只该看到最终结论，
            # 看到「建议」会误以为方向还没定。
            dec = (it.get("decision") or it.get("confirmation") or "").strip()
            if dec:
                lines.append(f"- {it['text']}（决策意见：{dec}）")
            else:
                lines.append(f"- {it['text']}（已确认）")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _format_upstream_confirmed_reference(items: List[Dict[str, Any]]) -> str:
        """把上游已确认决策渲染为提示词参考块：明确告知模型这些决策已在更早阶段拍板，
        本次直接采用，**严禁**以「是否沿用 / 保持与上游一致」等任何形式重新列为「待确认事项」。
        返回 Markdown 字符串；items 为空时返回空串。

        与 `_format_confirmed_reference`（本阶段历史已确认）互补：后者解决「重跑同阶段重复确认」，
        本函数解决「下游 / 后续阶段复述上游已确认决策」的跨阶段重复确认。
        """
        if not items:
            return ""
        lines = [
            "\n\n# 上游阶段已确认决策（已在更早阶段由用户拍板，本次严禁再次确认）",
            "以下决策已在对应上游阶段确认闭环，请直接采用并在本阶段产出中体现；",
            "**严禁将其作为「待确认事项」再次提交确认**——不得出现「是否沿用 / 是否保持与上游一致 / "
            "是否继续采用 XX」这类仅复述上游结论、无新信息的待确认项。",
            "若你判断某项上游决策在本阶段确不适用，仅在正文说明原因，不得用「待确认」形式要求再次拍板：",
        ]
        for it in items:
            dec = (it.get("decision") or "").strip()
            if dec:
                lines.append(f"- （{it['stageName']}）{it['text']}：{dec}")
            else:
                lines.append(f"- （{it['stageName']}）{it['text']}（已确认）")
        return "\n".join(lines) + "\n"

    async def _drop_ledger_refs_from_stage(self, requirement_id: str, stage: str,
                                           entry_ids: List[str],
                                           codebase_id: str = None) -> bool:
        """从某阶段文档里摘除指向指定台账条目的引用项（主项 + 其缩进子行）。

        用于「契约已被删除，但下游文档里还留着对它的提议」——这类项已无处置对象，
        留着只会让阶段确认报「未找到」或把作废契约勾成已确认。
        返回文档是否真的发生变化。
        """
        state = await self.state.get_state(requirement_id, stage, codebase_id) or {}
        changed = False
        for field in ("draft_content", "confirmed_content"):
            content = state.get(field) or ""
            if not content:
                continue
            purged = purge_ledger_entry_refs(content, entry_ids)
            if purged != content:
                state[field] = purged
                changed = True
        if changed:
            state["updated_at"] = datetime.now().isoformat()
            await self.state._persist(requirement_id, stage, state, codebase_id)
        return changed

    async def confirm_pending_item(self, requirement_id: str, stage: str, item_text: str,
                                   confirmation_input: Optional[str] = None,
                                   codebase_id: str = None) -> Dict[str, Any]:
        """确认 / 重新确认**某系统**某阶段产出中的单个待确认项。

        - 未勾选项（`- [ ]`）：从「待确认事项」章节迁移到「已确认事项」章节，主项改 `[x]`
          （常规确认；已确认结论与仍待确认决策严格分处两章节，消除标题歧义）；
        - 已勾选项（`- [x]`）：视为「重新确认」，幂等保持 `[x]` 并刷新用户意见（见下），支持用户改主意；
        - 「需输入」类事项（needs_input=True）：`confirmation_input` 为用户填入的具体信息
          （如鲸品云标准字典对照），确认后在勾选项下追加 / 覆盖 `- 确认：<值>` 子行，供下游审阅与追溯。

        仅勾选清单、不改实质内容，因此不触发下游 stale 标记——确认事项是上游已与用户对齐的决策点，
        勾除即视为用户已拍板。

        跨系统交互契约台账（stage == interaction_ledger）：**同一套机制直接复用**——
        台账文档的 `## 待确认事项` 就是各条契约条目，确认即勾除并迁入 `## 已确认事项`；
        之后由 resync_ledger_table 回写表格「状态」列（有自定义契约则同时修订版本）。
        台账是需求级共享产物，故此处强制 codebase_id=None，避免写出按系统的影子副本。
        """
        is_ledger = stage == LEDGER_STAGE_ID
        if is_ledger:
            codebase_id = None
        # 「契约修订」类待确认项路由：Plan / Design / Build 发现契约与代码现状冲突时，按约定
        # 新增 `- [ ] 契约修订：[C-xx] <冲突说明>`；确认该条即视为对台账条目的裁决——
        # 先把裁决值写进台账并触发跨侧传导（对端系统 stale + 评审范围失效），再按普通条目
        # 勾除本阶段文档里的提议项（两者都要闭环，否则本阶段自己会被自己拦住）。
        routed_entry = ""
        if not is_ledger and self.ledger_enabled():
            try:
                routed_entry = ledger_entry_id_in_text(item_text or "")
            except Exception:
                routed_entry = ""
            if routed_entry:
                try:
                    await self.confirm_interaction_entry(
                        requirement_id, routed_entry,
                        resolution=confirmation_input, codebase_id=codebase_id)
                    logger.info(f"契约修订项已路由到台账条目 {routed_entry}"
                                f"（req={requirement_id}, codebase={codebase_id or '-'}）")
                except ValueError as e:
                    msg = str(e)
                    if "不存在条目" in msg or "台账为空" in msg:
                        # 该契约已被判为错误并删除（或台账已清空）→ 提议项失去指向。
                        # **不能**退化成「按普通待确认项勾除」：那会把一条作废契约
                        # 确认进「已确认事项」，下游照此施工。直接从本阶段文档摘除该引用。
                        dropped = await self._drop_ledger_refs_from_stage(
                            requirement_id, stage, [routed_entry], codebase_id)
                        logger.info(f"[ledger] 契约修订项指向的条目 {routed_entry} 已不存在，"
                                    f"已从阶段 {stage} 文档摘除（req={requirement_id}, "
                                    f"changed={dropped}）")
                        return {"stage": stage, "item": item_text,
                                "reconfirmed": False, "confirmed_content": None,
                                "confirmation_input": confirmation_input,
                                "ledger_entry": routed_entry,
                                "dropped_stale_entry": routed_entry,
                                "dropped": dropped,
                                "codebase_id": codebase_id or ""}
                    logger.warning(f"台账条目 {routed_entry} 裁决失败（按普通待确认项继续）: {e}")
                    routed_entry = ""
                except Exception as e:
                    logger.warning(f"台账条目 {routed_entry} 裁决失败（按普通待确认项继续）: {e}")
                    routed_entry = ""
        # review 阶段：命中「评审范围待确认事项」→ 走范围确认状态路由（与其它阶段
        # 同构：建议值可直接采纳、需输入项可填自定义值），但不写入阶段产出文档——
        # 评审范围由代码库绑定自动解析，是独立于 LLM 产出的事实源。
        if stage == REVIEW_STAGE_ID:
            scope_items = await self.review_scope_stage_items(requirement_id, codebase_id)
            hit = next((it for it in scope_items
                        if decision_text_matches(it["text"], item_text or "")), None)
            if hit:
                return await self.confirm_review_scope_item(
                    requirement_id, hit["scope_key"], hit["text"],
                    confirmation_input=confirmation_input, codebase_id=codebase_id)
        state = await self.state.get_state(requirement_id, stage, codebase_id) or {}
        # 与 list_stages / 前端展示保持一致：优先读 draft_content（最新工作副本），
        # 否则回退 confirmed_content。否则当 confirmed 存在但与 draft 不一致时，前端看得到待确认项、
        # 确认却在旧 confirmed 里查找 → 报「未找到待确认项」。
        content = state.get("draft_content") or state.get("confirmed_content")
        if not content:
            raise ValueError(f"阶段 {stage} 尚无产出，无法确认待确认项")
        lines = content.splitlines()

        def _match_idxs(pattern, scope: Optional[set] = None) -> List[int]:
            """收集所有文本匹配的行下标（同一事项可能在多个子阶段重复出现，须全部处理）。

            匹配走规范化 + 相似度兜底（stage_constants.match_decision_text）：
            前端回传的 item_text 与文档行文案在标点全半角 / 空白 / 个别字词上可能
            有微调（模型复述、历史草稿遗留），字面精确比对会误报「未找到待确认项」。
            先试规范化精确相等（取全部命中行），无命中再用相似度最佳项。
            `scope` 非空时只在该行下标集合内匹配（用于限定「已确认事项」章节内的普通列表项）。"""
            cand = []
            for i, line in enumerate(lines):
                if scope is not None and i not in scope:
                    continue
                m = pattern.match(line)
                if m:
                    cand.append((i, m.group(1).strip()))
            exact = [i for i, t in cand if t == item_text.strip()]
            if exact:
                return exact
            hit = match_decision_text(item_text, [t for _, t in cand])
            if hit is None:
                return []
            return [i for i, t in cand if t == hit]

        def _confirmed_section_plain_idxs() -> set:
            """落在「已确认事项」章节内的**顶格普通列表项**行下标（无勾选框）。

            `extract_confirmed_items` 会把这类模型自写的 `- 结论` 抽成待人工确认项
            （见 pending_extract 普通列表主项规则），确认动作必须能闭环：只认章节内
            顶格行，避免把正文里普通 `- ` 列表误当可确认项。"""
            out: set = set()
            in_conf = False
            level = 0
            for i, line in enumerate(lines):
                m = _PENDING_SECTION_RE.match(line)
                if m:
                    lv, title = len(m.group(1)), m.group(2).strip()
                    if is_confirmed_heading(title):
                        in_conf, level = True, lv
                    elif is_pending_heading(title) or (in_conf and lv <= level):
                        in_conf = False
                    continue
                if in_conf and _PENDING_PLAIN_RE.match(line):
                    out.add(i)
            return out

        # 1) 先找所有未勾选匹配行（常规确认：需把该事项从「待确认事项」迁移到「已确认事项」）
        idxs = _match_idxs(_PENDING_UNCHECKED_RE)
        is_reconfirm = False
        # 2) 没有未勾选项 → 找所有已勾选匹配行（重新确认场景：已在「已确认事项」，无需迁移）
        if not idxs:
            idxs = _match_idxs(_PENDING_CHECKED_RE)
            is_reconfirm = True
        # 3) 仍无命中 → 「已确认事项」章节里的普通列表项（模型自述已确认、无勾选框）。
        #    它们是待人工确认项，点确认须能原地升级为 `- [x]` 并留痕，不能报「未找到」。
        if not idxs:
            idxs = _match_idxs(_PENDING_PLAIN_RE, _confirmed_section_plain_idxs())
            is_reconfirm = True
        if not idxs:
            raise ValueError(f"未在阶段 {stage} 中找到待确认项：{item_text}")

        confirmed_texts: List[str] = []
        if not is_reconfirm:
            # 把每个匹配项（主项 + 其缩进 / 子行）从「待确认事项」搬到「已确认事项」章节，
            # 使文档中「已确认结论」与「仍待确认决策」严格分居两个章节，消除标题歧义。
            decision_val = (confirmation_input or "").strip()
            moved_blocks: List[List[str]] = []
            for idx in sorted(idxs, reverse=True):
                block_lines, end = self._collect_item_block(lines, idx)
                # 主项行 [ ] → [x]
                block_lines[0] = re.sub(r"\[\s\]", "[x]", block_lines[0], count=1)
                # 建议 → 决策意见（用户未填意见则沿用建议原文），已确认事项里不再出现「建议」
                moved_blocks.append(self._to_confirmed_block(block_lines, decision_val))
                # 从 lines 删除该块（主项 + 子行），倒序删除保持下标有效
                for k in range(end - 1, idx - 1, -1):
                    del lines[k]
            confirmed_texts = [item_main_text(blk[0]) for blk in moved_blocks]
            # 迁移块追加到「## 已确认事项」（不存在则新建于文末）
            self._append_confirmed_section(lines, moved_blocks)
        else:
            # 重新确认：已在「已确认事项」中，原地归一块内子行（幂等保 [x]）：
            # 旧格式的「建议 / 确认」→「决策意见」；用户填了新意见即覆盖，留空保留原决策。
            # 普通列表项（无勾选框）先升级为 `- [x]`，与已确认事项的格式口径对齐。
            for idx in sorted(set(idxs), reverse=True):
                block_lines, end = self._collect_item_block(lines, idx)
                if _PENDING_PLAIN_RE.match(block_lines[0]):
                    block_lines[0] = re.sub(
                        r"^([-*]\s+)", r"\1[x] ", block_lines[0], count=1)
                block_lines[0] = re.sub(r"\[\s\]", "[x]", block_lines[0], count=1)
                new_block = self._to_confirmed_block(
                    block_lines, (confirmation_input or "").strip())
                lines[idx:end] = new_block
                confirmed_texts.append(item_main_text(new_block[0]))
        new_content = "\n".join(lines)
        if not is_ledger:
            # 迁移走最后一条后，「## 待确认事项」章节可能只剩标题 + 空行。这里不是 save_draft
            # 路径（直接 _persist），不跑分离就会把空壳章节永久留在库里——前端要么渲染一个
            # 没有内容的标题，要么按章节性质把已确认项画回待确认区。台账不参与：它的章节
            # 结构与表格状态由 resync_ledger_table 独立维护，不能在这里再动一遍。
            try:
                new_content = self.separate_confirmed(new_content)
            except Exception as e:
                logger.warning(f"确认后待确认章节清理失败（按原文保存）: {e}")
        revised_ids: List[str] = []
        if is_ledger:
            # 台账：勾选清单是单一事实源 → 这里是唯一的回写点。
            # resync 把表格「状态」列改为已确认；若用户在确认时填了自定义契约，
            # 一并覆盖契约列并把版本 +1（这次修订属「条目修订」，需传导到对端系统）。
            prev_versions = {e.get("id"): int(e.get("version") or 1)
                             for e in (state.get("entries") or [])}
            try:
                new_content = resync_ledger_table(new_content)
            except Exception as e:
                logger.warning(f"台账表格状态回写失败（按勾选清单原样保存）: {e}")
            rows = parse_ledger_rows(new_content)
            entries = [dict(e) for e in (state.get("entries") or [])]
            for e in entries:
                row = rows.get(e.get("id")) or {}
                if not row:
                    continue
                if row.get("detail") and row["detail"] != e.get("detail"):
                    # 用户在确认时改写了契约要点（自定义契约 / 争议裁决）→ 该值即新基线，
                    # 记为 `*`：否则下一次入账会拿两侧旧描述比对，把已裁决的条目重新判成争议。
                    e["detail"] = row["detail"]
                    e["details"] = {"*": row["detail"]}
                if row.get("status"):
                    e["status"] = row["status"]
                if row.get("version"):
                    e["version"] = row["version"]
                    if int(row["version"]) > prev_versions.get(e.get("id"), 1):
                        revised_ids.append(e.get("id"))
            state["entries"] = entries
        if state.get("confirmed_content") is not None:
            state["confirmed_content"] = new_content
        if state.get("draft_content") is not None:
            state["draft_content"] = new_content
        # 来源留痕：这些条目是**人**逐条点确认的，记进 human_confirmed_items。
        # 反思评审员只认这份记录为正向证据，模型自己在产出里写的 `[x]` 不算
        # （见 pending_text.split_confirmed_by_source）。写在这里而不是阶段确认，
        # 是因为整篇确认不等于逐条拍板：人可能没读那一条。
        try:
            human_items = [str(t) for t in (state.get(HUMAN_CONFIRMED_ITEMS_KEY) or [])
                           if str(t or "").strip()]
            for t in confirmed_texts:
                if t and match_decision_text(t, human_items) is None:
                    human_items.append(t)
            if human_items:
                state[HUMAN_CONFIRMED_ITEMS_KEY] = human_items[-HUMAN_CONFIRMED_CAP:]
        except Exception as e:  # noqa: BLE001 —— 留痕失败不能让确认本身失败
            logger.warning(f"人工确认来源留痕失败（确认仍生效）: {e}")
        state["updated_at"] = datetime.now().isoformat()
        if is_ledger:
            # 全部条目闭环 → 台账整体转 confirmed（供看板 / 门禁统一判定）；
            # 仍有未闭环条目 → 保持 draft，并清掉可能残留的 confirmed_content。
            status = parse_ledger_status(new_content)
            unclosed = [k for k, v in status.items() if v != "confirmed"]
            if status and not unclosed:
                state["status"] = "confirmed"
                state["confirmed_content"] = new_content
                state["confirmed_at"] = state.get("confirmed_at") or datetime.now().isoformat()
            else:
                state["status"] = "draft"
                state.pop("confirmed_at", None)
        await self.state._persist(requirement_id, stage, state, codebase_id)
        if is_ledger and revised_ids:
            # 用户确认时改写了契约 → 条目修订：对端系统下游标 stale + review 范围签名失效
            await self._propagate_ledger_changes(
                requirement_id, state.get("entries") or [], revised_ids)
        elif not is_ledger and stage == self.ledger_source_stage():
            # 来源阶段（research）的单条待确认项确认后，交互章节内容可能已变化 →
            # 幂等同步入账（内容签名水位线保证同一份文档只解析一次）。
            await self._sync_ledger_from_research(requirement_id, codebase_id)
        return {"stage": stage, "item": item_text,
                "reconfirmed": is_reconfirm,
                "confirmed_content": new_content,
                "confirmation_input": confirmation_input,
                "ledger_entry": routed_entry,
                "codebase_id": codebase_id or ""}
