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
from ..stage_config import HUMAN_CONFIRMED_ITEMS_KEY
from ..stage_constants import (
    _PENDING_SECTION_RE,
    _PENDING_UNCHECKED_RE,
    _PENDING_CHECKED_RE,
    _PENDING_PLAIN_RE,
    _PENDING_TODO_RE,
    _PENDING_SUGGEST_RE,
    _PENDING_IMPACT_RE,
    _PENDING_INPUT_RE,
    _PENDING_CONFIRM_RE,
    _PENDING_DECISION_RE,
    is_pending_heading,
    is_confirmed_heading,
    input_required,
    is_placeholder_pending_item,
    match_decision_text,
)
from ..ledger import (
    ledger_entry_id_in_text,
    parse_interaction_table as _parse_interaction_table_impl,
)

logger = logging.getLogger(__name__)

# 「整条只是调研范围声明」的判据。
#
# 为什么要把这类条目从待确认清单里摘掉：它不是决策点——用户点「确认」确认不出任何结论，
# 而它会在需求级聚合里长期挂着。按系统推进时每份产出都会写一条「本次未包含对端系统」，
# 即使对端系统**已绑定、甚至已有自己的那份产出**，这条依然在（实测：需求同时绑定订单与
# 售后服务，订单那份写「本次调研未包含售后服务系统代码，相关接口契约…需在对端系统调研后
# 确认」，用户看到的是「明明绑定了售后，系统却说没调研」）。
#
# 注意与 `ledger/sanitize.py:has_scope_marker` 的区别：那里判「句子**中**含范围标注」，
# 用于清洗契约正文里的调研过程元信息；这里判「**整条**只有范围声明」，用于不把它当作
# 待确认项。两者的正则不能互相替代，故各留一处，但认的是同一组措辞。
_SCOPE_ONLY_HEAD_RE = re.compile(
    r"^\s*(?:本次|本轮|此次)?\s*(?:调研|扫描|分析)?\s*"
    r"(?:未包含|未注入|未调研|未覆盖|仅包含|只包含|仅注入|只注入)",
)
# 另一种语序：主语是被漏掉的系统，不是「本次调研」——
# 「订单系统代码未注入，其相关能力（推送 / 回推 / 取消）均标注为 ⚠️ 未验证」。
_SCOPE_ONLY_INLINE_RE = re.compile(
    r"[\u4e00-\u9fa5A-Za-z]{1,12}(?:系统)?\s*代码\s*(?:本次|本轮)?\s*未(?:注入|包含|调研|覆盖)",
)
# 含结论 / 行动诉求的条目即使开头像范围声明也不丢：它可能在说「没看到对端代码，
# 因此需要新增接口」——这种确实要人拍板，静默丢弃等于把缺口藏了。
_SCOPE_ONLY_KEEP_RE = re.compile(r"缺口|缺失|需新增|需改造|需实现|未实现|需删除|需迁移")


