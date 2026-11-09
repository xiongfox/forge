"""已确认事项块渲染与「待确认/已确认」分离。"""

import logging
import re

from typing import List
from ..stage_constants import (
    _PENDING_SECTION_RE,
    _PENDING_HEADING_RE,
    _PENDING_UNCHECKED_RE,
    _PENDING_CHECKED_RE,
    _PENDING_SUGGEST_RE,
    _PENDING_IMPACT_RE,
    _PENDING_INPUT_RE,
    _PENDING_CONFIRM_RE,
    _PENDING_DECISION_RE,
    _CONFIRMED_HEADING_RE,
)

logger = logging.getLogger(__name__)

class PendingSeparateMixin:
    """已确认事项块渲染与「待确认/已确认」分离。"""

    @staticmethod
    def _dedup_confirmed_section(lines: List[str]) -> List[str]:
        """删除 `## 已确认事项` 章节内文案（主项文本）重复的条目，保留首次出现及其子行。"""
        out: List[str] = []
        in_confirmed = False
        confirmed_level = 0
        seen: set = set()
        i, n = 0, len(lines)
        while i < n:
            ln = lines[i]
            m = _PENDING_SECTION_RE.match(ln)
            if m and _CONFIRMED_HEADING_RE.search(m.group(2).strip()):
                in_confirmed = True
                confirmed_level = len(m.group(1))
                out.append(ln)
                i += 1
                continue
            if m and in_confirmed and len(m.group(1)) <= confirmed_level:
                in_confirmed = False
            if in_confirmed:
                ck = _PENDING_CHECKED_RE.match(ln)
                u = _PENDING_UNCHECKED_RE.match(ln)
                if ck or u:
                    text = (ck or u).group(1).strip()
                    if text in seen:
                        # 跳过该条目块（含子行），直到下一个主项 / 标题 / 空行
                        j = i + 1
                        while j < n:
                            nx = lines[j]
                            if nx.strip() == "" or _PENDING_SECTION_RE.match(nx):
                                break
                            if re.match(r"^\s+", nx):
                                j += 1
                                continue
                            if (_PENDING_SUGGEST_RE.match(nx) or _PENDING_IMPACT_RE.match(nx)
                                    or _PENDING_INPUT_RE.match(nx) or _PENDING_CONFIRM_RE.match(nx)
                                    or _PENDING_DECISION_RE.match(nx)):
                                j += 1
                                continue
                            break
                        i = j
                        continue
                    seen.add(text)
                    out.append(ln)
                    i += 1
                    continue
            out.append(ln)
            i += 1
        return out

    @staticmethod
    def _block_subline(block: List[str], pattern) -> str:
        """取条目块内首条匹配 `pattern` 的子行值（去空白）；无则空串。"""
        for ln in block[1:]:
            m = pattern.match(ln)
            if m:
                return m.group(1).strip()
        return ""

    @staticmethod
    def _block_decision(block: List[str]) -> str:
        """条目块当前承载的决策值：决策意见 > 确认（历史子行） > 建议（旧格式）。"""
        for pat in (_PENDING_DECISION_RE, _PENDING_CONFIRM_RE, _PENDING_SUGGEST_RE):
            val = PendingSeparateMixin._block_subline(block, pat)
            if val:
                return val
        return ""

    @staticmethod
    def _to_confirmed_block(block: List[str], decision_input: str = "") -> List[str]:
        """把「待确认」条目块改写为「已确认」块：`- 建议：` → `- 决策意见：`。

        规则（对应产品口径：已确认事项只展示决策意见，不展示建议）：
        - 决策值 = 用户确认时填写的意见；**未填写则沿用本条建议原文**（用户直接采纳建议）；
          两者都没有时回退块内历史 `- 确认：` 值，仍为空则不写该行（不编造结论）。
        - 原 `- 建议：` / `- 确认：` 子行一律从块内移除，避免同一结论重复两行、
          也避免下游把「建议」误读成尚未采纳的方案。
        - 其余子行（影响 / 需输入 / 缩进正文）原样保留。

        幂等：对已是「决策意见」形态的块再次调用结果不变（重跑对齐 / 重新确认复用同一路径）。
        """
        if not block:
            return block
        decision = (decision_input or "").strip()
        if not decision:
            decision = PendingSeparateMixin._block_decision(block)
        # 用户输入可能来自 textarea（含换行），压成单行以免破坏 Markdown 列表结构
        decision = re.sub(r"\s*\n+\s*", " ", decision).strip()
        out: List[str] = [block[0]]
        if decision:
            out.append(f"  - 决策意见：{decision}")
        for ln in block[1:]:
            if (_PENDING_SUGGEST_RE.match(ln) or _PENDING_CONFIRM_RE.match(ln)
                    or _PENDING_DECISION_RE.match(ln)):
                continue  # 已被决策意见取代
            out.append(ln)
        return out

    @staticmethod
    def _collect_item_block(lines: List[str], idx: int) -> (List[str], int):
        """收集下标 `idx` 处主项（`- [ ]` / `- [x]`）的完整条目块：主项行 + 其后续子行
        （缩进行，或紧邻的「建议 / 影响 / 需输入 / 确认」子行），直到遇到下一个主项 /
        标题 / 空行即结束。

        返回 (block_lines, end)：block_lines 为块内各行文本（含主项），end 为块后第一行的下标
        （用于倒序删除）。
        """
        block_lines: List[str] = [lines[idx]]
        j = idx + 1
        while j < len(lines):
            ln = lines[j]
            if ln.strip() == "" or _PENDING_SECTION_RE.match(ln):
                break
            # 缩进行 → 子行
            if re.match(r"^\s+", ln):
                block_lines.append(ln)
                j += 1
                continue
            # 未缩进但属于已知的子行语义（建议 / 影响 / 需输入 / 确认 / 决策意见）→ 仍归本条目
            if (_PENDING_SUGGEST_RE.match(ln) or _PENDING_IMPACT_RE.match(ln)
                    or _PENDING_INPUT_RE.match(ln) or _PENDING_CONFIRM_RE.match(ln)
                    or _PENDING_DECISION_RE.match(ln)):
                block_lines.append(ln)
                j += 1
                continue
            break  # 下一个主项 → 块结束
        return block_lines, j

    @staticmethod
    def _append_confirmed_section(lines: List[str], blocks: List[List[str]]) -> List[int]:
        """把若干条目块追加到文档的「## 已确认事项」章节（不存在则新建于文末）。

        返回每个块首行在 `lines` 中的最终下标列表（供后续追加「- 确认：」子行定位）。
        """
        if not blocks:
            return []
        # 找已有「已确认事项」章节
        heading_idx = -1
        heading_level = 0
        for i, ln in enumerate(lines):
            m = _PENDING_SECTION_RE.match(ln)
            if m and _CONFIRMED_HEADING_RE.search(m.group(2).strip()):
                heading_idx = i
                heading_level = len(m.group(1))
                break
        starts: List[int] = []
        if heading_idx == -1:
            # 新建章节于文末
            while lines and lines[-1].strip() == "":
                lines.pop()
            lines.append("")
            lines.append("## 已确认事项")
            base = len(lines)
            for blk in blocks:
                for ln in blk:
                    lines.append(ln)
                starts.append(base)
                base = len(lines)
                lines.append("")
            while lines and lines[-1].strip() == "":
                lines.pop()
            return starts
        # 已有章节：定位章节结束（下一个同级或更高级标题，或文末）
        end = len(lines)
        for i in range(heading_idx + 1, len(lines)):
            m = _PENDING_SECTION_RE.match(lines[i])
            if m and len(m.group(1)) <= heading_level:
                end = i
                break
        # 在章节末尾（end 之前）插入，倒序插入以保持块顺序
        if end > 0 and lines[end - 1].strip() != "":
            lines.insert(end, "")
            end += 1
        for blk in reversed(blocks):
            lines.insert(end, "")
            for ln in reversed(blk):
                lines.insert(end, ln)
            starts.append(end)
        starts.reverse()
        return starts

    @staticmethod
    def separate_confirmed(text: str) -> str:
        """把「待确认事项」章节内**误写的已确认项**（`- [x]`）连同其所属小标题，整体迁移到
        独立的「已确认事项」章节，并清理被掏空的子标题与彻底空的待确认章节，保证落库文档两个
        章节语义纯净、严格分离：

        - **待确认事项**：只剩仍需拍板的 `- [ ]`（及其小标题 / 表格 / 说明）；
        - **已确认事项**：已闭环 / 模型主动判定的 `- [x]` 结论（连同原小标题，保留上下文）。

        典型场景（设计阶段合并产出）：`## 九、待确认事项` 整段都是 `[x]` 结论 + `### 9.1…9.8`
        小标题——本函数会把这 8 个小标题连同其 `[x]` 项整体迁入「已确认事项」，并删除已掏空的
        第九章；仅含表格（无 checkbox）的待确认章节（如 `## 七`）原样保留；结尾的
        `## 待确认事项`（结论「不涉及前端变动」`[x]`）整段迁入后自身被删除。

        与 confirm_pending_item 的区别：那是「用户逐项确认」时把 `- [ ]` 改 `[x]` 并迁移；
        本函数不依赖用户操作，对**模型一次生成**的产出做被动分离，无论模型是否遵守约定，最终
        落库文档都保证「待确认章节只有 `[ ]`、已确认内容只在已确认章节」。research 等不产出
        待确认章节的阶段原样返回。
        """
        if not text or "[x]" not in text:
            return text
        lines = text.splitlines()
        n = len(lines)
        _ITEM = re.compile(r"^\s*-\s*\[( |x)\]\s*(.*)$")

        # 1) 定位所有「待确认事项」章节 [start, end)
        sections: List[tuple] = []  # (start, end, level)
        i = 0
        while i < n:
            m = _PENDING_SECTION_RE.match(lines[i])
            if m and _PENDING_HEADING_RE.search(m.group(2).strip()):
                level = len(m.group(1))
                end = n
                for j in range(i + 1, n):
                    m2 = _PENDING_SECTION_RE.match(lines[j])
                    if m2 and len(m2.group(1)) <= level:
                        end = j
                        break
                sections.append((i, end, level))
                i = end
            else:
                i += 1
        if not sections:
            return text

        del_set: set = set()
        move_lines: List[str] = []
        remove_sections: List[tuple] = []  # 彻底空的待确认章节 (start, end)

        for (s, e, level) in sections:
            # 章节内小标题（更深一级）
            subheads: List[tuple] = []
            k = s + 1
            while k < e:
                hm = _PENDING_SECTION_RE.match(lines[k])
                if hm and len(hm.group(1)) > level:
                    h_end = e
                    for kk in range(k + 1, e):
                        hm2 = _PENDING_SECTION_RE.match(lines[kk])
                        if hm2 and len(hm2.group(1)) <= len(hm.group(1)):
                            h_end = kk
                            break
                    subheads.append((k, h_end))
                    k = h_end
                else:
                    k += 1

            # 被掏空的小标题：其范围内无 [ ] 项（只有 [x] 项 / 空白）→ 整体迁移
            emptied: set = set()
            for (hk, he) in subheads:
                has_pending = any(
                    (_ITEM.match(lines[t]) and _ITEM.match(lines[t]).group(1) == " ")
                    for t in range(hk, he)
                )
                if not has_pending:
                    emptied.add((hk, he))

            section_move: List[str] = []
            # 标记哪些行落在小标题范围内
            in_sub = [False] * n
            for (hk, he) in subheads:
                for t in range(hk, he):
                    in_sub[t] = True

            for (hk, he) in subheads:
                if (hk, he) in emptied:
                    for t in range(hk, he):
                        if t not in del_set:
                            del_set.add(t)
                            section_move.append(lines[t])
                else:
                    t = hk + 1
                    while t < he:
                        im = _ITEM.match(lines[t])
                        if im and im.group(1) == "x":
                            blk, be = PendingSeparateMixin._collect_item_block(lines, t)
                            for u in range(t, be):
                                if u not in del_set:
                                    del_set.add(u)
                                    section_move.append(lines[u])
                            t = be
                        else:
                            t += 1
            # 顶层（不在任何小标题下）的 [x] 项块
            t = s + 1
            while t < e:
                if in_sub[t]:
                    t += 1
                    continue
                im = _ITEM.match(lines[t])
                if im and im.group(1) == "x":
                    blk, be = PendingSeparateMixin._collect_item_block(lines, t)
                    for u in range(t, be):
                        if u not in del_set:
                            del_set.add(u)
                            section_move.append(lines[u])
                    t = be
                else:
                    t += 1

            move_lines.extend(section_move)

            # 整段删除判定：删除 [x] 后，章节内既无 [ ] 项也无表格行 → 视为彻底空，删除整段
            remaining_pending = any(
                (_ITEM.match(lines[t]) and _ITEM.match(lines[t]).group(1) == " ")
                for t in range(s, e) if t not in del_set
            )
            remaining_table = any(
                lines[t].lstrip().startswith("|") for t in range(s, e) if t not in del_set
            )
            if not remaining_pending and not remaining_table:
                for t in range(s, e):
                    del_set.add(t)

        if not del_set:
            return text

        new_lines = [ln for idx, ln in enumerate(lines) if idx not in del_set]
        if move_lines:
            # 迁入「已确认事项」章节（不存在则新建于文末）
            PendingSeparateMixin._append_confirmed_section(new_lines, [move_lines])
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(new_lines))
        return cleaned.strip() + "\n"
