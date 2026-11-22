"""方向解析：调用方 → 被调方、证据、系统角色。"""

import hashlib
import logging
import re

from typing import (
    Any,
    Dict,
    List,
    Optional,
    Tuple,
)
from ..stage_constants import normalize_decision_text

from .common import (
    _ARROW_BACKWARD_RE,
    _ARROW_FORWARD_RE,
    _CALLEE_LABEL_RE,
    _CALLER_LABEL_RE,
    _DIRECTION_SEG_RE,
    _DIR_CHAIN_ARROW_RE,
    _DIR_CHAIN_BACK_RE,
    _PSEUDO_NAME_MAX,
    _SELF_ALIASES,
    _match_binding_name,
    _strip_name_noise,
    binding_display_name,
)
from .flow import (
    FlowDef,
    _sys_code,
)

logger = logging.getLogger(__name__)

def _direction_chain_nodes(detail: str) -> List[str]:
    """方向段里的多元链路：`方向：A → B → C` → ["A","B","C"]；不足 3 节点返回空。

    同时支持反向书写 `方向：C ← B ← A`（整体反转）。单箭头两节点走常规二元解析。
    """
    seg_m = _DIRECTION_SEG_RE.search(detail or "")
    if not seg_m:
        return []
    seg = seg_m.group(1)
    if len(_DIR_CHAIN_ARROW_RE.findall(seg)) >= 2:
        parts = _DIR_CHAIN_ARROW_RE.split(seg)
    elif len(_DIR_CHAIN_BACK_RE.findall(seg)) >= 2:
        parts = _DIR_CHAIN_BACK_RE.split(seg)[::-1]
    else:
        return []
    out: List[str] = []
    for p in (_strip_name_noise(x) for x in parts):
        if p and (not out or out[-1] != p):
            out.append(p)
    return out if len(out) >= 3 else []

def _resolve_chain_node(raw: str, bindings: List[Dict[str, Any]],
                        source: Dict[str, Any]) -> Dict[str, Any]:
    """链路节点解析：绑定命中 / 本系统别名 → {name, id, resolved}；
    其余（外部三方等）→ 伪节点：id 用 `ext:<名字md5>` 确定性伪标识——
    进 `systems` 后自然触发悬空判定（不投影、不拦门禁），且跨文档同名字同名 id。"""
    name = _strip_name_noise(raw)
    b = _match_binding_name(name, bindings)
    if b is None and normalize_decision_text(name) in _SELF_ALIASES and source.get("name"):
        b = source
    if b is not None:
        return {"name": binding_display_name(b), "id": b.get("id") or "", "resolved": True}
    short = (name or raw or "?").strip()
    if len(short) > _PSEUDO_NAME_MAX:
        short = short[:_PSEUDO_NAME_MAX]
    pseudo_id = "ext:" + hashlib.md5(short.encode("utf-8")).hexdigest()[:6]
    return {"name": short, "id": pseudo_id, "resolved": False}

def _chain_flow(nodes: List[Dict[str, Any]],
                registry: Dict[Any, "FlowDef"]) -> "FlowDef":
    """把一条链路（节点列表）注册为 FlowDef（同链复用，保证两侧 research 派生同码同 ID）。

    流码 `F` + 链路边集 md5 前 2 位（确定性：同链在不同文档、不同系统产出里得到同码）；
    节点短码复用 `_sys_code`（绑定系统稳定；伪节点按名字哈希）。
    """
    edges = tuple((a["name"], b["name"]) for a, b in zip(nodes, nodes[1:]))
    hit = registry.get(edges)
    if hit is not None:
        return hit
    sys_codes: Dict[str, str] = {}
    for n in nodes:
        code = _sys_code(n["name"], n["id"])
        base, k = code, 2
        while code in sys_codes.values():
            code, k = f"{base}{k}", k + 1
        sys_codes[n["name"]] = code
    seed = "->".join(f"{a}|{b}" for a, b in edges)
    flow_code = "F" + hashlib.md5(seed.encode("utf-8")).hexdigest()[:2].upper()
    incoming = {c for _, c in edges}
    adj: Dict[str, List[str]] = {}
    for a, b in edges:
        adj.setdefault(a, []).append(b)
    node_paths: Dict[str, str] = {}

    def _walk(node: str, path: str) -> None:
        if node in node_paths:
            return
        node_paths[node] = path
        for nxt in adj.get(node, []):
            _walk(nxt, f"{path}.{sys_codes.get(nxt, nxt)}")

    for r in [n for n in sys_codes if n not in incoming] or list(sys_codes):
        _walk(r, sys_codes[r])
    for n in sys_codes:
        node_paths.setdefault(n, sys_codes[n])
    fl = FlowDef(name=" → ".join(n["name"] for n in nodes), code=flow_code,
                 sys_codes=sys_codes, edges=list(edges), node_paths=node_paths)
    registry[edges] = fl
    return fl