def is_scope_only_item(text: str) -> bool:
    """整条是否只是「本次未调研某系统」这类范围声明（不含任何决策诉求）。"""
    s = (text or "").strip()
    if not s:
        return False
    if _SCOPE_ONLY_KEEP_RE.search(s):
        return False
    return bool(_SCOPE_ONLY_HEAD_RE.match(s) or _SCOPE_ONLY_INLINE_RE.search(s))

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
    def extract_pending_items(text: str, include_checked: bool = False) -> List[Dict[str, Any]]:
        """从阶段产出文档中提取「待确认事项」章节下的决策条目。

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
        已确认项用 `- [x]`。

        `include_checked=False`（默认，历史口径）：只返回未勾选项——门禁曾据此判定
        「`- [x]` = 已确认」。**该假设已被证伪**（2026-12-01 诊断：模型会自行预勾选，
        `human_confirmed_items` 为空也有整章 `[x]`），门禁改用 `derive_pending_items`。
        `include_checked=True`：连同已勾选项一并返回（`checked=True` 标记），供门禁
        把「模型预勾选」也当成待人工复核的条目。
        返回去重、保持顺序的 `[{text, checked, suggestion, impact, needs_input,
        input_hint, confirmation}, ...]`。
        """
        if not text:
            return []
        items: List[Dict[str, Any]] = []
        capture = False
        capture_level = 0
        cur: Optional[Dict[str, Any]] = None
        cur_checked = False  # 当前 cur 是否为已勾选（- [x]）项

        def _new_item(txt: str) -> Dict[str, Any]:
            return {"text": txt, "checked": False, "suggestion": "", "impact": "",
                    "needs_input": False, "input_hint": "", "confirmation": ""}

        def _flush() -> None:
            nonlocal cur, cur_checked
            if cur is not None:
                # include_checked=False 保持历史口径（只收未勾选）；
                # True 时勾选状态由 checked 字段表达，由调用方决定是否视为待确认。
                if (cur["text"] and not is_placeholder_pending_item(cur["text"])
                        and (include_checked or not cur["checked"])):
                    items.append(cur)
                cur = None
                cur_checked = False

        for line in text.splitlines():
            m = _PENDING_SECTION_RE.match(line)
            if m:
                level = len(m.group(1))
                title = m.group(2).strip()
                if is_pending_heading(title):
                    _flush()
                    capture = True
                    capture_level = level
                    continue
                # 遇到其他同级或更高级标题 → 结束待确认事项捕获块。
                # 必须先把 cur 收尾入列再清空：multi_doc 草稿里各「## 子阶段：X」边界会走到这里，
                # 若直接丢 cur，上一子阶段「待确认事项」的最后一条会被静默吞掉（子阶段待确认项缺失）。
                if capture and level <= capture_level:
                    _flush()
                    capture = False
                continue
            if not capture:
                continue
            u = _PENDING_UNCHECKED_RE.match(line)
            ck = _PENDING_CHECKED_RE.match(line)
            if u or ck:
                # 关键修复：`- [x]` 主项行也必须关闭上一条 cur，否则其 `- 建议：`/`- 影响：` 子行
                # 会被错误吸附到上一条未勾选事项上，造成「待确认事项与建议错位」（如未勾选项
                # 借走了下一条已勾选项的 建议 / 影响）。
                _flush()
                cur = _new_item((u or ck).group(1).strip())
                cur_checked = bool(ck)
                cur["checked"] = cur_checked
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
                _flush()
                cur = _new_item(t.group(1).strip())
        _flush()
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
            # in_confirmed 只读不改，不需要 nonlocal（它在外层循环里被赋值）
            nonlocal cur, cur_checked
            if cur is not None:
                # 已确认章节：所有主项均算已确认；待确认章节：仅 [x] 算（历史兼容）
                if ((in_confirmed or cur_checked) and cur["text"]
                        and not is_placeholder_pending_item(cur["text"])
                        and cur["text"] not in seen):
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
                if is_confirmed_heading(title):
                    _flush()
                    capture = True
                    capture_level = level
                    in_confirmed = True
                    continue
                if is_pending_heading(title):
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
            pl = _PENDING_PLAIN_RE.match(line)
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
            # 与本阶段门禁同一判据：只认人工确认痕（上游模型自勾选同样不算确认）
            up_state = await self.state.get_state(requirement_id, up, codebase_id) or {}
            items = self.derive_pending_items(
                content, up_state.get(HUMAN_CONFIRMED_ITEMS_KEY))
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

    @staticmethod
    def derive_pending_items(content: str,
                             human_confirmed: List[str] = None) -> List[Dict[str, Any]]:
        """门禁与看板共用的待确认事项判据：**只认人工确认痕，不信任文档勾选状态**。

        为什么需要（2026-12-01 诊断）：旧口径「`- [ ]` = 待确认、`- [x]` = 已确认」给了
        模型两条静默绕过门禁的路——①在「待确认事项」章节直接预勾选 `- [x]`；
        ②把未拍板的决策直接写进「已确认事项」章节（实测样本：18 个决策项全部
        由模型自写 `[x]`，`human_confirmed_items` 为空，阶段照样确认通过）。
        红线「自述不是证据」在此落地：确认状态以 `stage_states.human_confirmed_items`
        （唯一写入点 `confirm_pending_item`）为准，文档里的勾选框只是展示。

        三类来源合并（按 text 去重）：
        1) 「待确认事项」章节未勾选 `- [ ]`（原有口径）；
        2) 「待确认事项」章节模型预勾选 `- [x]`（`checked=True`）；
        3) 「已确认事项」章节中无人工确认痕的条目（`source_section="confirmed"`，
           模型直接写成"已确认" = 更隐蔽的自勾选）。
        每条先按文案模糊匹配（`match_decision_text`，与确认动作同口径）减去
        `human_confirmed_items`——人工确认过的条目不重复出现。

        另：纯「调研范围声明」（`is_scope_only_item`，如「本次调研未包含某系统代码」）
        一律不返回——它不是决策点，而按系统推进时每份产出都会写一条，需求级聚合后会
        长期挂在看板上（实测让人误以为绑定丢了）。
        返回条目带 `checked` / `source_section`，UI 据此提示「模型自述已确认，需人工复核」。
        """
        if not content:
            return []
        human = [str(t or "").strip() for t in (human_confirmed or []) if str(t or "").strip()]

        def _human_confirmed(text: str) -> bool:
            if not human:
                return False
            try:
                return match_decision_text(text, human) is not None
            except Exception:
                return text in human

        out: List[Dict[str, Any]] = []
        seen: set = set()
        for it in PendingExtractMixin.extract_pending_items(content, include_checked=True):
            t = (it.get("text") or "").strip()
            if not t or t in seen or _human_confirmed(t) or is_scope_only_item(t):
                continue
            seen.add(t)
            it["source_section"] = "pending"
            out.append(it)
        for it in PendingExtractMixin.extract_confirmed_items(content):
            t = (it.get("text") or "").strip()
            if not t or t in seen or _human_confirmed(t) or is_scope_only_item(t):
                continue
            seen.add(t)
            out.append({
                "text": t,
                "checked": True,
                "source_section": "confirmed",
                "suggestion": it.get("suggestion", ""),
                "impact": it.get("impact", ""),
                "needs_input": it.get("needs_input", False),
                "input_hint": it.get("input_hint", ""),
                "confirmation": it.get("confirmation", ""),
                "decision": it.get("decision", ""),
            })
        return out

    @staticmethod
    def derive_confirmed_items(content: str,
                               pending_items: List[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """看板「已确认事项」判据：文档已确认条目减去仍待人工确认的条目。

        与 `derive_pending_items` 成对，共同守住「自述不是证据」：后者只认
        `human_confirmed_items`，模型自写进「## 已确认事项」却无人工痕的条目仍算待确认。
        早期 UI 直接用 `extract_confirmed_items` 渲染绿色「已确认」区，未与待确认区做互斥，
        导致同一条决策同时出现在「待确认（模型自述已确认 · 需人工复核）」和「已确认
        （可重新确认）」，状态自相矛盾（2026-12-23 截图实测，全阶段公共路径）。
        这里以 `pending_items` 为唯一反向判据（`match_decision_text` 同口径）过滤，
        任一阶段的已确认区都不再冒充人工闭环。
        """
        items = PendingExtractMixin.extract_confirmed_items(content or "")
        pending_texts = [str(p.get("text") or "").strip() for p in (pending_items or [])]
        pending_texts = [t for t in pending_texts if t]
        if not pending_texts:
            return items
        return [it for it in items
                if match_decision_text(it.get("text"), pending_texts) is None]

    def stage_pending_scope(self, stage_id: str) -> str:
        """阶段待确认事项的归属范围：`requirement`（需求级）或 `codebase`（默认，绑定级）。

        归属声明在 sdlc.yaml 阶段定义的 `pending_scope` 字段（如 research）：
        research 的「决策未拍板」是需求级语义——换一个代码库绑定不应绕过门禁
        （2026-12-01 诊断：11-20 两次分钟级成功重跑都是拦 A 绑定后跑 B 绑定）。
        未声明或阶段未知一律回落 `codebase`：多绑定互不干扰是既有显式设计
        （见 `_pending_from_inputs`），不能因为聚合方便就全阶段改归属。
        """
        try:
            return (self.get_stage(stage_id) or {}).get("pending_scope") or "codebase"
        except Exception:
            return "codebase"

    async def get_own_content_pending(self, requirement_id: str, stage_id: str,
                                      codebase_id: str = None) -> List[Dict[str, Any]]:
        """本阶段**产出文档**中的待确认事项（不含 review 范围 4 要素，见 `get_own_pending`）。

        `pending_scope=codebase`（默认）：只看当前绑定（含共享记录回落）的产出，
        行为与历史完全一致，条目不带来源标注。

        `pending_scope=requirement`（需求级归属）：聚合同需求**所有绑定**的同阶段
        产出，并把人工确认痕合并成一个跨绑定确认池——决策是需求级语义，
        在任一绑定上人工确认过即算确认（否则会出现「在 A 上确认了、B 上还拦着
        同一条」的重复确认）。其它绑定来的条目带 `codebase_id` / `codebase_name`
        来源标注，当前绑定的条目不标注（UI 不给它加「来自其它绑定」徽章）。

        判据与单绑定口径一致（`derive_pending_items`：只认人工确认痕）；
        读不到绑定列表（文件后端 / DB 不可达）时安全回落为只看当前绑定。
        """
        own = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        cur = codebase_id or ""
        if self.stage_pending_scope(stage_id) != "requirement":
            return self.derive_pending_items(
                own.get("draft_content") or own.get("confirmed_content") or "",
                own.get(HUMAN_CONFIRMED_ITEMS_KEY))

        # ---- 需求级聚合 ----
        try:
            binds = await self.forge_db.list_codebase_bindings(requirement_id) or []
        except Exception as e:
            logger.warning(f"读取代码库绑定失败，需求级待确认回落为只看当前绑定"
                           f"（req={requirement_id}）: {e}")
            binds = []
        states: List[Dict[str, Any]] = [own]
        for b in binds:
            bid = b.get("id") or ""
            if not bid or bid == cur:
                continue
            states.append(await self.state.get_state(requirement_id, stage_id, bid) or {})
        # 确认痕合并池：任一绑定上的人工确认都算数（需求级决策只拍板一次）。
        human_pool: List[str] = []
        for st in states:
            for t in (st.get(HUMAN_CONFIRMED_ITEMS_KEY) or []):
                t = str(t or "").strip()
                if t:
                    human_pool.append(t)
        items: List[Dict[str, Any]] = []
        seen: set = set()
        # 当前绑定的状态在最前：同文案条目以当前绑定版本为准（不带来源徽章）。
        foreign_meta: List[Dict[str, str]] = []
        for b in binds:
            bid = b.get("id") or ""
            if bid and bid != cur:
                foreign_meta.append({"id": bid, "name": b.get("name") or ""})
        for idx, st in enumerate(states):
            content = st.get("draft_content") or st.get("confirmed_content") or ""
            if not content:
                continue
            for it in self.derive_pending_items(content, human_pool):
                t = it["text"]
                if t in seen:
                    continue
                seen.add(t)
                if idx > 0:
                    meta = foreign_meta[idx - 1] if idx - 1 < len(foreign_meta) else {}
                    it["codebase_id"] = meta.get("id") or ""
                    it["codebase_name"] = meta.get("name") or ""
                items.append(it)
        return items

    async def get_own_pending(self, requirement_id: str, stage_id: str,
                              codebase_id: str = None) -> List[Dict[str, Any]]:
        """**本系统**本阶段**自身**仍未确认的待确认事项（确认 / 运行本阶段前的门禁）。

        所有阶段统一启用「自身待确认门禁」：产出文档中的决策项（含模型预勾选与
        自写进「已确认事项」的条目，见 `derive_pending_items`）须先逐项人工确认后，
        才能「运行 / 重新运行 / 确认 / 重新确认」——否则等于把尚未决断的决策直接固化进下游。
        阶段声明的 `pending_scope` 决定产出扫描范围（见 `get_own_content_pending`）：
        `requirement`（research）聚合全部绑定、确认痕合并池——换绑定绕不过门禁；
        默认 `codebase` 只看当前绑定。
        其中 review 阶段额外包含「评审范围 4 要素」（代码分支 / 本地代码库地址 /
        代码时间范围 / 提交记录匹配关键字）——范围要素始终绑定级（评审对象就是
        该绑定的代码），不受 pending_scope 影响。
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
        items.extend([it for it in await self.get_own_content_pending(
            requirement_id, stage_id, codebase_id)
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

        **人工确认痕（`HUMAN_CONFIRMED_ITEMS_KEY`）是权威来源，必须并入**（2026-12-19 死循环
        修复）：逐条确认的人只点了「确认」，未必每次都重写整篇文档；带反馈重跑时模型又常把
        `## 已确认事项` 章节删掉或换措辞改写。若只读文档章节，重跑一次就把用户确认过的决策
        忘掉 → 提示词不再注入、对齐不再回填 → 门禁再次要求确认同一条 → 死循环。
        这里以文档条目为主体（带完整 decision / impact），再把痕里"文档没有"的条目补进来；
        决策意见取文档里匹配项的，痕本身只有 text，不编造结论。
        """
        st = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        content = st.get("draft_content") or st.get("confirmed_content") or ""
        items = self.extract_confirmed_items(content) if content else []
        human = [str(t or "").strip() for t in
                 (st.get(HUMAN_CONFIRMED_ITEMS_KEY) or []) if str(t or "").strip()]
        if not human:
            return items
        doc_texts = [(it.get("text") or "").strip() for it in items if (it.get("text") or "").strip()]
        for t in human:
            # 文档里已有该条（同文案 / 换措辞命中）→ 保留文档版本（含 decision），不重复补
            if match_decision_text(t, doc_texts) is not None:
                continue
            items.append({
                "text": t, "suggestion": "", "impact": "", "needs_input": False,
                "input_hint": "", "confirmation": "", "decision": "",
            })
        return items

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
