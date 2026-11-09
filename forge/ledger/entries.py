"""交互条目解析：表格行 → entries（含接口/证据/ID）。"""

import logging
import re

from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
)
from ..stage_constants import (
    _PENDING_SECTION_RE,
    normalize_decision_text,
)

from .common import (
    LEDGER_TABLE_HEADER,
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
    _BRACKET_ENTRY_RE,
    _CODE_PATH_RE,
    _CODE_SYMBOL_RE,
    _COL_KINDS,
    _CONTRACT_REVISION_RE,
    _ENTRY_ID_IN_TEXT_RE,
    _EVIDENCE_SEG_RE,
    _EXCLUDE_HEADING_RE,
    _INTERACTION_HEADING_RE,
    _LIST_ITEM_RE,
    _is_separator_row,
    _match_binding_name,
    _name_segments,
    _split_row,
    normalize_entry_id,
)
from .direction import (
    _chain_flow,
    _direction_chain_nodes,
    _prose_auto_flows,
    _resolve_chain_node,
    direction_complete,
    parse_declared_direction,
)
from .flow import (
    FlowDef,
    _classify_entry,
    _extract_iface,
    _is_category_only,
    parse_flow_declarations,
)

logger = logging.getLogger(__name__)

def parse_code_evidence(detail: str, limit: int = 6) -> List[str]:
    """抽出契约要点里的代码依据（文件路径 / 接口或 DTO 类名），去重保序。"""
    text = detail or ""
    out: List[str] = []
    for m in _EVIDENCE_SEG_RE.finditer(text):
        seg = m.group(1).strip(" `")
        if seg and seg not in out:
            out.append(seg)
    for rx in (_CODE_PATH_RE, _CODE_SYMBOL_RE):
        for m in rx.finditer(text):
            tok = m.group(0)
            # 已被显式「证据：」段或更长路径覆盖的 token 不重复记（`PayClient` 已在路径里）
            if any(tok in s or s in tok for s in out):
                continue
            out.append(tok)
    return out[:limit]

def has_code_evidence(detail: str) -> bool:
    """契约要点是否给出了可核对的代码依据（路径或 DTO / 接口类名）。"""
    return bool(parse_code_evidence(detail))

def ledger_entry_needs_action(entry: Dict[str, Any]) -> bool:
    """条目是否仍需要人工处理（确认 / 裁决 / 补正）。

    无争议且契约完整（方向两侧都对上绑定系统、且附代码依据）的条目视为已闭环，
    无需人工确认——只有「争议」或「缺方向 / 缺代码依据」的条目才拦门禁、才出现在
    待确认清单。这样「没有争议的契约不需要确认」在门禁、UI 与下游投影上一致生效。
    """
    if (entry.get("status") or STATUS_DRAFT) == STATUS_CONFIRMED:
        return False
    if (entry.get("status") or "") == STATUS_CONFLICT:
        return True
    # 已入账的 draft 若契约完整（方向 + 代码依据齐全）→ 自动闭环，无需人工确认
    if direction_complete(entry) and has_code_evidence(entry.get("detail") or ""):
        return False
    return True

def ledger_entry_id_in_text(text: str) -> str:
    """从待确认项文本里抽出要路由的台账条目 ID（无则返回空串）。

    只认两种形态，避免把正文里偶然出现的 `C-3` 误当条目引用：
      1) `契约修订：[C-3] …` / `契约修订：C-3 …`（本系统发现契约冲突时的标准提法）；
      2) 文本中带方括号的 `[C-3]`。
    """
    if not text:
        return ""
    if _CONTRACT_REVISION_RE.search(text):
        m = _ENTRY_ID_IN_TEXT_RE.search(text) or _BRACKET_ENTRY_RE.search(text)
        return normalize_entry_id(m.group(1)) if m else ""
    m = _BRACKET_ENTRY_RE.search(text)
    return normalize_entry_id(m.group(1)) if m else ""