def _find_binding_in_text(seg: str, bindings: List[Dict[str, Any]],
                          source: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """散文段落 → 绑定记录：段落**包含**某绑定名（取最长命中）；本系统别名同样命中。"""
    n = normalize_decision_text(seg)
    if not n:
        return None
    if any(a and normalize_decision_text(a) in n for a in _SELF_ALIASES):
        return source if source.get("name") else None
    best, best_len = None, 0
    for b in bindings:
        bn = normalize_decision_text(b.get("name") or "")
        if bn and bn in n and len(bn) > best_len:
            best, best_len = b, len(bn)
    return best

def _prose_auto_flows(text: str, bindings: List[Dict[str, Any]],
                      source: Dict[str, Any],
                      registry: Dict[Any, "FlowDef"]) -> List["FlowDef"]:
    """扫描交互章节文字说明（非表格行）里的多元链路，自动建流。

    节点提取对散文措辞宽容：段内**包含**绑定名即命中；首段（箭头前）取末词、
    尾段（箭头后）取首词再解析——「余额查询链路为 POS终端」「冶商三方渠道，订单系统直接…」
    这类带修饰的前后缀不会污染节点名。门槛 ≥1 个节点命中绑定 / 本系统即可建流
    （0 命中的纯状态机文案「待支付 → 已支付」不建流；即使偶建冗余流，无条目归入时
    `render_flow_view` 也不会渲染，无副作用）。表格行不在此扫（行级拆分单独处理）。
    """
    flows: List["FlowDef"] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("|"):
            continue
        for chunk in re.finditer(r"[^。；;\n]*→[^。;\n]*", s):
            segs = [x for x in _DIR_CHAIN_ARROW_RE.split(chunk.group(0))]
            raw: List[str] = []
            for k, seg in enumerate(segs):
                seg = seg.strip()
                if not seg:
                    continue
                if k == 0 and len(segs) > 1:
                    seg = seg.split()[-1] if seg.split() else seg          # 箭头前取末词
                elif k == len(segs) - 1 and len(segs) > 1:
                    seg = re.split(r"[，,。、；;（）()：:]", seg)[0] or seg   # 箭头后取首词
                seg = _strip_name_noise(seg)
                if not seg:
                    continue
                b = _find_binding_in_text(seg, bindings, source)
                raw.append((b.get("name") if b else seg))
            nodes: List[Dict[str, Any]] = []
            for p in raw:
                if not p:
                    continue
                nd = _resolve_chain_node(p, bindings, source)
                if nodes and nodes[-1]["name"] == nd["name"]:
                    continue                                               # 相邻重复折叠
                nodes.append(nd)
            if len(nodes) >= 3 and any(n["resolved"] for n in nodes):
                flows.append(_chain_flow(nodes, registry))
    return flows

def parse_declared_direction(detail: str, source: Optional[Dict[str, Any]] = None,
                             bindings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, str]:
    """从契约要点里解析**真实调用方向**，返回 `{caller, caller_id, callee, callee_id}`。

    支持写法（取第一个命中）：
      - `方向：订单系统 → 支付系统`（调用方 → 被调方）
      - `方向：支付系统 ← 订单系统`（等价于上面，箭头反向书写）
      - `调用方：订单系统；被调方：支付系统`
      - `方向：本系统 → 订单系统`（本系统 = 该条目的产出系统）
    两侧都能对上绑定记录才算完整；否则尽力给出名字，`*_id` 留空（由门禁提示补全）。
    """
    out = {"caller": "", "caller_id": "", "callee": "", "callee_id": ""}
    text = detail or ""
    bindings = bindings or []
    seg_m = _DIRECTION_SEG_RE.search(text)
    seg = seg_m.group(1) if seg_m else ""
    caller = callee = ""
    if seg:
        fwd = _ARROW_FORWARD_RE.search(seg)
        if fwd:
            caller, callee = fwd.group(1), fwd.group(2)
        else:
            back = _ARROW_BACKWARD_RE.search(seg)
            if back:
                # `A ← B`：B 调用 A
                callee, caller = back.group(1), back.group(2)
    if not (caller and callee):
        cm, dm = _CALLER_LABEL_RE.search(text), _CALLEE_LABEL_RE.search(text)
        caller = caller or (cm.group(1) if cm else "")
        callee = callee or (dm.group(1) if dm else "")

    source = source or {}
    for role, raw in (("caller", caller), ("callee", callee)):
        name = _strip_name_noise(raw)
        if not name:
            continue
        b = _match_binding_name(name, bindings)
        if b is None and normalize_decision_text(name) in _SELF_ALIASES and source.get("name"):
            b = source
        if b is not None:
            # 名称一律取绑定信息（name 优先、空则仓库名），**不采 research 原文**：
            # 模型写「支付平台」「支付中心」会让同一系统在台账里有多个名字。
            out[role] = binding_display_name(b)
            out[role + "_id"] = b.get("id") or ""
        else:
            # 未绑定系统（外部三方等）→ 确定性伪节点：让外部直调也能落地为合法方向
            # （callee_id 非空，方向才算完整、可进下游；与入账路径的 ext 伪节点同口径）。
            node = _resolve_chain_node(name, bindings, source)
            out[role] = node.get("name") or name
            out[role + "_id"] = node.get("id") or ""
    return out

def direction_complete(entry: Dict[str, Any]) -> bool:
    """方向是否已明确（两侧都对上绑定系统）——未知方向不许进下游施工。"""
    return bool(entry.get("caller_id") and entry.get("callee_id"))

def _ledger_lookup(ledger_entries: Optional[List[Dict[str, Any]]]
                   ) -> Dict[Any, Dict[str, Any]]:
    """构建 research 门禁对账查表。

    键分三层（后者是前者的容错兜底）：
      1) 有序 `(source_id, peer_id, iface)` —— 精确匹配；
      2) 无序 `frozenset({source_id, peer_id}), iface)` —— 跨系统交互的「方向」只关心
         这两个系统之间发生了什么，不关心谁是 source 谁是 peer：台账条目的取向由**先入账**
         的系统决定，与当前被确认的系统可能相反，故按无序对匹配，避免「已确认却因取向反了
         而被门禁重判拦截」；
      3) 无序对兜底 `frozenset({source_id, peer_id}), ""` —— 仅当该对端系统内**只有一条**
         台账条目时启用，应对 research 与台账接口措辞不同（如 research 写「余额查询（POS直调
         订单系统）」、台账只存「余额查询」）的弱匹配；同一对端有多条接口时不兜底，避免误宽恕。
    """
    lut: Dict[Any, Dict[str, Any]] = {}
    pair_count: Dict[frozenset, int] = {}
    for e in (ledger_entries or []):
        src, peer = _ledger_src_peer(e)
        pair = frozenset(s for s in (src, peer) if s)
        iface = normalize_decision_text(e.get("iface") or "")
        for key in ((src, peer, iface), (pair, iface)):
            if key not in lut:
                lut[key] = e
        pair_count[pair] = pair_count.get(pair, 0) + 1
    # 单条目对端对：补「对端兜底」键（多条目对不补，避免误宽恕）
    for e in (ledger_entries or []):
        src, peer = _ledger_src_peer(e)
        pair = frozenset(s for s in (src, peer) if s)
        if len(pair) == 2 and pair_count.get(pair, 0) == 1:
            key = (pair, "")
            if key not in lut:
                lut[key] = e
    return lut

def _ledger_src_peer(entry: Dict[str, Any]) -> Tuple[str, str]:
    """台账条目取 (source_id, peer_id)，peer 缺失时由 systems 二元组补齐。"""
    src = entry.get("source_id") or ""
    peer = entry.get("peer_id") or ""
    syms = entry.get("systems") or []
    if not peer and len(syms) == 2:
        peer = next((s for s in syms if s != src), "")
    return src, peer

def _effective_direction_complete(entry: Dict[str, Any]) -> bool:
    """方向是否可视为已明确：两侧齐全，或已确认条目仅缺一侧且能由「对端对」唯一反推。

    背景：research 写「方向：POS终端 → 订单系统」时，「POS终端」不是绑定代码库
    （绑定的是「支付系统」），`parse_declared_direction` 解析不出 caller → caller_id 留空，
    但 callee_id（订单系统）已解析。该条目人工确认后 `status=confirmed`，方向意图明确，
    只是存储上 caller_id 缺一侧。其 `systems` 恰好是两方对端对，故另一侧可由对端对唯一
    确定——视为方向已具备，等价于人工确认时的真实意图。

    仅用于门禁对账（`_ledger_satisfies`），**不改存储、不改投影**：投影仍用严格的
    `direction_complete`，避免把语义上确实未解析的条目（如「三方直调，不经支付系统」）
    错误地标成已对齐。
    """
    if direction_complete(entry):
        return True
    c = entry.get("caller_id") or ""
    e = entry.get("callee_id") or ""
    if not c and not e:
        return False
    syms = entry.get("systems") or entry.get("pair") or []
    syms = [s for s in syms if s]
    if len(syms) != 2:
        return False
    known = c or e
    if known not in syms:
        return False
    rest = [s for s in syms if s != known]
    return len(rest) == 1

def _ledger_satisfies(entry: Dict[str, Any], lut: Dict[Any, Dict[str, Any]],
                      need_direction: bool, need_evidence: bool) -> bool:
    """research 解析条目是否已被对应台账条目补齐方向 / 证据。

    匹配优先级：`(source_id, peer_id, iface)` 精确 → 无序对 `+ iface` 精确
    → 无序对同对端兜底（仅单条目对端对）。
    仅当对应台账条目确实方向已明确 / 含 `evidence` 时才算满足——若台账也没解析，
    则不对账（仍交由门禁拦截，避免双向漏判）。
    """
    src = entry.get("source_id") or ""
    peer = entry.get("peer_id") or ""
    iface = normalize_decision_text(entry.get("iface") or "")
    pair = frozenset(s for s in (src, peer) if s)
    e = (lut.get((src, peer, iface))
         or lut.get((pair, iface))
         or lut.get((pair, "")))
    if e is None:
        return False
    if need_direction and not _effective_direction_complete(e):
        return False
    if need_evidence and not (e.get("evidence") or []):
        return False
    return True

def system_role(entry: Dict[str, Any], codebase_id: str = None) -> str:
    """某系统在该条目里的角色（供投影用：本系统是调用方还是被调方）。"""
    if not codebase_id:
        return ""
    if codebase_id == (entry.get("caller_id") or ""):
        return "本系统为调用方，调用对端"
    if codebase_id == (entry.get("callee_id") or ""):
        return "本系统为被调方，对端调用本系统"
    return "本系统角色待标注" if not direction_complete(entry) else ""
