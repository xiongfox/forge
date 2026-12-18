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
    _FILE_EXT_METH,
    _ARROW_RE,
    _CATEGORY_RE,
    _FLOW_RE,
    _IFACE_REST_PATH_RE,
    _IFACE_REST_VERB_PATH_RE,
    _IFACE_RPC_CLASS_RE,
    _IFACE_RPC_METHOD_RE,
    _IFACE_TOPIC_RE,
    _NON_HOST_CLS_RE,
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
        # 第 2 组是路径（第 1 组是动词）：接口短码只由路径派生，
        # 动词差异不改变「接口码」——它只影响身份判定，不影响分组展示。
        return re.sub(r"\s+", " ", m.group(2) or "").strip("` ")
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

# 路径归一前先剥掉「网关 / 版本 / 参数」这三类不改变端点身份的成分：
# `/api/v1/pay/pos`、`/pay/pos`、`/pay/pos/{orderId}` 指的都是同一个 POS 支付端点。
_GENERIC_PATH_SEGS = frozenset({
    "api", "apis", "rest", "openapi", "open", "internal", "gateway", "gw",
    "service", "services", "rpc", "web", "app", "gatewayapi",
})

_PATH_VAR_SEG_RE = re.compile(r"^(?:\{.*\}|:.*|\$.*|\[.*\]|<.*>)$")

_VERSION_SEG_RE = re.compile(r"^v\d+$")

def _path_key(path: str) -> Tuple[str, ...]:
    """REST 路径归一：小写、去查询串、参数段记 `*`、剥网关/版本前缀。"""
    segs: List[str] = []
    for raw in re.split(r"[?#]", path or "")[0].split("/"):
        s = raw.strip().lower()
        if not s:
            continue
        segs.append("*" if _PATH_VAR_SEG_RE.match(s) else s)
    while segs and (segs[0] in _GENERIC_PATH_SEGS or _VERSION_SEG_RE.match(segs[0])):
        segs.pop(0)
    return tuple(segs)

def _paths_compatible(a: Tuple[str, ...], b: Tuple[str, ...]) -> bool:
    """两个归一化路径是否可能指同一端点。

    容忍三种正常写法差异：网关前缀写没写（`/jy-oms/pay/pos` vs `/pay/pos`）、
    尾部参数段写没写（`/pay/pos` vs `/pay/pos/{orderId}`）、参数名不同（记作 `*`）。
    只有**确证不同**（如 `/pay/pos` vs `/trade/sync`）才返回 False。
    """
    def _trim_vars(segs: Tuple[str, ...]) -> Tuple[str, ...]:
        s = list(segs)
        while s and s[-1] == "*":
            s.pop()
        return tuple(s)

    a2, b2 = _trim_vars(a), _trim_vars(b)
    if not a2 or not b2 or a2 == b2:
        return True
    short, long_ = (a2, b2) if len(a2) <= len(b2) else (b2, a2)
    tail = long_[-len(short):]
    # 逐段比，`*` 视为通配——参数段位置一致但名字不同（{orderId} / :id）不算不同端点
    return all(x == y or "*" in (x, y) for x, y in zip(short, tail))

def same_iface(a: str, b: str) -> bool:
    """两段接口描述是否**确证是同一条交互**（`ifaces_compatible` 的严格版）。

    两个函数回答的问题不同，不能互相替代：
      - `ifaces_compatible`：「会不会是同一条」（怀疑重复时用）——识别不出身份也算「可能是」；
      - `same_iface`：「是不是同一条」（判断「台账记过没有」时用）——识别不出身份即 False。

    方向相反会带来完全不同的误报代价：前者放过一条提示只是少看一眼，后者误判「已覆盖」
    会让真正漏写的交互永远不被发现。因此这里宁可漏报（返回 False → 多报一条待补），
    也不在键为空 / 类型不同 / 路径都不完整时猜「同一条」。

    HTTP 动词按**三态**参与判定（见 `iface_key`）：两侧都写了且不同 → 确证不同端点；
    任一侧没写 → 通配（散文经常只写路径，这是有意保留的宽容）。
    """
    ka, va, verb_a = iface_key(a)
    kb, vb, verb_b = iface_key(b)
    if not ka or not kb or ka != kb or not va or not vb:
        return False
    if _verb_conflict(verb_a, verb_b):
        return False
    if ka == "rest":
        return _paths_compatible(tuple(x for x in va.split("/") if x),
                                 tuple(x for x in vb.split("/") if x))
    if ka == "mq":
        return va == vb
    ca, _, ma = va.partition(".")
    cb, _, mb = vb.partition(".")
    if ca != cb:
        return False
    return not (ma and mb and ma != mb)


def _verb_conflict(verb_a: str, verb_b: str) -> bool:
    """两侧**都写了**动词且不同 → 不同端点；任一侧没写就是通配（不冲突）。

    为什么不做成「动词必须相等」：research 写契约要点时常只写路径（`/pos/pay`），
    代码里是 `@PostMapping("/pos/pay")`；硬要求相等会把这类合规契约全判成「不存在」。
    反过来，两侧都明确写了不同动词（`GET` vs `POST`）时是确证不同端点——运行时必是 405，
    合并或判「核到」都会让下游照错的方向施工。
    """
    return bool(verb_a and verb_b and verb_a != verb_b)


