"""需求实现链路：research 声明的业务流（`flow` 声明）→ 台账的骨架。

为什么要有这一层（2026-11-17，用户原话「用系统交互台账来支撑跨系统契约」）

上一版按**需求标题特征词**匹配契约文本来判相关性，方向就错了：需求多半是**新功能**，
它的实现路径在存量代码里根本不存在，标题里的词（冶商 / 购物卡）自然不会出现在
一份写「订单系统 → 支付系统 /api/pay/sync」的契约里——于是最核心的支付侧契约被判「说不清」，
而碰巧命中标题的 POS 提单反而排在最前。判据必须换成**结构**：

    需求要实现的是一条链路（POS终端 → 订单系统 → 支付系统 → 冶商平台）；
    落在链路这条拓扑上的交互，就是本需求范围内的交互；两端都不在链路上的，才是无关。

链路的事实源是各系统 research 的**显式声明**：`flow <名称> = A → B → C`。
不用散文里的「A → B」自动建流（`direction._prose_auto_flows`）——那是逐行措辞的副产物，
一份文档里可能散落十几种写法，拿它当需求链路等于把整章都当链路。声明是 research 主动
写的「本需求的业务流」，它才代表实现路径。

判定刻意保守（与台账其余判据一致：宁可放过、不可误杀）：
  - 两端都在某条链路上 → `in`（同一条边上还有别的业务动作也算——用户 2026-11-17 选「算相关，
    人工折叠」，不按业务动作做机器分辨）；
  - 一端在链路、另一端是外部系统（`ext:` 伪节点 / 未绑定名） → `in`（链路末端本来就通向外部平台）；
  - 一端在链路、另一端是**已绑定但链路没写**的系统 → `unknown`（可能是链路漏声明，不折叠）；
  - 两端都不在链路、且两端都是绑定系统 → `out`（这才是「与本次需求无关」）；
  - 一条链路声明都没有 → 交回标题特征词的兜底（见 scope.py），不做结构性判断。

`out` 不是删除：条目仍在库里，人工可一键「纳入范围」，且人工改判会被记住（`scope_locked`），
重新归并不再覆盖。
"""

import logging
import re

from typing import Any, Dict, Iterable, List, Optional, Tuple

from .common import binding_display_name, _match_binding_name, normalize_decision_text
from .flow import parse_flow_declarations

logger = logging.getLogger(__name__)

SCOPE_IN = "in"
SCOPE_OUT = "out"
SCOPE_UNKNOWN = "unknown"

# 泛指对端：名字没写清（不是「外部系统」这种明确判断，而是「谁调谁」这一侧压根没点名）
GENERIC_NODE = frozenset({
    "对端", "外部", "第三方", "上游", "下游", "其他", "其它", "外系统", "外部系统",
    "第三方系统", "待定", "未知", "相关系统",
})

_NAME_NOISE_RE = re.compile(r"[\s`*（）()【】\[\]「」\"'：:，,。；;]+")


def _norm(name: str) -> str:
    """节点名归一（去 markdown / 括号噪声 + 全半角统一用 normalize_decision_text）。"""
    return normalize_decision_text(_NAME_NOISE_RE.sub("", name or ""))


def _is_external(entry: Dict[str, Any], side: str) -> bool:
    """该侧是否「外部系统」：伪节点 id、无 id、或名字本身就是泛指（对端 / 外部 / 第三方）。"""
    sid = (entry.get(f"{side}_id") or "")
    name = (entry.get(side) or "")
    if sid.startswith("ext:") or not sid:
        return True
    return _norm(name) in {_norm(x) for x in GENERIC_NODE}


def _node_keys(name: str, sid: str, bindings: List[Dict[str, Any]]) -> set:
    """一个节点可能被写成的所有键：绑定 id / 绑定显示名 / 名字本身。

    绑定系统在 research 里可能写成「订单系统」「订单中心」「jy-oms」三种，而台账条目里的
    `caller` 取的是绑定显示名、`caller_id` 取的是绑定 id——两种都要能对上链路的同一节点。
    """
    keys: set = set()
    n = _norm(name)
    if n:
        keys.add(f"name:{n}")
    if sid and not sid.startswith("ext:"):
        keys.add(f"sys:{sid}")
        for b in bindings or []:
            if (b.get("id") or "") == sid:
                keys.add(f"name:{_norm(binding_display_name(b))}")
                root = (b.get("local_path") or "").rstrip("/").rsplit("/", 1)[-1]
                if root:
                    keys.add(f"name:{_norm(root)}")
                break
    elif sid.startswith("ext:"):
        keys.add(f"ext:{sid}")
    if not sid:
        # 无 id（未解析）时，绑定名命中也算同一节点
        b = _match_binding_name(name, bindings or [])
        if b is not None:
            keys.add(f"sys:{b.get('id')}")
            keys.add(f"name:{_norm(binding_display_name(b))}")
    return keys


def _ordered_nodes(edges: Iterable[Tuple[str, str]]) -> List[str]:
    out: List[str] = []
    for a, b in edges:
        for n in (a, b):
            if n and n not in out:
                out.append(n)
    return out


