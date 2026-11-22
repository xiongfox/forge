"""待确认 / 已确认事项提取与读取。"""

import logging
import re

from typing import (
    List,
    Dict,
    Any,
    Optional,
)
from ..code_review import REVIEW_STAGE_ID
from ..stage_constants import (
    _PENDING_SECTION_RE,
    _PENDING_HEADING_RE,
    _PENDING_UNCHECKED_RE,
    _PENDING_CHECKED_RE,
    _PENDING_TODO_RE,
    _PENDING_SUGGEST_RE,
    _PENDING_IMPACT_RE,
    _PENDING_INPUT_RE,
    _PENDING_CONFIRM_RE,
    _PENDING_DECISION_RE,
    _CONFIRMED_HEADING_RE,
    input_required,
)
from ..ledger import (
    ledger_entry_id_in_text,
    parse_interaction_table as _parse_interaction_table_impl,
)

logger = logging.getLogger(__name__)

class PendingExtractMixin:
    """待确认 / 已确认事项提取与读取。"""

    @staticmethod
    def parse_interaction_table(text: str,
                                source: Optional[Dict[str, Any]] = None,
                                bindings: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """解析某系统产出中「跨代码库数据交互」章节的表格 → 可入账条目列表。

        本方法是**薄委托**：真正的解析（章节定位 / 列名匹配 / 对端系统名归一化精确匹配 /
        接口特征抽取）集中在 `stage_ledger.parse_interaction_entries`——那是唯一实现，
        保证「入账解析」与「归并渲染」共用同一套口径，不出现两份会漂移的解析器。
        解析失败（章节缺失 / 表格畸形 / 对端名对不上）返回空列表并 warning，不抛异常。
        """
        return _parse_interaction_table_impl(text, source=source, bindings=bindings)

    async def _sync_ledger_from_research(self, requirement_id: str,
                                        codebase_id: str = None,
                                        force: bool = False) -> Dict[str, Any]:
        """某系统 research 产出被确认后，把其交互章节同步进需求级台账（薄委托）。

        触发点两处（都在本文件 / stage_gate）：单条待确认事项确认后、阶段确认后——
        二者任一发生都可能改变交互章节内容，故都按「内容签名水位线」做幂等同步。
        实现见 `StageLedgerMixin.sync_ledger_from_research`；失败只 warning，不影响确认本身。
        """
        if not self.ledger_enabled() or not codebase_id:
            return {"skipped": "disabled_or_no_system"}
        try:
            return await self.sync_ledger_from_research(
                requirement_id, codebase_id, force=force)
        except Exception as e:
            logger.warning(f"交互契约台账同步失败（非致命, req={requirement_id}, "
                           f"codebase={codebase_id}）: {e}")
            return {"skipped": "error", "error": str(e)}

    @staticmethod
    def extract_pending_items(text: str) -> List[Dict[str, Any]]:
        """从阶段产出文档中提取「待确认事项」章节下未勾选的条目。

        约定（由提示词强制）：阶段若改动原有业务逻辑，须在文档末尾增加 `## 待确认事项`
        章节，未确认项用 `- [ ] 描述` 列出；其后紧跟的子行给出决策辅助信息，可选组合：
          - `- 建议：...`   模型能给出推荐方向时，给出默认方向（用户可直接采纳）；
          - `- 需输入：...` 模型无法替用户决策、需用户另行提供资料时（如标准字典 / 字段映射 /
                          环境账号），说明「需要用户提供什么」；此类事项在确认入口会渲染输入框。
                          写成否定式（`无（按现状实现）` / `无需额外资料`）时**不算必填**
                          （判定见 `stage_constants.input_required`）——否则确认按钮会永久
                          置灰，用户既确认不掉该项也过不了阶段门禁；
          - `- 影响：...`   说明范围 / 工作量 / 风险；
          - `- 确认：...`   用户此前在「需输入」类事项中实际填入的内容（已闭环项的记录，供审阅）。
        已确认项用 `- [x]`。本函数只抓取未勾选项，返回去重、保持顺序的
        `[{text, suggestion, impact, needs_input, input_hint, confirmation}, ...]`，
        作为下游阶段运行前的拦截依据与看板确认入口数据。
        """
        if not text:
            return []
        items: List[Dict[str, Any]] = []
        capture = False
        capture_level = 0
        cur: Optional[Dict[str, Any]] = None
        cur_checked = False  # 当前 cur 是否为已勾选（- [x]）项，用于关闭上一条时决定是否进入待确认清单

        def _new_item(txt: str) -> Dict[str, Any]:
            return {"text": txt, "suggestion": "", "impact": "",
                    "needs_input": False, "input_hint": "", "confirmation": ""}

        for line in text.splitlines():
            m = _PENDING_SECTION_RE.match(line)
            if m:
                level = len(m.group(1))
                title = m.group(2).strip()
                if _PENDING_HEADING_RE.search(title):
                    capture = True
                    capture_level = level
                    continue
                # 遇到其他同级或更高级标题 → 结束待确认事项捕获块。
                # 必须先把 cur 收尾入列再清空：multi_doc 草稿里各「## 子阶段：X」边界会走到这里，
                # 若直接丢 cur，上一子阶段「待确认事项」的最后一条会被静默吞掉（子阶段待确认项缺失）。
                if capture and level <= capture_level:
                    capture = False
                    if cur and not cur_checked:
                        items.append(cur)
                    cur = None
                    cur_checked = False
                continue
            if not capture:
                continue
            u = _PENDING_UNCHECKED_RE.match(line)
            ck = _PENDING_CHECKED_RE.match(line)
            if u or ck:
                # 关键修复：`- [x]` 主项行也必须关闭上一条 cur，否则其 `- 建议：`/`- 影响：` 子行
                # 会被错误吸附到上一条未勾选事项上，造成「待确认事项与建议错位」（如未勾选项
                # 借走了下一条已勾选项的 建议 / 影响）。仅未勾选项进入待确认清单。
                if cur and not cur_checked:
                    items.append(cur)
                cur = _new_item((u or ck).group(1).strip())
                cur_checked = bool(ck)
                continue
            if cur is not None:
                s = _PENDING_SUGGEST_RE.match(line)
                if s:
                    cur["suggestion"] = s.group(1).strip()
                    continue
                im = _PENDING_IMPACT_RE.match(line)
                if im:
                    cur["impact"] = im.group(1).strip()
                    continue
                ni = _PENDING_INPUT_RE.match(line)
                if ni:
                    # 否定式「需输入：无（按现状实现）」= 不需要用户提供资料 → 不必填。
                    # 若一律按必填处理，该事项的确认按钮会永久置灰，阶段门禁死锁。
                    cur["needs_input"] = input_required(ni.group(1))
                    cur["input_hint"] = ni.group(1).strip()
                    continue
                cf = _PENDING_CONFIRM_RE.match(line)
                if cf:
                    cur["confirmation"] = cf.group(1).strip()
                    continue
            t = _PENDING_TODO_RE.match(line)
            if t:
                if cur and not cur_checked:
                    items.append(cur)
                cur = _new_item(t.group(1).strip())
                cur_checked = False
        if cur and not cur_checked:
            items.append(cur)
        # 去重（保持顺序，按 text 判重）
        seen: set = set()
        deduped: List[Dict[str, str]] = []
        for it in items:
            if it["text"] and it["text"] not in seen:
                seen.add(it["text"])
                deduped.append(it)
        return deduped

    @staticmethod
    def extract_confirmed_items(text: str) -> List[Dict[str, Any]]:
        """从阶段产出文档中提取「已确认」条目，供 UI 渲染「已确认事项」并支持重新确认。

        两类来源（合并去重，按 text）：
          1) `## 已确认事项` 章节下的所有主项（已闭环结论，含 AI 主动声明的范围排除，
             如「需求不涉及到前端变动」）。该章节与 `## 待确认事项` 严格分离，避免把已确认
             内容误读为「仍待确认」。
          2) 历史兼容：若某文档仍把已勾选项 `- [x]` 写在 `## 待确认事项` 下（迁移前由交互确认
             或 AI 预勾选产生），也一并收集，确保旧产出不丢。

        返回 `[{text, suggestion, impact, needs_input, input_hint, confirmation, decision}, ...]`。
        `decision` 是**已确认条目唯一对外展示的结论**：优先取 `- 决策意见：` 子行；旧文档
        没有该行时回退 `- 确认：` / `- 建议：`（历史数据按「未填意见即采纳建议」同一口径处理，
        UI 因此不再展示「建议」）。`confirmation` 保留旧字段语义，仅供兼容读取。
        """
        if not text:
            return []
        items: List[Dict[str, Any]] = []
        seen: set = set()
        capture = False
        capture_level = 0
        cur: Optional[Dict[str, Any]] = None
        cur_checked = False
        in_confirmed = False  # 当前是否在 ## 已确认事项 章节

        def _new_item(txt: str) -> Dict[str, Any]:
            return {"text": txt, "suggestion": "", "impact": "",
                    "needs_input": False, "input_hint": "", "confirmation": "",
                    "decision": ""}

        def _flush() -> None:
            nonlocal cur, cur_checked, in_confirmed
            if cur is not None:
                # 已确认章节：所有主项均算已确认；待确认章节：仅 [x] 算（历史兼容）
                if (in_confirmed or cur_checked) and cur["text"] and cur["text"] not in seen:
                    # 决策意见是该条唯一展示行；旧文档（只有 建议 / 确认 子行）按同一口径回退，
                    # 保证「确认后展示决策意见」对历史数据同样成立。
                    if not cur["decision"]:
                        cur["decision"] = cur["confirmation"] or cur["suggestion"]
                    seen.add(cur["text"])
                    items.append(cur)
            cur = None
            cur_checked = False

        for line in text.splitlines():
            m = _PENDING_SECTION_RE.match(line)
            if m:
                level = len(m.group(1))
                title = m.group(2).strip()
                if _CONFIRMED_HEADING_RE.search(title):
                    _flush()
                    capture = True
                    capture_level = level
                    in_confirmed = True
                    continue
                if _PENDING_HEADING_RE.search(title):
                    _flush()
                    capture = True
                    capture_level = level
                    in_confirmed = False
                    continue
                if capture and level <= capture_level:
                    _flush()
                    capture = False
                    in_confirmed = False
                continue
            if not capture:
                continue
            ck = _PENDING_CHECKED_RE.match(line)
            u = _PENDING_UNCHECKED_RE.match(line)
            if ck or u:
                _flush()
                cur = _new_item((ck or u).group(1).strip())
                cur_checked = bool(ck)
                continue
            # 子行（建议 / 影响 / 需输入 / 确认）：不论章节，均吸附到当前 cur
            s = _PENDING_SUGGEST_RE.match(line)
            if s:
                if cur is not None:
                    cur["suggestion"] = s.group(1).strip()
                continue
            im = _PENDING_IMPACT_RE.match(line)
            if im:
                if cur is not None:
                    cur["impact"] = im.group(1).strip()
                continue
            ni = _PENDING_INPUT_RE.match(line)
            if ni:
                if cur is not None:
                    # 与 extract_pending_items 同一口径：否定式「需输入」不算必填，
                    # 已确认项重跑对齐后重新读取时不能又变回「要输入」。
                    cur["needs_input"] = input_required(ni.group(1))
                    cur["input_hint"] = ni.group(1).strip()
                continue
            cf = _PENDING_CONFIRM_RE.match(line)
            if cf:
                if cur is not None:
                    cur["confirmation"] = cf.group(1).strip()
                continue
            dc = _PENDING_DECISION_RE.match(line)
            if dc:
                if cur is not None:
                    cur["decision"] = dc.group(1).strip()
                continue
            # 普通列表主项（无勾选框）：仅在「已确认事项」章节、且为**顶层**（无缩进）时算已确认结论。
            # 缩进子行（如台账条目的「- 代码依据：」「- 方向：」）即便未被上方子键正则识别，
            # 也只应吸附 / 忽略，绝不能当成一条新的已确认事项 —— 否则一条实体台账条目会被拆成多条已确认卡片。
            pl = re.match(r"^[-*]\s+(?!\[)(.+?)\s*$", line)
            if pl:
                _flush()
                cur = _new_item(pl.group(1).strip())
                cur_checked = False
        _flush()
        return items

    async def _pending_from_inputs(self, requirement_id: str, stage: dict,
                                   codebase_id: str = None) -> List[Dict[str, str]]:
        """扫描**同系统**上游（input_doc_types）已确认产出中的待确认项。

        多代码库下上游产出按系统独立，运行「(阶段, 系统)」时只校验同一系统的上游，
        不会因其它系统上游尚有未确认项而误拦本系统。

        返回 [{stage, stageName, text, suggestion, impact}, ...]，供前端弹窗与运行拦截使用。
        """
        result: List[Dict[str, str]] = []
        for up in stage.get("input_doc_types", []):
            content = await self.state.get_confirmed_input(requirement_id, up, codebase_id)
            if not content:
                continue
            items = self.extract_pending_items(content)
            if not items:
                continue
            st = self.get_stage(up)
            name = st.get("name", up)
            for it in items:
                result.append({
                    "stage": up,
                    "stageName": name,
                    "text": it["text"],
                    "suggestion": it.get("suggestion", ""),
                    "impact": it.get("impact", ""),
                    "needs_input": it.get("needs_input", False),
                    "input_hint": it.get("input_hint", ""),
                    "confirmation": it.get("confirmation", ""),
                })
        return result

    async def get_own_pending(self, requirement_id: str, stage_id: str,
                              codebase_id: str = None) -> List[Dict[str, Any]]:
        """**本系统**本阶段**自身**仍未确认的待确认事项（确认 / 运行本阶段前的门禁）。

        所有阶段统一启用「自身待确认门禁」：阶段产出文档中的 `- [ ]` 决策项须先逐项
        确认（勾除 / 拍板）后，才能「运行 / 重新运行 / 确认 / 重新确认」——否则等于把
        尚未决断的决策直接固化进下游。
        其中 review 阶段额外包含「评审范围 4 要素」（代码分支 / 本地代码库地址 /
        代码时间范围 / 提交记录匹配关键字）。
        首次运行无产出 → 无待确认项 → 自然放行。
        """
        items: List[Dict[str, Any]] = []
        if stage_id == REVIEW_STAGE_ID:
            try:
                scope_items = await self.review_scope_stage_items(requirement_id, codebase_id)
                items.extend([it for it in scope_items if not it.get("confirmed")])
            except Exception as e:
                logger.warning(f"解析评审范围待确认事项失败: {e}")
        scope_texts = {it["text"] for it in items}
        st = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        content = st.get("draft_content") or st.get("confirmed_content") or ""
        if content:
            items.extend([it for it in self.extract_pending_items(content)
                          if it["text"] not in scope_texts])
        return await self._filter_stale_ledger_items(requirement_id, items)

    async def _filter_stale_ledger_items(self, requirement_id: str,
                                         items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """剔除指向**已失效**台账条目的待确认项（契约被删 / 被忽略 / 台账被清空后自然失效）。

        下游文档可能残留 `- [ ] 契约修订：[C-5] …` 而 C-5 已被判为错误契约删除，或已被人工
        忽略（`scope=out`：不参与门禁、不投影，也不会再出现在台账文档里）。这类项已无处置
        对象：留着会让阶段「门禁已放行、却永远确认不掉」，点确认也只能得到「台账中不存在条目」。
        在此动态过滤，与台账保持一致——文档清理（`purge_ledger_entry_refs`）可能没覆盖到的
        历史残留，靠这道读侧兜底。
        """
        if not items or not self.ledger_enabled():
            return items
        try:
            refs = {ledger_entry_id_in_text(it.get("text") or "") for it in items}
            refs.discard("")
        except Exception:
            return items
        if not refs:
            return items
        try:
            entries = await self.get_ledger_entries(requirement_id)
        except Exception:
            return items
        # 只有「范围内」的条目还能被确认：被忽略的条目在面板/门禁/文档里都不可见，
        # 指向它的待确认项照旧确认不掉，必须一并剔除。
        alive = {(e.get("id") or "").upper() for e in entries
                 if (e.get("scope") or "") != "out"}
        out: List[Dict[str, Any]] = []
        for it in items:
            try:
                ref = ledger_entry_id_in_text(it.get("text") or "")
            except Exception:
                ref = ""
            if ref and ref.upper() not in alive:
                logger.info(f"[ledger] 待确认项指向的条目 {ref} 已删除或被忽略，动态从清单剔除"
                            f"（req={requirement_id}）")
                continue
            out.append(it)
        return out

    async def get_own_confirmed_items(self, requirement_id: str, stage_id: str,
                                      codebase_id: str = None) -> List[Dict[str, Any]]:
        """本系统本阶段**自身**此前已确认的事项（来自当前草稿/已确认产出的 `## 已确认事项`
        章节与历史 `- [x]` 项）。

        用于重跑时：① 作为参考注入提示词（已闭环决策直接采用，不重新列为待确认）；
        ② 对齐新产出（把被模型重新列出的已确认项自动勾除、补回未复述的条目）。
        含多轮补充确认累计的全部条目（每次确认都追加进 `## 已确认事项`）。
        """
        st = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        content = st.get("draft_content") or st.get("confirmed_content") or ""
        if not content:
            return []
        return self.extract_confirmed_items(content)

    async def get_upstream_confirmed_items(self, requirement_id: str, stage_id: str,
                                          codebase_id: str = None) -> List[Dict[str, Any]]:
        """收集**所有上游阶段（含传递依赖）**已确认的决策，供下游阶段提示词注入与产出对齐。

        目的：上游已拍板的决策，下游 / 后续阶段不得再次列为「待确认事项」
        （满足「已确认的事项不能在下一阶段或后面的阶段再次确认」）。

        结构定制生效时直接采用 `effective_pipeline` 按编排顺序推导出的前置阶段全集；
        未定制时沿 sdlc.yaml 的 `input_doc_types` 做传递闭包
        （research→plan→design→build→review/test 全链路）。
        从各上游阶段的 `confirmed_content` 抽取 `## 已确认事项` 条目，按文案去重。

        返回 [{stage, stageName, text, decision, impact}, ...]。
        """
        # 用有效阶段定义：依赖已按编排顺序推导；无需求上下文时回落 catalog 定义。
        stage = await self.effective_stage(requirement_id, stage_id)
        if not stage:
            return []
        all_up: List[str] = []
        if stage.get("pipeline_derived"):
            # 推导结果本身就是「全部前置生效阶段」，无需再闭包；再沿 catalog 定义走
            # 反而会把已停用阶段重新拉回上游清单。
            all_up = list(stage.get("input_doc_types") or [])
        else:
            seen: set = set()
            queue = list(stage.get("input_doc_types", []))
            while queue:
                up = queue.pop(0)
                if up in seen:
                    continue
                seen.add(up)
                all_up.append(up)
                ups = self.get_stage(up)
                if ups:
                    for x in ups.get("input_doc_types", []):
                        if x not in seen:
                            queue.append(x)
        result: List[Dict[str, Any]] = []
        seen_text: set = set()
        for up in all_up:
            st = await self.state.get_state(requirement_id, up, codebase_id) or {}
            content = st.get("confirmed_content") or ""
            if not content:
                continue
            name = (self.get_stage(up) or {}).get("name", up)
            for it in self.extract_confirmed_items(content):
                text = (it.get("text") or "").strip()
                if not text or text in seen_text:
                    continue
                seen_text.add(text)
                result.append({
                    "stage": up,
                    "stageName": name,
                    "text": text,
                    "decision": (it.get("decision") or it.get("confirmation") or "").strip(),
                    "impact": (it.get("impact") or "").strip(),
                })
        return result
