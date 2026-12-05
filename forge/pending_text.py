"""待确认 / 已确认章节的纯文本处理（无状态、无 self、无业务依赖）。

**为什么是顶层模块而不是 `pending/` 包内文件**：本模块要被 `store.state_store`
（存储层）直接调用。若放进 `forge.pending` 包，导入时会先执行
`pending/__init__.py`，进而拉起 `pending_mixin → pending_extract →
stage_ledger → ledger 包`，与 store 形成环，只能靠函数内 import + try/except
掩盖——那正是本次解耦要消除的层次倒置。放在顶层后依赖方向恒为
`store → pending_text`、`pending.pending_separate → pending_text`，单向无环。

这些函数原为 `PendingSeparateMixin` 的 `@staticmethod`，迁移时保持逐行等价：
- `separate_confirmed`：把「待确认事项」里误写的 `- [x]` 整体迁到「已确认事项」；
- 其余为条目块定位 / 改写 / 追加的辅助函数。

`PendingSeparateMixin` 保留同名方法并委托到此处，调用点无需改动。
"""

import logging
import re
from typing import Iterable, List, Tuple

from .stage_constants import (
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
    match_decision_text,
)

logger = logging.getLogger(__name__)


def dedup_confirmed_section(lines: List[str]) -> List[str]:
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


def block_subline(block: List[str], pattern) -> str:
    """取条目块内首条匹配 `pattern` 的子行值（去空白）；无则空串。"""
    for ln in block[1:]:
        m = pattern.match(ln)
        if m:
            return m.group(1).strip()
    return ""


def block_decision(block: List[str]) -> str:
    """条目块当前承载的决策值：决策意见 > 确认（历史子行） > 建议（旧格式）。"""
    for pat in (_PENDING_DECISION_RE, _PENDING_CONFIRM_RE, _PENDING_SUGGEST_RE):
        val = block_subline(block, pat)
        if val:
            return val
    return ""


def to_confirmed_block(block: List[str], decision_input: str = "") -> List[str]:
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
        decision = block_decision(block)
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


def collect_item_block(lines: List[str], idx: int) -> (List[str], int):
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


def append_confirmed_section(lines: List[str], blocks: List[List[str]]) -> List[int]:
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
                        blk, be = collect_item_block(lines, t)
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
                blk, be = collect_item_block(lines, t)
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
        append_confirmed_section(new_lines, [move_lines])
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(new_lines))
    return cleaned.strip() + "\n"


# ---------------------------------------------------------------------------
# 已确认事项的「来源分栏」：人工逐项确认 vs 模型自声明
# ---------------------------------------------------------------------------

# 人工确认记录条数上限：去重追加，超限丢最旧的（state 记录不无限膨胀）
HUMAN_CONFIRMED_CAP = 200


def item_main_text(line: str) -> str:
    """取条目主项行（`- [ ] xxx` / `- [x] xxx`）的文案；非条目行返回空串。"""
    if not line:
        return ""
    m = _PENDING_CHECKED_RE.match(line) or _PENDING_UNCHECKED_RE.match(line)
    return m.group(1).strip() if m else ""


def _confirmed_item_groups(text: str) -> List[List[str]]:
    """把文本按「已确认主项」切块，每块为主项行 + 其子行。

    只认 `- [x]` 主项。标题、说明段落、表格等非条目内容**不产出**——这些内容没有
    「谁确认的」归属，塞进任一侧都会给来源分栏造假证据（尤其不能塞进人工侧）。
    """
    groups: List[List[str]] = []
    lines = (text or "").splitlines()
    i, n = 0, len(lines)
    while i < n:
        if _PENDING_CHECKED_RE.match(lines[i]):
            block, end = collect_item_block(lines, i)
            groups.append(block)
            i = max(end, i + 1)
            continue
        i += 1
    return groups


def _truncate(text: str, max_chars: int) -> str:
    if max_chars is None or max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n…(已截断)"


def split_confirmed_by_source(text: str, human_items: Iterable[str] = (),
                              max_chars: int = 1800) -> Tuple[str, str]:
    """把「已确认事项」章节按**来源**切成两段：(人工逐项确认, 模型自声明)。

    为什么必须分栏（2026-11-30）：该章节是阶段产出的一部分，`- [x]` 既可能来自用户在
    卡片上逐条点过确认的决策，也可能是模型自己写下的结论；而反思提示词此前把整章当作
    「既定事实」并据此判 met=true。于是模型只要在产出里补一条
    `- [x] 需求不涉及到前端变动` 或 `- [x] 已完成代码分析`，自己的硬性验收项就自动通过
    （作者给自己判卷）。分栏后只有真实的人工逐项确认记录
    （`stage_states.human_confirmed_items`，唯一写入点是 `confirm_pending_item`）
    才是正向证据；模型自声明一律降级为「待核对线索」。

    text: `## 已确认事项` 章节原文（可含多个同类区块拼接）。
    human_items: 人工确认过的条目文案（无需规范化，内部走 `match_decision_text`
        分层匹配：规范化精确 → 剥括注 → 相似度）。
    max_chars: 每段各自的字符预算。None/0 = 不截断。

    返回 ("", "") 表示该章节没有任何条目。
    """
    groups = _confirmed_item_groups(text)
    if not groups:
        return "", ""
    humans = [str(t).strip() for t in (human_items or []) if str(t or "").strip()]
    human_blocks: List[str] = []
    model_blocks: List[str] = []
    for block in groups:
        label = item_main_text(block[0])
        is_human = bool(label and humans
                        and match_decision_text(label, humans) is not None)
        (human_blocks if is_human else model_blocks).append("\n".join(block).strip())
    return (_truncate("\n".join(human_blocks), max_chars),
            _truncate("\n".join(model_blocks), max_chars))
