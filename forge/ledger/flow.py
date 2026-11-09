"""流声明解析与系统/接口编码（flow → FlowDef → 系统码/接口码）。"""

import hashlib
import logging
import re

from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    List,
    Tuple,
)

from .common import (
    _ARROW_RE,
    _CATEGORY_RE,
    _FLOW_RE,
    _IFACE_REST_PATH_RE,
    _IFACE_REST_VERB_PATH_RE,
    _IFACE_RPC_CLASS_RE,
    _IFACE_RPC_METHOD_RE,
    _IFACE_TOPIC_RE,
    _NODE_RE,
    _split_top,
)

logger = logging.getLogger(__name__)

def _parse_node(token: str, sys_codes: Dict[str, str]) -> str:
    token = token.strip()
    if not token:
        return ""
    m = _NODE_RE.match(token)
    if not m:
        return token
    name, code = m.group(1), m.group(2)
    if code:
        sys_codes[name] = code
    return name

def _expand_edges(seg: str, sys_codes: Dict[str, str]) -> List[Tuple[str, str]]:
    """把一段拓扑（如 `A → B → {C, D}`）展开成有向边列表（caller, callee）。"""
    parts = [p for p in _ARROW_RE.split(seg) if p.strip()]
    edges: List[Tuple[str, str]] = []
    prev = ""
    for p in parts:
        p = p.strip()
        if p.startswith("{"):
            inner = p[p.find("{") + 1: p.rfind("}")]
            for sub in _split_top(inner, ","):
                node = _parse_node(sub, sys_codes)
                if prev and node:
                    edges.append((prev, node))
            prev = ""  # 分组后的后续链从该分组之外重开（fan-in 的歧义交给多条 segment 表达）
        else:
            node = _parse_node(p, sys_codes)
            if prev and node:
                edges.append((prev, node))
            if node:
                prev = node
    return edges

@dataclass
class FlowDef:
    name: str
    code: str
    sys_codes: Dict[str, str]
    edges: List[Tuple[str, str]]
    node_paths: Dict[str, str]  # 系统名 → 从流起点累积的短码路由

def parse_flow_declarations(text: str) -> List[FlowDef]:
    """解析 research 里的 `flow` 声明，得到各业务流的拓扑与系统短码。

    语法：`flow <名称> [<流码>] = <拓扑>`；多条声明或拓扑用 `;` 分隔。
    拓扑支持线性链与扇出：`A[X] → B[Y] → {C[Z], D[W]}`；扇入用多条 `X → Z;` `Y → Z;`。
    未显式给码的系统中，中文/无字母数字名按名字做确定性短码（S01…），字母数字名取前 2 位。
    """
    flows: List[FlowDef] = []
    if not text:
        return flows
    for m in _FLOW_RE.finditer(text):
        name, code, topo = m.group(1), (m.group(2) or ""), m.group(3)
        sys_codes: Dict[str, str] = {}
        edges: List[Tuple[str, str]] = []
        for seg in _split_top(topo, ";"):
            edges += _expand_edges(seg, sys_codes)
        all_names = sorted({n for e in edges for n in e} | set(sys_codes))
        used = set(sys_codes.values())
        idx = 1
        for nm in all_names:
            if nm not in sys_codes:
                while f"S{idx:02d}" in used:
                    idx += 1
                sys_codes[nm] = f"S{idx:02d}"
                used.add(sys_codes[nm])
        code = code or _derive_flow_code(name)
        incoming = {c for _, c in edges}
        roots = [n for n in sys_codes if n not in incoming] or list(sys_codes)
        node_paths: Dict[str, str] = {}
        adj: Dict[str, List[str]] = {}
        for a, b in edges:
            adj.setdefault(a, []).append(b)

        def _walk(node: str, path: str) -> None:
            if node in node_paths:
                return
            node_paths[node] = path
            for nxt in adj.get(node, []):
                _walk(nxt, f"{path}.{sys_codes.get(nxt, nxt)}")

        for r in roots:
            _walk(r, sys_codes.get(r, r))
        for n in sys_codes:
            if n not in node_paths:
                node_paths[n] = sys_codes.get(n, n)
        flows.append(FlowDef(name=name, code=code, sys_codes=sys_codes,
                             edges=edges, node_paths=node_paths))
    return flows

def _derive_flow_code(name: str) -> str:
    alnum = re.sub(r"[^A-Za-z0-9]", "", name)
    return (alnum[:2].upper() if alnum else "F")

def _sys_code(name: str, sid: str) -> str:
    """系统短码（确定性、跨共享前缀唯一）。

    优先级：名字的 ascii 片段（稳定可读）→ 否则取 sid 末尾最具区分度的片段
    （共享前缀如 `requirement_codebases:aa` / `:bb` 直接截断前几位会相撞，故用尾部）
    → 否则对名字做确定性哈希兜底。
    这保证了「无 flow 声明的多元条目」退化为 `C-<调用方码>.<被调方码>.<接口码>` 时，
    同需求内不同系统不会撞码。
    """
    alnum = re.sub(r"[^A-Za-z0-9]", "", name or "")
    if alnum:
        return alnum[:4].upper()
    if sid:
        # 取 sid 末段标识（通常是 `:<id>` 后真实区分片段，如 requirement_codebases:aa → aa），
        # 共享前缀直接截断前几位会相撞，故优先尾部片段；再不行才取末 4 位字母数字。
        s = re.sub(r"[^A-Za-z0-9]", "", sid)
        if s:
            tail = sid.rsplit(":", 1)[-1] if ":" in sid else sid
            tail = re.sub(r"[^A-Za-z0-9]", "", tail)
            return (tail[:4].upper() if tail else ("Z" + s[-4:].upper()))
    return "Z" + hashlib.md5((name or "X").encode("utf-8")).hexdigest()[:4].upper()

