"""research 产出中的交互章节检测与初判。"""

import logging

from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
)
from ..stage_constants import _PENDING_SECTION_RE

from .common import (
    _EXCLUDE_HEADING_RE,
    _INTERACTION_HEADING_RE,
    _REQUIRED_COLS,
    _STRICT_INTERACTION_HEADING_RE,
    _is_separator_row,
    _split_row,
)
from .direction import (
    _ledger_lookup,
    _ledger_satisfies,
    direction_complete,
)
from .entries import (
    _map_columns,
    parse_interaction_entries,
)

logger = logging.getLogger(__name__)

def _iter_table_headers(text: str) -> Iterable[List[str]]:
    """产出文档里每张 Markdown 表格的表头单元格（靠「下一行是分隔行」识别）。"""
    lines = (text or "").splitlines()
    for i in range(len(lines) - 1):
        if not lines[i].strip().startswith("|"):
            continue
        nxt = lines[i + 1].strip()
        if not nxt.startswith("|"):
            continue
        if _is_separator_row(_split_row(nxt)):
            yield _split_row(lines[i])

def has_ledger_table_header(text: str) -> bool:
    """文档里是否存在「三列语义齐备」（对端系统 / 接口事件 / 契约要点）的表格。

    刻意**不**放宽到「数据流 / 方向 / 影响」这类表头：那类表缺对端系统与契约要点，
    放行它等于让不合规产出悄悄过关（正是要拦的情况）。
    """
    for cells in _iter_table_headers(text):
        col = _map_columns(cells)
        if all(k in col for k in _REQUIRED_COLS):
            return True
    return False

def _chapter_titles(text: str) -> List[str]:
    """列出被识别为「交互章节」的标题（用于错误信息回显，便于用户知道现有章节名）。"""
    out: List[str] = []
    for line in (text or "").splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if not m:
            continue
        title = m.group(2).strip()
        if (_INTERACTION_HEADING_RE.search(title) and not _EXCLUDE_HEADING_RE.search(title)
                and title not in out):
            out.append(title)
    return out

def _has_strict_interaction_chapter(text: str) -> bool:
    """严格判定：是否存在标题明确为「跨代码库 / 跨系统 数据交互」的专章。

    与 `_iter_interaction_lines`（宽松，供入账解析用）分开：入账宁可多认几个章节，
    体检必须精确——否则「3.1 影响模块与数据流」会被当成专章，门禁形同虚设。
    """
    for line in (text or "").splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if not m:
            continue
        title = m.group(2).strip()
        if (_STRICT_INTERACTION_HEADING_RE.search(title)
                and not _EXCLUDE_HEADING_RE.search(title)):
            return True
    return False

def inspect_research_interaction(text: str,
                                 source: Optional[Dict[str, Any]] = None,
                                 bindings: Optional[List[Dict[str, Any]]] = None,
                                 require_evidence: bool = False,
                                 require_direction: bool = False,
                                 ledger_entries: Optional[List[Dict[str, Any]]] = None
                                 ) -> Dict[str, Any]:
    """体检一份 research 产出是否满足「跨代码库数据交互」专章 + 指定表头要求。

    返回 `{ok, chapter, header, entries, issues}`：
      - `chapter`：是否存在**标题明确**的交互专章（严格判定，见 `_has_strict_interaction_chapter`）；
      - `header`：全文是否存在三列语义齐备的表格表头；
      - `entries`：按列语义实际解析出的条目数（0 说明表头对了但对端名匹配不上）；
      - `issues`：逐条人话说明缺什么（直接用于 409 提示）。

    额外两项（开关见 sdlc.yaml → interaction_ledger）：
      - `require_direction`：每条必须在契约要点里写清 `方向：调用方 → 被调方`，
        否则下游可能照着反方向施工（产出方 ≠ 调用方）；
      - `require_evidence`：每条必须给出真实代码依据（路径 / 接口或 DTO 类名），
        契约字段要能落到 DTO 定义与校验逻辑上，不接受凭需求文档推测。
    """
    content = text or ""
    chapter = _has_strict_interaction_chapter(content)
    header = has_ledger_table_header(content)
    parsed = parse_interaction_entries(content, source or {}, bindings or [])
    entries = len(parsed)
    issues: List[str] = []
    titles = _chapter_titles(content)
    want = "`接口/事件 | 对端系统 | 契约要点`"
    if not chapter:
        hint = f"（现有相关章节：{ '、'.join('「' + t + '」' for t in titles) }）" if titles else ""
        issues.append(
            "缺少「跨代码库数据交互」专章：需独立成章（标题可用「跨代码库数据交互」/"
            f"「跨系统交互清单」），章节内给出跨系统业务流说明 + 交互清单表格{hint}")
    if not header:
        issues.append(
            f"未提供系统要求的表格表头：需为 {want} 三列（`数据流 | 方向 | 影响` 这类"
            "表头缺对端系统与契约要点，不算合规）")
    elif entries == 0:
        issues.append(
            "表格「对端系统」列未能匹配到任何绑定的代码库名称：请写需求里绑定的代码库名原文，"
            "不要写「上游 / 下游 / 外部系统 / 其它系统」")

    def _brief(items: List[Dict[str, Any]]) -> str:
        return "、".join(f"「{e.get('iface')}」" for e in items[:5]) + ("等" if len(items) > 5 else "")

    bad_dir = [e for e in parsed if not direction_complete(e)] if require_direction else []
    if bad_dir:
        # 与台账对账：方向已在台账条目确认环节补齐的，视为已满足（不再按 research 原文重判）。
        if ledger_entries:
            lut = _ledger_lookup(ledger_entries)
            bad_dir = [e for e in bad_dir
                       if not _ledger_satisfies(e, lut, need_direction=True, need_evidence=False)]
        if bad_dir:
            issues.append(f"以下交互未写明可用的调用方向：{_brief(bad_dir)}。须在「契约要点」写 "
                          "`方向：调用方 → 被调方`（以接口定义所在侧、MQ producer 与 consumer 为准），"
                          "方向不能按「谁做的调研」推断（若方向已在「跨系统契约台账」中确认补齐，"
                          "则视为已满足）")
    bad_ev = [e for e in parsed if not (e.get("evidence") or [])] if require_evidence else []
    if bad_ev:
        if ledger_entries:
            lut = _ledger_lookup(ledger_entries)
            bad_ev = [e for e in bad_ev
                      if not _ledger_satisfies(e, lut, need_direction=False, need_evidence=True)]
        if bad_ev:
            issues.append(f"以下交互缺少真实代码依据：{_brief(bad_ev)}。须在「契约要点」给出 "
                          "`证据：<相对路径>:<类名/方法>`，字段必须取自 DTO / 请求体定义或校验逻辑，"
                          "不得凭需求文档推测（若证据已在台账中确认补齐，则视为已满足）")

    return {
        "ok": not issues,
        "chapter": chapter,
        "header": header,
        "entries": entries,
        "issues": issues,
        "chapters": titles,
        "direction_ok": not bad_dir,
        "evidence_ok": not bad_ev,
    }