def _mq_key(topic: str) -> str:
    """MQ 身份键：**只做大小写归一，不抹分隔符**。

    `order.paid` / `order_paid` / `orderpaid` 是三个不同的 topic；原先把非字母数字全抹掉，
    于是三者同键——代码里消费 `order_paid` 会被台账的 `order.paid`「覆盖」，漏写清单静默少一条。
    分隔符归一只允许用于**候选生成**（`blocking_key`）。
    """
    return re.sub(r"\s+", "", (topic or "").strip("` ")).lower()


def iface_key(text: str) -> Tuple[str, str, str]:
    """接口身份 `(kind, key, verb)`——`iface_identity` 的并列版，多带一个 HTTP 动词。

    为什么并列而不是改 `iface_identity` 的返回值：多处按 2 元组解包（`kind, key = ...`），
    加第三元会静默解包失败或错位；而动词只在「判定同一性」的几处需要。

    `verb` 语义严格三态：
      - `""`：正文**没写**动词（不是「未知为 GET」）——判定时通配；
      - `"GET" / "POST" / …`：正文写了，判定时必须与另一侧一致。

    `key` 归一化口径：
      - REST：路径小写、参数段记 `*`、剥网关/版本前缀（`_path_key`）；
      - MQ：topic 仅大小写归一（**保留分隔符**）；
      - RPC：`类.方法` 小写（点号保留）。
    """
    t = text or ""
    m = _IFACE_REST_VERB_PATH_RE.search(t)
    if m:
        verb = (m.group(1) or "").upper()
        path = re.sub(r"\s+", " ", m.group(2) or "").strip("` ")
        key = "/".join(_path_key(path))
        if key:
            return "rest", key, verb
    mp = _IFACE_REST_PATH_RE.search(t)
    if mp:
        key = "/".join(_path_key(mp.group(0)))
        if key:
            return "rest", key, ""
    m = _IFACE_TOPIC_RE.search(t)
    if m:
        return "mq", _mq_key(m.group(1) or ""), ""
    m = _IFACE_RPC_METHOD_RE.search(t)
    if m:
        cls, _, meth = (m.group(1) or "").partition(".")
        # `XxxRequest.pay()` / `XxxHandler.java` 都不是「哪个端点」（见 `iface_identity` 注释）
        if _NON_HOST_CLS_RE.search(cls) or meth.lower() in _FILE_EXT_METH:
            return "", "", ""
        return "rpc", (m.group(1) or "").lower(), ""
    m = _IFACE_RPC_CLASS_RE.search(t)
    if m:
        return "rpc", re.sub(r"[^a-z0-9]", "", (m.group(1) or "").lower()), ""
    return "", "", ""


def blocking_key(text: str) -> str:
    """候选生成用的**宽松**键：抹掉一切非字母数字（`order.paid` == `order_paid`）。

    只允许用于「先把可能相关的条目筛出来」这一步（blocking）。判定、覆盖、索引一律用
    `iface_key`——把宽松键拿去判同一性，就是 `order.paid` 吃掉 `order_paid` 的由来。
    """
    kind, key, _ = iface_key(text)
    if not kind or not key:
        return ""
    return re.sub(r"[^a-z0-9]", "", key.lower())


def iface_identity(text: str) -> Tuple[str, str]:
    """接口身份 `(kind, key)`，kind ∈ `rest` / `mq` / `rpc` / 空串（识别不出）。

    与 `_extract_iface` 共用同一组正则与优先级（REST → MQ → RPC），保证「归并」与
    「疑似重复」两处对同一段文字的口径一致；区别是这里额外给出**可比对的归一化键**：
    REST 走路径、MQ 走 topic 名、RPC 走 `类.方法`。

    实现已收口到 `iface_key`（唯一判据源）：本函数只是丢掉动词的 2 元组视图。
    需要动词判定（`same_iface` / `ifaces_compatible` / 端点索引）时直接用 `iface_key`。
    """
    kind, key, _verb = iface_key(text)
    return kind, key

def ifaces_compatible(a: str, b: str) -> bool:
    """两段接口描述是否**可能**指同一条交互；False 只用于「确证不同」。

    判定顺序（先松后严，宁可放过也不错杀——漏一条提示的代价远小于把两条不同契约
    说成重复）：
      - 任一识别不出身份 → True（无从比较）；
      - 同步调用（REST/RPC）与消息（MQ）互比 → False（一次调用与一条消息不是一个对象）；
      - REST ↔ REST：归一化路径不同且不构成前后缀 → False；
      - MQ ↔ MQ：topic 名不同 → False；
      - RPC ↔ RPC：类不同，或同类不同方法（两边都写全时） → False；
      - REST ↔ RPC：同一端点的两种写法（`/pay/pos` 与 `PosPayController.posPay`），
        键不可比 → True。
    """
    ka, va, verb_a = iface_key(a)
    kb, vb, verb_b = iface_key(b)
    if not ka or not kb:
        return True
    if _verb_conflict(verb_a, verb_b):
        return False
    if (ka == "mq") != (kb == "mq"):
        return False
    if ka != kb:
        return True
    if ka == "rest":
        return _paths_compatible(tuple(x for x in va.split("/") if x),
                                 tuple(x for x in vb.split("/") if x))
    if ka == "mq":
        return va == vb
    ca, _, ma = va.partition(".")
    cb, _, mb = vb.partition(".")
    if ca != cb:
        return False
    return not (ma and mb and ma != mb)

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
