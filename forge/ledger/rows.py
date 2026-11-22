"""已持久化台账的读回、状态解析、归档与重同步。"""

import logging
import re

from datetime import datetime
from typing import (
    Any,
    Dict,
    List,
)
from ..stage_constants import (
    _CONFIRMED_HEADING_RE,
    _PENDING_HEADING_RE,
    _PENDING_SECTION_RE,
    _PENDING_SUGGEST_RE,
    _PENDING_CONFIRM_RE,
    _PENDING_DECISION_RE,
    normalize_decision_text,
)

from .sanitize import sanitize_contract_detail, sanitize_iface
from .common import (
    LEDGER_TABLE_HEADER,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    _COL_DETAIL,
    _COL_ID,
    _COL_IFACE,
    _COL_PEER,
    _COL_STATUS,
    _COL_VERSION,
    _ENTRY_ID_IN_TEXT_RE,
    _LABEL_STATUS,
    _ROW_VERSION_RE,
    _STATUS_LABEL,
    _TABLE_ID_RE,
    _cell,
    _split_row,
)

logger = logging.getLogger(__name__)

def parse_ledger_rows(content: str) -> Dict[str, Dict[str, Any]]:
    """解析台账表格的每行 → `{条目 ID: {status, version, detail, direction, iface}}`。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not content:
        return out
    ncol = len(LEDGER_TABLE_HEADER)
    for line in content.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = _split_row(s)
        if len(cells) < ncol or not _TABLE_ID_RE.fullmatch(cells[_COL_ID] or ""):
            continue
        vm = _ROW_VERSION_RE.match(cells[_COL_VERSION] or "")
        # 文档表格也可能带着旧的调研范围标注（历史数据 / 手工修数据）。按同一口径清洗：
        # `confirm_interaction_entry` 会先把表格读回来再落库，不清洗就会把「未验证」
        # 反向污染回 entries。
        detail, _ = sanitize_contract_detail(cells[_COL_DETAIL] or "")
        out[cells[_COL_ID]] = {
            "status": _LABEL_STATUS.get(cells[_COL_STATUS], STATUS_DRAFT),
            "version": int(vm.group(1)) if vm else 1,
            "detail": detail,
            "direction": cells[_COL_PEER],
            "iface": sanitize_iface(cells[_COL_IFACE] or ""),
        }
    return out

def parse_ledger_status(content: str) -> Dict[str, str]:
    """解析台账文档中每条目的当前状态：`{条目 ID: draft|conflict|confirmed}`。

    口径（单一事实源 = 文档）：
      - 表格「状态」列给出基础状态；
      - 「已确认事项」章节里出现其 ID → 覆盖为 confirmed（确认动作最终以清单为准）。
    """
    out: Dict[str, str] = {eid: row["status"] for eid, row in parse_ledger_rows(content).items()}
    if not content:
        return out
    in_confirmed = False
    level = 0
    for line in content.splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if m:
            lv, title = len(m.group(1)), m.group(2).strip()
            if _CONFIRMED_HEADING_RE.search(title):
                in_confirmed, level = True, lv
                continue
            if _PENDING_HEADING_RE.search(title) or (in_confirmed and lv <= level):
                in_confirmed = False
            continue
        if not in_confirmed:
            continue
        hit = _ENTRY_ID_IN_TEXT_RE.search(line)
        # 只认主项行：`- 建议：` / `- 确认：` / `- 决策意见：` 等子行正文里可能顺带提到
        # 别的条目 ID（如「按 [C-2] 的 5s 为准」），把它们当主项会误标该条目已确认。
        is_subline = bool(_PENDING_SUGGEST_RE.match(line) or _PENDING_CONFIRM_RE.match(line)
                          or _PENDING_DECISION_RE.match(line))
        if hit and not is_subline and re.match(r"^\s*[-*]\s*(\[[ xX]\])?\s*", line):
            out[hit.group(1)] = STATUS_CONFIRMED
    return out

def ledger_auto_ingest_allowed(state: Dict[str, Any]) -> bool:
    """读取台账时是否允许「懒入账」（`GET ...?auto_ingest=true` 的唯一判定点）。

    两个否定条件：
      - 已有 `draft_content`：说明入过账，无需重复；
      - 有 `cleared_at` 且无条目：台账被**用户主动清空**，此时懒入账会把清空结果
        立刻填回来（用户点完清空、前端一刷新就又满血），必须尊重清空。

    注意：清空后又重新跑过 research / 手动归并（entries 非空）时 `cleared_at` 会被清掉，
    这里自然恢复为 True。
    """
    st = state or {}
    if st.get("draft_content"):
        return False
    if st.get("cleared_at") and not (st.get("entries") or []):
        return False
    return True

def archive_ledger_content(state: Dict[str, Any], kind: str,
                           now: str = None) -> str:
    """把台账旧文档归档（`archived_content` 最新 + `archived_history` 最近 5 次）。

    「重建」与「清空」都会丢文档，丢之前必须留痕：`archived_content` 保持
    "最近一次归档全文"（既有字段，兼容旧前端 / 数据修复脚本），`archived_history`
    存 `{kind, at, length, content}` 供多次操作追溯（只留 5 次，避免状态体无限膨胀）。
    """
    content = (state or {}).get("draft_content") or (state or {}).get("confirmed_content") or ""
    if not content:
        return ""
    at = now or datetime.now().isoformat()
    history = list((state or {}).get("archived_history") or [])
    history.append({"kind": kind, "at": at, "length": len(content), "content": content})
    (state or {})["archived_history"] = history[-5:]
    (state or {})["archived_content"] = content
    (state or {})["archived_at"] = at
    return content

def resync_ledger_table(content: str) -> str:
    """确认单条台账条目后，把表格「状态」列 / 「契约要点」列与清单回写对齐。

    - 已确认章节里出现的条目 → 状态列改为「已确认」；
    - 该条目若带 `- 确认：<值>`（用户填写的自定义契约）且与表格契约不同 → 用用户值覆盖，
      版本号 +1（这正是一次**条目修订**，会把对端系统标记 stale）。
    纯文本变换，幂等；非台账文档原样返回。
    """
    if not content or not _ENTRY_ID_IN_TEXT_RE.search(content):
        return content
    status = parse_ledger_status(content)
    if not status:
        return content
    # 收集每条已确认条目的「- 确认：<值>」
    confirms: Dict[str, str] = {}
    in_confirmed = False
    level = 0
    cur_id = ""
    for line in content.splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if m:
            lv, title = len(m.group(1)), m.group(2).strip()
            if _CONFIRMED_HEADING_RE.search(title):
                in_confirmed, level = True, lv
                continue
            if _PENDING_HEADING_RE.search(title) or (in_confirmed and lv <= level):
                in_confirmed = False
            cur_id = ""
            continue
        if not in_confirmed:
            continue
        hit = _ENTRY_ID_IN_TEXT_RE.search(line)
        if hit and re.match(r"^\s*[-*]\s*(\[[ xX]\])?\s*", line):
            cur_id = hit.group(1)
            continue
        cf = re.match(r"^\s*[-*]\s*确认[：:]\s*(.+?)\s*$", line)
        if cf and cur_id:
            confirms[cur_id] = cf.group(1).strip()

    out: List[str] = []
    for line in content.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            out.append(line)
            continue
        cells = _split_row(s)
        if len(cells) < len(LEDGER_TABLE_HEADER) or not _TABLE_ID_RE.fullmatch(cells[_COL_ID] or ""):
            out.append(line)
            continue
        eid = cells[_COL_ID]
        cells[_COL_STATUS] = _STATUS_LABEL.get(status.get(eid, STATUS_DRAFT), cells[_COL_STATUS])
        val = confirms.get(eid)
        if val and normalize_decision_text(val) != normalize_decision_text(cells[_COL_DETAIL]):
            cells[_COL_DETAIL] = val
            vm = _ROW_VERSION_RE.match(cells[_COL_VERSION] or "")
            if vm:
                cells[_COL_VERSION] = "v" + str(int(vm.group(1)) + 1)
        # 回写时必须重新转义（cells 来自 _split_row，已去转义）：契约要点里带 `|||` 等竖线时
        # 裸写回会把该行撑成多列，下一次解析就丢掉版本 / 状态 → 台账状态莫名回退。
        out.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    return "\n".join(out) + ("\n" if content.endswith("\n") else "")