def parse_chains(text: str, bindings: List[Dict[str, Any]],
                 source: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """从一份 research 正文里抽出**显式声明**的业务流，转成链路结构。

    返回单份声明的形状 `[{name, code, nodes, edges, systems, sources}]`（一条声明一个元素）。
    `nodes` 按拓扑首次出现顺序；`systems` 是链路里解析到绑定代码库的系统 id（外部平台不在其中）。
    `sources` 记「哪个系统的 research 声明的」——链路是跨系统累积的，出偏差时要知道去哪儿改。
    """
    flows = parse_flow_declarations(text or "")
    src_name = binding_display_name(source) if source else ""
    out: List[Dict[str, Any]] = []
    for fl in flows:
        edges: List[List[str]] = []
        systems: List[str] = []
        for a, b in fl.edges:
            pair: List[str] = []
            for raw in (a, b):
                bnd = _match_binding_name(raw, bindings or [])
                if bnd is not None and (bnd.get("id") or "") not in systems:
                    systems.append(bnd.get("id") or "")
                pair.append(binding_display_name(bnd) if bnd is not None else raw)
            edges.append(pair)
        nodes = _ordered_nodes((e[0], e[1]) for e in edges)
        if len(nodes) < 2:
            continue
        out.append({
            "name": fl.name or "",
            "code": fl.code or "",
            "nodes": nodes,
            "edges": edges,
            "systems": [s for s in systems if s],
            "sources": [src_name] if src_name else [],
        })
    return out


def merge_chains(prev: List[Dict[str, Any]],
                 new: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """跨系统累积链路：**按链路名合并**，但保留每一份声明的**真实拓扑**（`variants`）。

    同一需求业务流，各系统写的是同一张图的不同片段（订单侧 `POS终端 → 订单系统 → 冶商平台`、
    平台侧 `线下POS → 订单系统 → 支付系统 → 冶商平台`）。合并后两侧契约归到同一条业务流，
    用户不用猜哪条算数；但**绝不能把两个节点序列首尾相接**——那样会凭空造出
    `冶商平台 → 线下POS` 这条不存在的边。所以：
      - `variants`：每份声明的原始节点序列与边（真拓扑，用于展示与跳数）；
      - `nodes` / `edges`：并集，只用于「这条交互在不在链路上」的判定；
      - `primary`：节点最多的一份变体，作为这条链路的主拓扑展示。
    """
    out: List[Dict[str, Any]] = []
    index: Dict[str, Dict[str, Any]] = {}
    for c in list(prev or []) + list(new or []):
        name = (c.get("name") or "").strip() or "未命名链路"
        cur = index.get(name)
        if cur is None:
            cur = {"name": name, "code": "", "variants": [], "nodes": [], "edges": [],
                   "systems": [], "sources": []}
            index[name] = cur
            out.append(cur)
        if not cur.get("code") and c.get("code"):
            cur["code"] = c["code"]
        # 兼容两种输入：单份声明（nodes/edges 平铺）与已合并链路（variants）
        src_variants = c.get("variants") or [{
            "nodes": c.get("nodes") or [], "edges": c.get("edges") or [],
            "systems": c.get("systems") or [], "sources": c.get("sources") or []}]
        for v in src_variants:
            edges = [[str(x) for x in e][:2] for e in (v.get("edges") or []) if len(e or []) == 2]
            if not edges:
                continue
            sig = tuple(tuple(e) for e in edges)
            if any(tuple(tuple(x) for x in (w.get("edges") or [])) == sig
                   for w in cur["variants"]):
                continue
            cur["variants"].append({
                "nodes": list(v.get("nodes") or _ordered_nodes((e[0], e[1]) for e in edges)),
                "edges": edges,
                "systems": list(v.get("systems") or []),
                "sources": list(v.get("sources") or []),
            })
        nodes: List[str] = []
        edges_u: List[List[str]] = []
        for v in cur["variants"]:
            for n in v.get("nodes") or []:
                if n and n not in nodes:
                    nodes.append(n)
            for e in v.get("edges") or []:
                if e not in edges_u:
                    edges_u.append(e)
            for s in v.get("systems") or []:
                if s and s not in cur["systems"]:
                    cur["systems"].append(s)
            for s in v.get("sources") or []:
                if s and s not in cur["sources"]:
                    cur["sources"].append(s)
        cur["nodes"], cur["edges"] = nodes, edges_u
        cur["primary"] = max(cur["variants"], key=lambda v: len(v.get("nodes") or []),
                             default={"nodes": [], "edges": []})
    return out


def chain_topo(chain: Dict[str, Any]) -> str:
    """链路的可读拓扑（`POS终端 → 订单系统 → 冶商平台`）——取主变体，不拼凑变体。"""
    primary = chain.get("primary") or {}
    nodes = primary.get("nodes") or chain.get("nodes") or []
    return " → ".join(nodes) if nodes else ""


def _variants(chain: Dict[str, Any]) -> List[Dict[str, Any]]:
    return chain.get("variants") or [{
        "nodes": chain.get("nodes") or [], "edges": chain.get("edges") or []}]


def entry_chain(entry: Dict[str, Any], chains: List[Dict[str, Any]],
                bindings: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """一条契约（或候选）落在哪条链路上 → `{scope, chain, hop, reason, nodes}`。

    返回 None 表示「没有链路可判」（调用方应回落到标题特征词兜底）。
    """
    chains = [c for c in (chains or []) if (c.get("nodes") or [])]
    if not chains:
        return None
    ck = _node_keys(entry.get("caller") or "", entry.get("caller_id") or "", bindings or [])
    ek = _node_keys(entry.get("callee") or "", entry.get("callee_id") or "", bindings or [])
    one_sided: Optional[Dict[str, Any]] = None
    ext_caller, ext_callee = _is_external(entry, "caller"), _is_external(entry, "callee")

    for ch in chains:
        name = ch.get("name") or ""
        # 1) 精确边命中（含反向书写）：最强归属证据。逐变体匹配——跳数按该变体自己的边数算，
        #    拿并集算会把「平台侧多出来的那一跳」错算进订单侧的契约里。
        for v in _variants(ch):
            v_topo = " → ".join(v.get("nodes") or [])
            v_edges = v.get("edges") or []
            node_keys = {n: _node_keys(n, "", bindings or []) for n in (v.get("nodes") or [])}
            for i, pair in enumerate(v_edges):
                a, b = pair[0], pair[1]
                ak = node_keys.get(a) or _node_keys(a, "", bindings or [])
                bk = node_keys.get(b) or _node_keys(b, "", bindings or [])
                hop = f"{i + 1}/{len(v_edges)}"
                if (ak & ck) and (bk & ek):
                    return {"scope": SCOPE_IN, "chain": name, "hop": hop, "nodes": v_topo,
                            "reason": f"落在需求链路「{name}」第 {hop} 跳（{a} → {b}）"}
                if (ak & ek) and (bk & ck):
                    return {"scope": SCOPE_IN, "chain": name, "hop": hop, "nodes": v_topo,
                            "reason": f"落在需求链路「{name}」第 {hop} 跳（{a} → {b}，本条方向与之相反）"}
        # 2) 两端都在链路节点上（跨跳 / 未逐跳声明的相邻系统）——按并集判，宁可放过
        topo = chain_topo(ch)
        keyset: set = set()
        for n in ch.get("nodes") or []:
            keyset |= _node_keys(n, "", bindings or [])
        on_c, on_e = bool(keyset & ck), bool(keyset & ek)
        if on_c and on_e:
            return {"scope": SCOPE_IN, "chain": name, "hop": "", "nodes": topo,
                    "reason": f"两端系统都在需求链路「{name}」上（{topo}）"}
        if on_c or on_e:
            other = "callee" if on_c else "caller"
            other_name = (entry.get(other) or "").strip() or "未命名系统"
            if (ext_callee if on_c else ext_caller):
                cand = {"scope": SCOPE_IN, "chain": name, "hop": "", "nodes": topo,
                        "reason": (f"在需求链路「{name}」上；另一侧「{other_name}」不在链路声明里"
                                   f"（{topo}），按链路末端的外部系统处理")}
            else:
                cand = {"scope": SCOPE_UNKNOWN, "chain": name, "hop": "", "nodes": topo,
                        "reason": (f"链路「{name}」未声明「{other_name}」这一侧"
                                   f"（链路：{topo}）——可能是链路漏声明，先不折叠")}
            if one_sided is None or (one_sided["scope"] == SCOPE_UNKNOWN
                                     and cand["scope"] == SCOPE_IN):
                one_sided = cand
    if one_sided is not None:
        return one_sided
    # 3) 两端都不在任何链路上：只有「两端都是绑定系统」才敢判无关
    if ext_caller or ext_callee:
        return {"scope": SCOPE_UNKNOWN, "chain": "", "hop": "", "nodes": "",
                "reason": "链路判定不出（一侧是外部系统且不在任何链路上），不做折叠"}
    tops = "；".join(f"{c.get('name')}：{chain_topo(c)}" for c in chains[:3])
    return {"scope": SCOPE_OUT, "chain": "", "hop": "", "nodes": tops,
            "reason": (f"两端系统都不在需求链路上（{tops}）——"
                       f"这条交互是既有能力，不是本次需求要实现的路径")}


def summarize_chains(chains: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """下发给前端的链路摘要：主拓扑 + 各系统的写法变体（节点序列）。"""
    out: List[Dict[str, Any]] = []
    for c in chains or []:
        out.append({
            "name": c.get("name") or "",
            "nodes": list(c.get("nodes") or []),
            "topo": chain_topo(c),
            "variants": [" → ".join(v.get("nodes") or []) for v in _variants(c)],
            "systems": list(c.get("systems") or []),
            "sources": list(c.get("sources") or []),
            "hops": len((c.get("primary") or {}).get("edges") or c.get("edges") or []),
        })
    return out