def parse_interaction_entries(text: str,
                              source: Dict[str, Any],
                              bindings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """从某系统 research 产出中解析交互章节，抽出可入账的条目（不做去重，去重在 merge 阶段）。

    两条通路（都对模型措辞保持宽容）：
      1) 表格：表头命中「接口 / 对端 / 契约」列时按列取值；
      2) 列表：顶层 `- xxx` / `1. xxx`，主项 + 其缩进子行合并为契约描述。
    只接受「含具体接口特征」或「表格接口列非纯类别词」的行——纯文字描述（如
    「先梳理跨系统业务流程」这类方法论句子）不入账，避免把散文混进契约表。

    容错：章节缺失 / 表格畸形 / 对端系统名与绑定名匹配不上，一律 warning 降级并跳过该行，
    绝不抛异常（台账是横向增强，不能反过来阻断主流程）。
    """
    source_id = source.get("id") or ""
    source_name = source.get("name") or "未命名系统"
    lines = list(_iter_interaction_lines(text))
    if not lines:
        logger.warning(f"[ledger] 未找到「跨代码库数据交互」章节，本系统本次无可入账条目"
                       f"（codebase={source_id or '-'}）")
        return []

    flows = parse_flow_declarations(text)
    # 散文（业务流文字说明）里的「A → B → C」链路自动建流——模型没写 flow 声明也能
    # 让逐跳表格行归到同一条流（ID 体现链位）。显式声明优先，自动流补位。
    flow_registry: Dict[Any, FlowDef] = {}
    flows = flows + _prose_auto_flows(text, bindings, source, flow_registry)
    out: List[Dict[str, Any]] = []
    skipped_peer = 0

    def _push(iface: str, detail: str, peer_binding: Optional[Dict[str, Any]],
              weight_text: str, peer_cell: str = "") -> None:
        nonlocal skipped_peer
        iface = re.sub(r"\s+", " ", (iface or "")).strip("` ")
        detail = re.sub(r"\s+", " ", (detail or "")).strip()
        if not iface:
            return
        if not _extract_iface(iface) and _is_category_only(iface):
            return
        if peer_binding is None:
            peer_binding = _resolve_peer(weight_text or iface, bindings, source_id)
        if peer_binding is None:
            # 多系统下解析不出对端 → 不猜（猜错比漏录危害大），跳过并计数告警
            skipped_peer += 1
            return
        detail_text = detail or "（待补充：字段 / 方向 / 时机 / 幂等补偿）"

        def _build_entry(dirn: Dict[str, str],
                         binding: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            pid = (binding or {}).get("id") or ""
            pname = (binding or {}).get("name") or ""
            if dirn["caller_id"] and dirn["callee_id"]:
                rel = ("outbound" if dirn["caller_id"] == source_id
                       else "inbound" if dirn["callee_id"] == source_id else "")
            else:
                rel = ""
            return {
                "id": "",
                "pair": sorted([s for s in (source_id, pid) if s]),
                "iface": iface,
                "detail": detail_text,
                "details": {source_name: detail_text},
                "source": source_name,
                "source_id": source_id,
                "peer": pname,
                "peer_id": pid,
                "systems": [s for s in (source_id, pid) if s],
                "caller": dirn["caller"],
                "caller_id": dirn["caller_id"],
                "callee": dirn["callee"],
                "callee_id": dirn["callee_id"],
                "direction": rel,
                "evidence": parse_code_evidence(detail_text),
                "status": STATUS_DRAFT,
                "version": 1,
            }

        # ★ 多元链路自动拆分：方向段写「A → B → C」时不压成一条二元契约，
        #   而是逐跳拆成 A→B、B→C 两条，共享同一条链路流（ID 前缀体现链位与依赖）。
        chain_raw = _direction_chain_nodes(detail_text)
        if chain_raw:
            nodes = [_resolve_chain_node(p, bindings, source) for p in chain_raw]
            if len(nodes) >= 3:
                fl = _chain_flow(nodes, flow_registry)
                for a, b in zip(nodes, nodes[1:]):
                    hop = _build_entry(
                        {"caller": a["name"], "caller_id": a["id"],
                         "callee": b["name"], "callee_id": b["id"]},
                        {"id": b["id"], "name": b["name"]})
                    if hop is not None:
                        # 用该链路流做归属 / 路由 / 期望 ID（对端已解析时通用分类也可，但
                        # 显式传流避免对端为伪节点时路由退化成「调用方码.被调方码」）
                        hop.update(_classify_entry(hop, [fl]))
                        out.append(hop)
                return

        # 方向只认契约里声明的「谁调谁」；产出方只是「谁做过这份调研」，不是调用方。
        dirn = parse_declared_direction(detail_text, source, bindings)
        # 方向声明的「另一侧」与「对端系统」列不一致时，以方向为准（方向铁律优先于单元格）：
        #   - 另一侧命中绑定 → 用该绑定；
        #   - 另一侧未命中任何绑定，且对端列也没显式写出任何绑定名（说明对端列本就是
        #     「两绑定兜底」猜的）→ 落到确定性伪节点（ext:id，悬空语义）。
        # 防止「订单系统 → 冶商三方」这类外部直调被兜底错配到无关绑定系统上。
        _src_n = normalize_decision_text(source_name)
        if dirn["caller_id"] == source_id:
            _other = dirn["callee"]
        elif dirn["callee_id"] == source_id or _src_n in normalize_decision_text(dirn["caller"] or ""):
            _other = dirn["caller"]
        else:
            _other = dirn["callee"]
        if _other:
            _ob = _match_binding_name(_other, bindings)
            _dir_peer: Optional[Dict[str, Any]] = None
            if _ob is not None and (_ob.get("id") or "") != source_id:
                _dir_peer = _ob
            elif _ob is None and not any(
                    (b.get("id") or "") != source_id
                    and normalize_decision_text(b.get("name") or "")
                    and normalize_decision_text(b.get("name") or "") in normalize_decision_text(peer_cell or "")
                    for b in bindings):
                # 对端列没有显式绑定名 → 对端列本就是「两绑定兜底」猜的 → 落确定性伪节点。
                # 守卫只看「对端系统」列单元格：此前看整行文本，详情散文里的
                # 「三方直调，不经支付系统」会让绑定名误命中，伪节点永远落不下去。
                _pseudo = _resolve_chain_node(_other, bindings, source)
                _dir_peer = {"id": _pseudo["id"], "name": _pseudo["name"]}
            if _dir_peer is not None:
                peer_binding = _dir_peer
                # 方向另一侧补全进 dirn：链路拆分路径天然两侧齐备，单跳路径不补全则
                # callee_id/caller_id 恒空 → direction_complete 恒 False → 永远「方向待标注」
                if dirn["caller_id"] == source_id and not dirn["callee_id"]:
                    dirn["callee"] = _dir_peer.get("name") or dirn["callee"]
                    dirn["callee_id"] = _dir_peer.get("id") or ""
                elif not dirn["caller_id"] and dirn["callee_id"] == source_id:
                    dirn["caller"] = _dir_peer.get("name") or dirn["caller"]
                    dirn["caller_id"] = _dir_peer.get("id") or ""
        entry = _build_entry(dirn, peer_binding)
        if entry is not None:
            # 路径编码 ID + 流归属（多元拆二元后，在 ID 上直接体现依赖）
            entry.update(_classify_entry(entry, flows))
            out.append(entry)

    # ---- 通路 1：表格 ----
    i, n = 0, len(lines)
    header: Optional[List[str]] = None
    col: Dict[str, int] = {}
    while i < n:
        s = lines[i].strip()
        if s.startswith("|"):
            cells = _split_row(s)
            if _is_separator_row(cells):
                i += 1
                continue
            if header is None:
                header, col = cells, _map_columns(cells)
                i += 1
                continue
            idx_if = col.get("interface")
            if idx_if is None or idx_if >= len(cells):
                i += 1
                continue
            iface_cell = cells[idx_if]
            body_parts = []
            for kind in ("id", "peer", "interface", "detail", "status"):
                k = col.get(kind)
                if k is not None and k < len(cells) and cells[k]:
                    body_parts.append(cells[k])
            row_text = " ".join(body_parts)
            idx_dt = col.get("detail")
            detail = cells[idx_dt] if (idx_dt is not None and idx_dt < len(cells)) else row_text
            idx_peer = col.get("peer")
            peer_cell = cells[idx_peer] if (idx_peer is not None and idx_peer < len(cells)) else ""
            _push(iface_cell, detail, None, row_text, peer_cell)
            i += 1
            continue
        # 表格结束 → 下一张表的表头重新识别
        header, col = None, {}
        i += 1

    # ---- 通路 2：列表项（主项 + 缩进子行） ----
    i = 0
    while i < n:
        m = _LIST_ITEM_RE.match(lines[i])
        if not m or len(m.group(1)) > 2:
            i += 1
            continue
        main = m.group(2).strip()
        sub: List[str] = []
        j = i + 1
        while j < n:
            m2 = _LIST_ITEM_RE.match(lines[j])
            if m2 and len(m2.group(1)) > len(m.group(1)):
                sub.append(m2.group(2).strip())
                j += 1
                continue
            if lines[j].strip() and (lines[j].startswith("  ") or lines[j].startswith("\t")):
                sub.append(lines[j].strip())
                j += 1
                continue
            break
        blob = "；".join([main] + sub)
        iface = _extract_iface(main) or _extract_iface(blob)
        if iface and not _is_category_only(main):
            _push(iface, blob, None, blob)
        i = j

    if skipped_peer:
        logger.warning(f"[ledger] {skipped_peer} 行「对端系统」无法与绑定的代码库名匹配，已跳过"
                       f"（codebase={source_id or '-'}）")
    return out

def parse_interaction_table(text: str,
                            source: Optional[Dict[str, Any]] = None,
                            bindings: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """`parse_interaction_entries` 的表单化入口（供 StagePendingMixin 直接调用）。"""
    return parse_interaction_entries(text, source or {}, bindings or [])

def _iter_interaction_lines(text: str) -> Iterable[str]:
    """产出「交互类章节」的正文行（跳过待确认/风险等结论型章节）。"""
    if not text:
        return
    capture = False
    level = 0
    for line in text.splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if m:
            lv, title = len(m.group(1)), m.group(2).strip()
            if capture and lv <= level:
                capture = False
            if (not capture and _INTERACTION_HEADING_RE.search(title)
                    and not _EXCLUDE_HEADING_RE.search(title)):
                capture, level = True, lv
                continue
            if capture:
                continue
        if capture:
            yield line

def _map_columns(header: List[str]) -> Dict[str, int]:
    """表头 → 列语义映射：标准表头走位置映射，其余按语义贪心匹配（容忍前后空白）。"""
    norm = [normalize_decision_text(h) for h in header]
    canon = [normalize_decision_text(h) for h in LEDGER_TABLE_HEADER]
    if norm == canon:
        return {"id": 0, "peer": 1, "interface": 2, "detail": 3, "version": 4, "status": 5}
    used: set = set()
    col: Dict[str, int] = {}
    for kind, pat in _COL_KINDS:
        for i, h in enumerate(header):
            if i in used:
                continue
            if pat.search(h or ""):
                col[kind] = i
                used.add(i)
                break
    return col

def _resolve_peer(cell: str, bindings: List[Dict[str, Any]],
                  source_id: str) -> Optional[Dict[str, Any]]:
    """把「对端系统」单元格解析为绑定记录（解析不出唯一结果时返回 None，由调用方跳过该行）。"""
    others = [b for b in bindings if (b.get("id") or "") != source_id]
    if not others:
        return None
    segs = set(_name_segments(cell))
    # 1) 名称归一化后精确命中某一分段（最常见：单元格只写对端系统名）
    for b in others:
        name = normalize_decision_text(b.get("name") or "")
        if name and name in segs:
            return b
    # 2) 名称出现在单元格任意位置（单元格里夹带了「调用方」等修饰语）
    whole = normalize_decision_text(cell or "")
    for b in others:
        name = normalize_decision_text(b.get("name") or "")
        if name and name in whole:
            return b
    # 3) 本地目录名兜底（绑定名与文档写法不一致时的低成本容错）
    for b in others:
        root = (b.get("local_path") or "").rstrip("/").rsplit("/", 1)[-1]
        if root and len(root) >= 4 and normalize_decision_text(root) in whole:
            return b
    # 4) 只绑了两个系统 → 唯一的另一个就是对端（跨两库是最常见形态，不必苛求单元格写法）
    if len(others) == 1:
        return others[0]
    return None