def _extract_iface(text: str) -> str:
    """从一段文本里抽出「具体接口」标识，按类型归一化：

    - REST 接口 → 路径（自动剥除 HTTP 动词，因此 `POST /pos/pay` 与 `/pos/pay`
      归并为同一接口），优先级最高；
    - MQ → topic/queue/exchange 名；
    - RPC 接口 → 类名.方法名，最后回落到 RPC 风格类名（Service/Client/Api…）。
    Controller/Mapper/Repository 等 REST/DB 层**不会**被当成接口标识（它们必须按路径标识），
    因此 research 里 `PosPayController.singlePay()` 与 `/pos/pay` 会统一收敛到路径，避免重复契约。
    """
    t = text or ""
    # 1) REST：HTTP 动词 + 路径（最明确的 REST 标识）→ 归一化只取路径，
    #    便于 `POST /pos/pay` 与 `/pos/pay` 两种写法自动归并为同一接口。
    m = _IFACE_REST_VERB_PATH_RE.search(t)
    if m:
        return re.sub(r"\s+", " ", m.group(1) or "").strip("` ")
    # 2) REST：裸路径（无动词，但形如 /xxx/yyy）
    m = _IFACE_REST_PATH_RE.search(t)
    if m:
        return re.sub(r"\s+", " ", m.group(0) or "").strip("` ")
    # 3) MQ：topic / queue / exchange
    m = _IFACE_TOPIC_RE.search(t)
    if m:
        return re.sub(r"\s+", " ", m.group(1) or "").strip("` ")
    # 4) RPC：类名.方法名
    m = _IFACE_RPC_METHOD_RE.search(t)
    if m:
        return re.sub(r"\s+", " ", m.group(1) or "").strip("` ")
    # 5) RPC：仅类名（RPC 风格后缀；不含 Controller/Mapper/Repository 等 REST/DB 层）
    m = _IFACE_RPC_CLASS_RE.search(t)
    if m:
        return re.sub(r"\s+", " ", m.group(1) or "").strip("` ")
    return ""

def _derive_iface_code(iface: str) -> str:
    """接口稳定短码：先剥掉前导 HTTP 方法，再取路径末段（deduct/cancel/refund）或 Topic 名，
    放宽到 6 位，保证同边上的多接口不撞（否则所有 POST 端点都会坍成同一码）。"""
    core = _extract_iface(iface) or iface or "X"
    m = re.match(r"^(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+(.+)$", core, re.I)
    if m:
        core = m.group(1)
    if core.startswith("/"):
        seg = [p for p in core.split("/") if p][-1]      # /api/pay/deduct → deduct
    else:
        seg = core.split(":")[-1].strip() or core        # topic: order.paid → order.paid
    token = re.sub(r"[^A-Za-z0-9]", "", seg)
    if not token:
        token = re.sub(r"[^A-Za-z0-9]", "", core) or "X"
    return token[:6].upper()

def _is_category_only(text: str) -> bool:
    return (bool(text) and len(text) <= 14
            and bool(_CATEGORY_RE.match(text)) and not _extract_iface(text))

def _classify_entry(entry: Dict[str, Any], flows: List[FlowDef]) -> Dict[str, str]:
    """为条目算出 流名 / 流码 / 路由 / 接口码（供流视图分组；不编码进 ID）。

    路由定位：优先精确边匹配，否则两端都在某流里时取 callee 的累积路由；
    无流归属时退化为 `C-<调用方码>.<被调方码>`（仅用于流视图分组，不进 ID）。
    条目 ID 一律由 merge_entries 分配为自增唯一键 C-N。
    """
    caller = entry.get("caller") or ""
    callee = entry.get("callee") or ""
    caller_id = entry.get("caller_id") or ""
    callee_id = entry.get("callee_id") or ""
    iface = entry.get("iface") or "X"
    flow_code = ""
    flow_name = ""
    route = ""
    for fl in flows:
        if (caller, callee) in fl.edges:
            flow_name, flow_code = fl.name, fl.code
            route = fl.node_paths.get(callee, "")
            break
        if caller in fl.node_paths and callee in fl.node_paths:
            flow_name, flow_code = fl.name, fl.code
            route = fl.node_paths.get(callee, "")
            break
    if not route:
        a = _sys_code(caller, caller_id)
        b = _sys_code(callee, callee_id)
        route = f"{a}.{b}"
    iface_code = _derive_iface_code(iface)
    # 注：route 仅用于流视图分组，不编码进 ID；条目 ID 由 merge_entries 统一分配为 C-N。
    return {"flow": flow_name, "flow_code": flow_code, "route": route,
            "iface_code": iface_code}
