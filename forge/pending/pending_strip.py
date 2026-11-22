"""剥离待确认章节、元注释与自述旁白。"""

import logging
import re

from typing import List
from ..stage_constants import (
    _PENDING_SECTION_RE,
    _PENDING_HEADING_RE,
    _PENDING_UNCHECKED_RE,
    _PENDING_CHECKED_RE,
    _PENDING_TODO_RE,
    _CONFIRMED_HEADING_RE,
)

from .pending_common import (
    _META_PREAMBLE_RE,
    _NARRATION_CONTAINS_RE,
    _NARRATION_START_RE,
    _SELF_ANSWERED_ENTITY_RE,
    _SELF_ANSWERED_VERIFY_RE,
    _INNER_TAG_RE,
    _TOOL_TAG_NAMES,
    _TOOL_TAG_RE,
)
from .pending_extract import PendingExtractMixin
from .pending_separate import PendingSeparateMixin

logger = logging.getLogger(__name__)

class PendingStripMixin:
    """剥离待确认章节、元注释与自述旁白。"""

    @staticmethod
    def strip_pending_section(text: str) -> str:
        """把「待确认事项」与「已确认事项」章节**就地转换**为「已确认决策」块，用于注入
        下游 / 下游子阶段提示词的上下文。

        背景：上游阶段进入下游时必然已全部确认（运行门禁保证无未勾选项）。早期实现把这两类
        章节整体剥掉，但章节里的 `- 确认：<值>` 子行承载着用户拍板的具体结论（如字段映射表、
        标准字典对照）——「决策上下文仍保留在文档正文中」只是对模型的提示词约定，并非保证；
        模型把决策只写进清单而不写进正文时，下游就拿不到关键决策输入。因此本函数不再丢弃章节，
        而是**改写为决策台账**注入下游：

          - 章节标题 → `已确认决策（用户已拍板，直接采用，勿重新列入待确认事项）`，
            下游不会把它误读为「还需确认」；
          - `- [x] 主项` → 去掉勾选框保留为 `- 主项`；
          - 子行统一归一为 `- 决策意见：`（= 用户确认时填写的意见，未填写即建议原文）——
            旧的 `- 建议：` / `- 确认：` 两行在此收敛成一行，下游不会把「建议」误读成
            尚未采纳的方案；`- 影响：` / `- 需输入：` / 缩进内容 / 小节标题 / 表格原样保留，
            **用户填入的确认结论由此保证到达下游**；
          - 未勾选 `- [ ]` 项不应出现在已确认产出中（门禁保证）；若因异常残留，防御式
            丢弃该项及其子行并告警，避免把未拍板事项伪装成决策注入下游。

        只影响注入下游的上下文，不影响最终保存的草稿与门禁检测（草稿单独保存，门禁直接读
        原始已确认产出，都不经过本函数）。无任何命中章节时原文原样返回。
        """
        if not text:
            return text
        lines = text.splitlines()
        out: List[str] = []
        i, n = 0, len(lines)
        replaced_any = False
        while i < n:
            m = _PENDING_SECTION_RE.match(lines[i])
            if m and (_PENDING_HEADING_RE.search(m.group(2).strip())
                      or _CONFIRMED_HEADING_RE.search(m.group(2).strip())):
                level = len(m.group(1))
                # 章节范围 [i, end)：到下一个同级或更高级标题为止
                end = n
                for j in range(i + 1, n):
                    m2 = _PENDING_SECTION_RE.match(lines[j])
                    if m2 and len(m2.group(1)) <= level:
                        end = j
                        break
                out.append(f"{'#' * level} 已确认决策（用户已拍板，直接采用，勿重新列入待确认事项）")
                kept_any = False
                k = i + 1
                while k < end:
                    ln = lines[k]
                    if _PENDING_UNCHECKED_RE.match(ln):
                        logger.warning(
                            "strip_pending_section：已确认产出中仍残留未勾选项，已从下游上下文丢弃：%s",
                            ln.strip()[:120])
                        _blk, k2 = PendingSeparateMixin._collect_item_block(lines, k)
                        k = k2
                        continue
                    ck = _PENDING_CHECKED_RE.match(ln)
                    if ck:
                        # 去掉勾选框，保留主项；子行统一归一为「决策意见」（旧文档里残留的
                        # 建议 / 确认在这里收敛，下游不会把「建议」当成未定的方案）
                        blk, k2 = PendingSeparateMixin._collect_item_block(lines, k)
                        norm = PendingSeparateMixin._to_confirmed_block(blk)
                        norm[0] = re.sub(r"^\s*[-*]\s*\[[xX]\]\s+", "- ", norm[0], count=1)
                        out.extend(norm)
                        kept_any = True
                        k = k2
                        continue
                    if ln.strip():
                        kept_any = True
                    out.append(ln)
                    k += 1
                if not kept_any:
                    out.pop()  # 章节无实际内容 → 撤掉占位标题
                else:
                    replaced_any = True
                    out.append("")
                i = end
                continue
            out.append(lines[i])
            i += 1
        if not replaced_any:
            return text
        cleaned = "\n".join(out)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip() + "\n"

    @staticmethod
    def strip_meta_preamble(text: str, max_lines: int = 15) -> str:
        """剥掉交付文档最前面的「过程独白 / 元注释」段落（保存草稿前调用）。

        模型偶尔把「I'll proceed with the analysis based on the … provided in the prompt」
        「让我基于…资料撰写报告」这类自述性语句写在正文开头——它们属于过程独白，不是交付内容，
        不应进入阶段产出文档。策略：从文档头部逐段删除命中 _META_PREAMBLE_RE 的段落，遇到第一段
        「正文」即停（结构行 #/>/-/```/表格/有序列表，或未命中元注释模式的普通行），保守不误删真实内容。
        """
        if not text:
            return text
        lines = text.split("\n")
        i, removed = 0, 0
        while i < len(lines) and removed < max_lines:
            s = lines[i].strip()
            if not s:                       # 开头空行：跳过（不计入删除配额）
                i += 1
                continue
            # 结构行（标题 / 引用 / 列表 / 代码块 / 表格 / 有序列表）视为正文起点，停止剥离
            if s[0] in "#>-*|`" or re.match(r"^\d+[.)]", s):
                break
            if not _META_PREAMBLE_RE.match(s):
                break                       # 普通正文行：停止剥离
            j = i                           # 命中元注释 → 删除整段（到空行 / 文件尾）
            while j < len(lines) and lines[j].strip():
                j += 1
            removed += (j - i)
            i = j
        return "\n".join(lines[i:]).lstrip("\n")

    @staticmethod
    def strip_tool_markup(text: str) -> str:
        """删掉「伪工具调用块」——模型把工具调用当正文写出来的那一段。

        背景（2026-11-20 实测）：文档阶段给 CLI 传了 `--tools ""`（禁工具），但 CLI 自身的
        agent 提示词仍教模型「先建任务再干活」，于是模型把 `<taskCreate>…</taskCreate>`
        直接写成文本。`strip_narration` 只认自述旁白，认不出这类标记，135 字符的工具块
        就被当成草稿落库、会话还报 success —— 用户看到的是「只有思考过程、没有产出」。

        判据刻意保守（见 `_TOOL_TAG_NAMES` 注释）：显式工具名一律删；其余只删「CamelCase
        标签 + 块内有嵌套标签 + 块内无任何 Markdown 结构行」的块。小写的真实 XML 片段
        （`<dependency>` / `<bean>` / `<resultMap>`）与代码围栏内的示例一律不动。

        只做清洗、不做判定：清洗后是否还算产出，由调用方（阶段收尾的零产出闸门）决定。
        """
        if not text or "<" not in text:
            return text
        out: List[str] = []
        buf: List[str] = []
        in_fence = False
        for ln in text.split("\n"):
            if ln.strip().startswith("```"):
                if not in_fence:
                    # 进入围栏前先把正文段洗一遍，围栏内保持原样
                    if buf:
                        out.append(PendingStripMixin._strip_tool_blocks("\n".join(buf)))
                        buf = []
                in_fence = not in_fence
                out.append(ln)
                continue
            if in_fence:
                out.append(ln)
            else:
                buf.append(ln)
        if buf:
            out.append(PendingStripMixin._strip_tool_blocks("\n".join(buf)))
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
        return cleaned.strip("\n")

    @staticmethod
    def _strip_tool_blocks(text: str) -> str:
        """反复删除命中的工具块（块内可能嵌套同名/异构标签，删一个再看一轮）。"""
        if "<" not in text:
            return text
        changed = True
        while changed:
            changed = False
            for m in _TOOL_TAG_RE.finditer(text):
                if PendingStripMixin._is_tool_block(m.group(1), m.group(2)):
                    text = text[:m.start()] + text[m.end():]
                    changed = True
                    break
        return text

    @staticmethod
    def _is_tool_block(tag: str, body: str) -> bool:
        """这个 `<tag>…</tag>` 是否属于工具调用（而不是文档里的真实 XML 片段）。"""
        if tag.lower() in _TOOL_TAG_NAMES:
            return True
        # 兜底：只认首字母大写（工具名是 CamelCase，真实 XML 多为小写）且块内还有嵌套标签，
        # 并且块内没有任何 Markdown 结构行——文档内容不会长成这样。
        if not tag[:1].isupper():
            return False
        if not _INNER_TAG_RE.search(body):
            return False
        for ln in body.splitlines():
            s = ln.lstrip()
            if s.startswith(("#", "|", "```", "- ", "* ", "> ")):
                return False
        return True

    @staticmethod
    def strip_narration(text: str) -> str:
        """交付文档清洗（保存草稿前调用，比 strip_meta_preamble 更彻底）。

        三步：
        1. 先剥掉文档**开头**的过程独白段落（strip_meta_preamble）；
        2. 再**整篇扫描**，删除任何位置出现的「Agent 运行状态 / 自述过程」整行，
           例如 “Agent is running in background, waiting for completion results…”
           “Now I have all the findings. Let me write the complete report directly.”
           这类文字不是交付内容，出现在文档中间也应剔除；
        3. 最后删掉伪工具调用块（`<taskCreate>…`、`<TodoWrite>…` 等，
           见 `strip_tool_markup`）——模型把工具调用写进正文时，它们同样是运行框架信息。

        代码块（```…``` 围栏内）的文本不处理，避免误删示例代码中的字面量。
        结构行（标题 / 列表 / 引用 / 表格 / 有序列表）不视为自述，保留。
        末尾把 ≥2 个连续空行压成 1 个，并去掉首尾空行。
        """
        if not text:
            return text
        cleaned = PendingStripMixin.strip_meta_preamble(text)
        lines = cleaned.split("\n")
        out: List[str] = []
        in_fence = False
        for ln in lines:
            stripped = ln.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                out.append(ln)
                continue
            if in_fence:
                out.append(ln)
                continue
            # 结构行 / 空行：保留（不视为自述）
            if not stripped or stripped[0] in "#>-*|`":
                out.append(ln)
                continue
            if _NARRATION_START_RE.match(ln) or _NARRATION_CONTAINS_RE.search(ln):
                # 命中「Agent 运行状态 / 自述开场白」→ 删除整行
                continue
            out.append(ln)
        # 3) 再删伪工具调用块（`<taskCreate>…` 这类）。放在旁白之后：模型常以
        #    「Let me …」开头、紧跟一个工具块，先删行再删块，剩下的才是真正文。
        body = PendingStripMixin.strip_tool_markup("\n".join(out))
        collapsed = re.sub(r"\n{3,}", "\n\n", body)
        return collapsed.strip("\n")

    @staticmethod
    def _strip_own_pending_confirmed_sections(text: str) -> str:
        """返回去掉 `## 待确认事项` / `## 已确认事项` 两个章节后的正文。

        用于「自问自答」清洗时，把实体匹配限定在「章节之外的事实正文」——
        若某标识符只在待确认 / 已确认章节里出现（正文没陈述），则其待确认项应保留，
        不被误判为已覆盖。
        """
        if not text:
            return text
        lines = text.splitlines()
        out: List[str] = []
        in_sec = False
        sec_level = 0
        for ln in lines:
            m = _PENDING_SECTION_RE.match(ln)
            if m and (_PENDING_HEADING_RE.search(m.group(2).strip())
                      or _CONFIRMED_HEADING_RE.search(m.group(2).strip())):
                in_sec = True
                sec_level = len(m.group(1))
                continue
            if m and in_sec and len(m.group(1)) <= sec_level:
                in_sec = False
            if in_sec:
                continue
            out.append(ln)
        return "\n".join(out)

    @staticmethod
    def _drop_empty_pending_section(text: str) -> str:
        """删除被掏空的「待确认事项」章节：章节内既无 `- [ ]` 项也无表格行 → 整段删除。

        注意：本函数**不能**以「全文是否还有 `[ ]`」提前返回——`cleanup_self_answered_pending`
        在删除唯一待确认项后恰好会落入「全文已无 `[ ]`」但章节标题仍空挂的状态，此时正需要
        清理空标题；故仅以 `text` 非空作为守卫。
        """
        if not text:
            return text
        lines = text.splitlines()
        n = len(lines)
        sections: List[tuple] = []
        for i, ln in enumerate(lines):
            m = _PENDING_SECTION_RE.match(ln)
            if m and _PENDING_HEADING_RE.search(m.group(2).strip()):
                level = len(m.group(1))
                end = n
                for j in range(i + 1, n):
                    m2 = _PENDING_SECTION_RE.match(lines[j])
                    if m2 and len(m2.group(1)) <= level:
                        end = j
                        break
                sections.append((i, end, level))
        drop = set()
        for (s, e, level) in sections:
            remaining_pending = any(
                _PENDING_UNCHECKED_RE.match(lines[t]) for t in range(s, e))
            remaining_table = any(
                lines[t].lstrip().startswith("|") for t in range(s, e))
            if not remaining_pending and not remaining_table:
                for t in range(s, e):
                    drop.add(t)
        if not drop:
            return text
        cleaned = "\n".join(ln for i, ln in enumerate(lines) if i not in drop)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip() + "\n"

    @staticmethod
    def cleanup_self_answered_pending(full: str) -> str:
        """移除 research 产出中的「自问自答」型待确认项（高精召，仅建议用于 research）。

        背景：research 是逐条枚举代码事实（枚举值 / 配置项 / 常量 / 类方法）的调研报告。
        模型偶尔在正文已把某标识符型事实陈述为既定结论（如「PaymentType 枚举已包含
        YESHANG_CARD，optType=11 已配置」），却又在 `## 待确认事项` 以「是否已…/是否正确…」
        的核实口吻重新提问（如「PaymentType 枚举中 YESHANG_CARD 是否已注册并正确映射
        optType=11」）。此类事项正文已给答案，无需用户决策，应从待确认清单移除，避免无意义地
        阻塞下游。

        判定（高精召，避免误删真正的决策项——真正的决策项多为「是否新增 / 是否需要 / 是否应」
        等未发生动作，且引用的多为中文业务名词而非代码标识符）：
          1) 待确认项文本含「核实型」措辞（是否已 / 是否正确 / 是否注册 / 是否已存在 /
             是否生效 / 是否已配置 / 是否上线 / 是否已完成 / 是否正确映射 等）；
          2) 且该项的代码标识符型实体（驼峰 / 全大写的专有名词，如 YESHANG_CARD、
             PaymentType、optType）在「待确认 / 已确认章节之外」的正文中出现过——
             说明正文已就同一事实给出结论。
        仅移除命中项的主项及其子行；其它待确认项、已确认事项、正文均不受影响。
        被掏空的「待确认事项」章节会一并删除。返回清洗后文档；无命中则原样返回。
        """
        if not full or "[ ]" not in full:
            return full
        # 1) 「章节之外」的事实正文中的实体集合（已覆盖事实的来源）
        body_proper = PendingStripMixin._strip_own_pending_confirmed_sections(full)
        body_entities = set(_SELF_ANSWERED_ENTITY_RE.findall(body_proper))
        if not body_entities:
            return full
        # 2) 逐待确认项判定
        pending = PendingExtractMixin.extract_pending_items(full)
        remove_texts: set = set()
        for it in pending:
            txt = it["text"]
            if not _SELF_ANSWERED_VERIFY_RE.search(txt):
                continue
            item_entities = set(_SELF_ANSWERED_ENTITY_RE.findall(txt))
            if item_entities and (item_entities & body_entities):
                remove_texts.add(txt.strip())
        if not remove_texts:
            return full
        # 3) 删除命中项（主项 + 子行），并清理被掏空章节
        return PendingStripMixin._remove_pending_items(full, remove_texts)

    @staticmethod
    def _remove_pending_items(full: str, texts: set) -> str:
        """从 `## 待确认事项` 章节删除指定文案（精确匹配主项文本）的主项及其子行块。

        `texts` 为待删除主项文本的精确集合（抽取时已 strip）。仅删除精确命中项，
        不影响其它待确认项与已确认事项。被掏空的待确认章节后续由 _drop_empty_pending_section 处理。
        """
        if not full or not texts:
            return full
        lines = full.splitlines()
        main_idxs = [i for i, ln in enumerate(lines)
                     if (_PENDING_UNCHECKED_RE.match(ln) or _PENDING_CHECKED_RE.match(ln)
                         or _PENDING_TODO_RE.match(ln))]
        drop: set = set()
        for i in main_idxs:
            m = (_PENDING_UNCHECKED_RE.match(lines[i]) or _PENDING_CHECKED_RE.match(lines[i])
                 or _PENDING_TODO_RE.match(lines[i]))
            if m and m.group(1).strip() in texts:
                blk, end = PendingSeparateMixin._collect_item_block(lines, i)
                for k in range(i, end):
                    drop.add(k)
        if not drop:
            return full
        new_lines = [ln for k, ln in enumerate(lines) if k not in drop]
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(new_lines))
        cleaned = PendingStripMixin._drop_empty_pending_section(cleaned)
        return cleaned.strip() + "\n"
