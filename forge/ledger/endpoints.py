"""接口声明可核实性：契约里写的请求路径 / topic / 类.方法 是否真在绑定代码库里。

为什么需要（真实案例 2026-11-16）：C-3 声明 `POST /notify/yeshang
(AbstractNotifyHandler.handleNotify)`，证据 `t_payment_f/.../AbstractNotifyHandler.java`
**真实存在**——但那个类是渠道回调的内部处理器（`NotifyProcess` 用
`notifyHandles.get(channelId)` 分发），支付系统里没有任何 `/notify/yeshang` 映射
（全仓唯一的 `/notify` 路由是 `NotifyToolController` 的 `/web/tPay/notify/tool`），
订单系统里也没有。**证据真、接口假**：下游会照着不存在的端点去写客户端，比没有证据更危险。

与 `evidence.py` 的分工：那边校验「证据文件是否存在」，这里校验「接口本身是否存在」。
两者共用同一条纪律——**宁可不判，不可误杀**：
  - 识别不出接口形态（只写 DTO / 类名 / 「支付结果回调」这种）→ 不判；
  - 绑定库没有本地目录、索引失败、仓库过大 → 不判；
  - 只有「所有绑定库都可查，且每一处都查不到」才判 False。

判定口径与 `flow.iface_identity` 一致（同一套归一化），避免三处对同一段文字各说各话。
"""

import logging
import os
import re
import time

from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
)

from .common import _IFACE_RPC_CLASS_RE, _NON_HOST_CLS_RE, binding_display_name
from .flow import _path_key, _paths_compatible, iface_key, iface_identity

logger = logging.getLogger(__name__)

# 只扫源码与配置：端点映射在代码里，topic 名可能写在代码或 yml/properties 里
_SCAN_EXTS = (".java", ".kt", ".kts", ".scala", ".xml", ".yml", ".yaml", ".properties")
# 单文件超 1.5MB 的（压缩包产物 / 巨型 XML）跳过，避免无谓 IO
_MAX_FILE_BYTES = 1_500_000
# 单仓库累计扫描上限：超过就整体放弃判定（宁可说「查不了」，也不能因截断误判「不存在」）
_MAX_SCAN_BYTES = 80 * 1024 * 1024

_SKIP_DIRS = frozenset({".git", "node_modules", "target", "build", "dist", ".idea", ".gradle"})

# 契约里可能出现的 Spring 映射注解（含 @RequestMapping(method = POST) 这种写法）
_MAPPING_RE = re.compile(
    r"@(RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping|PatchMapping)"
    r"\s*(?:\(([^()]*)\))?", re.S)   # 括号可省：`@PostMapping` 裸注解也是合法映射
_STR_LIT_RE = re.compile(r'"([^"]*)"')
_TYPE_DECL_RE = re.compile(r"\b(?:class|interface|enum|record)\s+(\w+)")

# 映射注解 → HTTP 动词（唯一来源：discover 也 import 这张表，不各写一份）
_VERBS = {
    "GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT",
    "DeleteMapping": "DELETE", "PatchMapping": "PATCH",
}
_REQUEST_METHOD_RE = re.compile(r"RequestMethod\.([A-Z]+)")

# 「契约声明为新增 / 待实现」的接口：代码里本就没有，属合规声明，不能判成杜撰。
# research 门禁与台账确认共用这一条，避免一处放行、一处拦截。
# 此正则只豁免「接口存在性」那一维（端点代码里本就没有），不豁免「调研阶段做规划」——
# 调研产出里出现「需新建/需改造」等规划内容由 evidence.planning_in_research 单独判不合规。
# 2026-11-20 曾补「需新建/需改造」试图让规划内容合规入账，方向错误已回退：
# 调研阶段本就不产出规划，规划由 Plan / Design 阶段完成。
NEW_IFACE_HINT_RE = re.compile(
    r"新增|待实现|待开发|计划新增|新建接口|尚未实现|代码中尚无")

# root → (建成时间, 索引 | None)。None 表示该仓不可查（放弃判定）。
# 必须带时间：长跑的进程里代码随时会新增端点，永不过期的缓存会把新接口判成「不存在」，
# 变成「开发者刚加完接口却被门禁拦住」的假故障。
_INDEX_CACHE: Dict[str, Tuple[float, Optional["_CodeIndex"]]] = {}
_INDEX_TTL_SECONDS = 600


@dataclass
class _CodeIndex:
    # 端点 → 该处出现的**代码角色**（client / controller / producer / consumer）；
    # 角色为空时记 `""`（能核到、但判不出调用方还是被调方，例如 topic 写在 yml 里）。
    #
    # 键是 `(verb, segs)` 而不是裸 `segs`：端点身份是 `(path, method)` 二元组
    # （OpenAPI 口径）。原先只按路径建索引，于是契约写 `POST /pay/pos`、代码里只有
    # `@GetMapping("/pay/pos")` 也判「核到」——运行时是 405，台账说没问题。
    # `verb` 为 `""` 表示该映射没写动词（`@RequestMapping` 无 method），比较时通配。
    paths: Dict[Tuple[str, Tuple[str, ...]], Set[str]] = field(default_factory=dict)
    # topic / 字符串字面量 → 角色。键是**原样小写**（不抹分隔符）：
    # `order.paid` 与 `order_paid` 是两个 topic，抹平会把后者吃掉。
    literals: Dict[str, Set[str]] = field(default_factory=dict)
    classes: Dict[str, str] = field(default_factory=dict)      # 去非字母数字小写类名 → 相对路径


# 代码角色：调用方（client / producer）vs 被调方（controller / consumer）。
# 「双方都查到」不等于「双方各就各位」——两边都是 Controller、或两边都只是引用同一个 DTO，
# 都证明不了这是一条跨系统契约。角色一致才算双向命中。
_CALLER_ROLES = frozenset({"client", "producer"})
_CALLEE_ROLES = frozenset({"controller", "consumer"})

_ROLE_PATTERNS = (
    ("client", re.compile(r"@FeignClient|@HttpExchange|@DubboReference|@Reference\b")),
    ("controller", re.compile(r"@RestController|@Controller\b")),
    ("consumer", re.compile(
        r"@KafkaListener|@RabbitListener|@RocketMQMessageListener|@JmsListener"
        r"|@StreamListener|@RocketMQMessageListener")),
    ("producer", re.compile(
        r"KafkaTemplate|RabbitTemplate|RocketMQTemplate|KafkaProducer|DefaultMQProducer"
        r"|MessageProducer|convertAndSend|syncSend|asyncSend")),
)


def _roles_of(text: str) -> Set[str]:
    """文件里出现的代码角色（可多个：既是 Feign Client 又是 Controller 的仓）。"""
    out = set()
    for role, rx in _ROLE_PATTERNS:
        if rx.search(text or ""):
            out.add(role)
    return out



def _norm_literal(s: str) -> str:
    """**候选生成**用的宽松字面量键（抹掉非字母数字）。

    判定与索引不能用它：`order.paid` / `order_paid` 会被抹成同一个键。
    判定口径见 `_literal_key`；本函数只剩 blocking（RPC 类名索引）用途。
    """
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _literal_key(s: str) -> str:
    """topic / 配置值的**判定**键：只做大小写与空白归一，保留分隔符。"""
    return re.sub(r"\s+", "", (s or "").strip().strip("'\"`")).lower()


# topic 名的**形态**判据：只有长得像名字的字面量才进索引，也才算「这个库能判 topic」。
#
# 为什么必须在**索引处**就过滤（2026-12-06 实测）：`literals` 收的是源码里全部字符串
# 字面量，真实仓库满是 `"x"/>`、`"not found"`、URL、SQL 片段。`_ready("mq")` 只问
# 「literals 非空」，于是**一个**无关字面量就能让整库变成「topic 可判」，接着契约里
# 任何 topic 都会判成「代码里不存在」→ 整批 MQ 契约被判杜撰剔除。售后系统 research
# 现场就是：POS 侧 `<?xml version="1.0"?>` 让 `topic: order.paid` 判假、条目被丢。
# 判据宁宽勿窄（只排「显然不是名字」的串）：字符集合 + 长度 + 至少一个字母，
# 否则会把 `orderpaid` 这类无分隔符的合法 topic 一起排掉、变成新的误杀。
_TOPIC_SHAPE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")


def _topic_ok(raw: str) -> bool:
    """该字面量是否可能是 topic 名（用于索引收纳与「能否判 topic」的容量判据）。

    判据看**原串**、且是整串全匹配：`_literal_key` 会抹掉空格，`"not found"` 于是也
    变成 `notfound`、长得像一个 topic；而按分隔符切出来的 `"order`（多词句子的前半）
    也会看着像。topic 名只由字母数字与 `. _ : -` 组成，这一条就把提示语 / SQL / URL /
    XML 属性值全排掉，同时保留 `orderpaid` 这类无分隔符的合法名字。
    """
    s = (raw or "").strip()
    if not _TOPIC_SHAPE_RE.fullmatch(s):
        return False
    k = _literal_key(s)
    return 4 <= len(k) <= 120 and bool(re.search(r"[a-z]", k))


def _read_text(path: Path) -> str:
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


def _join(base: str, sub: str) -> str:
    if not base:
        return sub
    if not sub:
        return base
    if sub.startswith("/") and sub.startswith(base.rstrip("/")):
        return sub
    return base.rstrip("/") + "/" + sub.lstrip("/")


def _mapping_verb(anno: str, args: str) -> str:
    """一条映射注解的 HTTP 动词；`""` = 没写（比较时通配）。"""
    verb = _VERBS.get(anno, "")
    if verb:
        return verb
    m = _REQUEST_METHOD_RE.search(args or "")
    return (m.group(1) if m else "").upper()


def _endpoint_routes(text: str) -> List[Tuple[str, str]]:
    """一个文件里的**真实端点** `(verb, path)`：类级 `@RequestMapping` 只作前缀。

    与 `_endpoint_paths` 同一套拼接规则（类级前缀 + 方法级路径；裸方法映射取前缀），
    多带一个动词——端点身份是 `(path, method)` 二元组，只有路径无法区分
    `GET /pay/pos` 与 `POST /pay/pos`。

    类级映射的动词**不参与**：`@RequestMapping("/pay")` 上的 `method=` 不写就等于不限，
    把它当成方法动词会凭空造出一条不存在的端点身份。
    """
    decl = _TYPE_DECL_RE.search(text)
    split_at = decl.start() if decl else len(text)
    base = ""
    routes: List[Tuple[str, str]] = []
    bare = False                    # 有方法级映射但没写路径 → 端点就是类级前缀
    bare_verb = ""
    for m in _MAPPING_RE.finditer(text):
        anno = m.group(1)
        args = m.group(2) or ""
        lits = _STR_LIT_RE.findall(args)
        if m.start() < split_at:
            if lits:
                base = lits[0]      # 类级只取第一个值（value / path）
            continue
        verb = _mapping_verb(anno, args)
        if not lits:
            bare = True
            bare_verb = bare_verb or verb
            continue
        for s in lits:
            routes.append((verb, _join(base, s)))
    if base and (bare or not routes):
        routes.append((bare_verb, base))
    return [(v, p) for v, p in routes if p]


def _endpoint_paths(text: str) -> List[str]:
    """一个文件里的**真实端点**路径（不带动词的视图，保留给只关心路径的调用方）。

    两个坑都要避开：
      - 只取方法级字面量会漏：`@RequestMapping("/pos")` + `@RequestMapping("/pay")` 的真路径
        `/pos/pay` 只存在于拼接结果里；
      - 把类级前缀当成端点会误放行：`/pos` 单独成条时，模型写的 `/pay/pos`（段序颠倒）
        会因为「`/pos` 是它的后缀」被判成存在——实测就是这么放过一条颠倒路径的。
    因此类级只在「方法级没给路径」（如裸 `@GetMapping`）时才单独成条。
    """
    return [p for _verb, p in _endpoint_routes(text)]


def _iface_symbol(iface: str) -> Optional[Tuple[str, str]]:
    """接口描述里括号注的 `类.方法`（如 `(PosPayController.posPay)`）——同样是可核项。

    真实案例：`POST /pay/pos (PosPayController.posPay)` 里的 `posPay` 在
    `PosPayController` 里根本不存在（实际方法叫 `singlePay`），路径也被写反了。
    只核路径而不核这个符号，改对路径后错误方法名仍会留在契约里。
    """
    m = re.search(r"\b([A-Z]\w{2,})\.(\w+)\b", iface or "")
    return (m.group(1), m.group(2)) if m else None


def _symbol_skippable(symbol: Optional[Tuple[str, str]]) -> bool:
    """括号注的 `类` 是否根本不该承载端点方法（请求 / 响应 / 传输对象）。"""
    return bool(symbol) and bool(_NON_HOST_CLS_RE.search(symbol[0]))


def _method_declared(body: str, meth: str) -> bool:
    """方法是否在文件里**被声明**（而不是被调用）。

    `posTradeService.posPay(...)` 这种调用也含 `posPay(`，裸子串匹配会把一个不存在的方法
    判成存在（实测 `PosPayController.posPay` 就是这么蒙对的，真实方法叫 `singlePay`）。
    因此要求方法名前面不是 `.`：声明处前面是返回类型/修饰符，调用处前面是接收者。
    """
    return bool(re.search(rf"(?<![\w.]){re.escape(meth)}\s*\(", body or ""))


def _symbol_ok(symbol: Tuple[str, str], idx: "_CodeIndex", root: Path) -> bool:
    """`类.方法` 是否真的存在于这个仓库（类须存在；写了方法则方法须在该类文件里声明）。"""
    cls, meth = symbol
    rel = idx.classes.get(_norm_literal(cls))
    if not rel:
        return False
    return _method_declared(_read_text(root / rel).lower(), meth.lower())


def _build_index(root: Path) -> Optional["_CodeIndex"]:
    idx = _CodeIndex()
    spent = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                if not name.lower().endswith(_SCAN_EXTS):
                    continue
                full = Path(dirpath) / name
                try:
                    size = full.stat().st_size
                except OSError:
                    continue
                spent += size
                if spent > _MAX_SCAN_BYTES:
                    logger.info(f"[ledger] 仓库 {root} 源码累计超 "
                                f"{_MAX_SCAN_BYTES // (1024 * 1024)}MB，跳过接口核实")
                    return None
                text = _read_text(full)
                if not text:
                    continue
                roles = _roles_of(text) or {""}
                for verb, raw in _endpoint_routes(text):
                    segs = _path_key(raw)
                    if segs:
                        idx.paths.setdefault((verb, segs), set()).update(roles)
                for lit in _STR_LIT_RE.findall(text):
                    if not _topic_ok(lit):
                        continue
                    idx.literals.setdefault(_literal_key(lit), set()).update(roles)
                for line in text.splitlines():
                    # yml / properties 的值也可能是 topic 名（`spring.kafka.topics=a.b.c`）
                    if ":" in line or "=" in line:
                        raw = re.split(r"[:=]", line, 1)[-1].split("#")[0]
                        for tok in re.split(r"[,;\s]+", raw):
                            # 值里的短词 / 纯数字不是 topic；配置里没有注解可判角色 → 记空角色
                            if _topic_ok(tok):
                                idx.literals.setdefault(_literal_key(tok), set()).add("")
                rel = os.path.relpath(str(full), str(root)).replace("\\", "/")
                for cls in _TYPE_DECL_RE.findall(text):
                    idx.classes.setdefault(_norm_literal(cls), rel)
    except Exception as ex:      # 任何遍历异常都当作「查不了」，不当作「不存在」
        logger.info(f"[ledger] 建接口索引失败（{root}）：{ex}")
        return None
    return idx


def _code_index(root: Path) -> Optional["_CodeIndex"]:
    key = str(root)
    hit = _INDEX_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _INDEX_TTL_SECONDS:
        return hit[1]
    idx = _build_index(root) if root.is_dir() else None
    _INDEX_CACHE[key] = (time.time(), idx)
    return idx


def _ready(kind: str, idx: "_CodeIndex") -> bool:
    """这个仓库是否「可查」该类接口：扫不到任何同类形态就视为查不了。

    必要性：扫描器只认 Spring 映射注解 / 字符串字面量 / 类型声明。纯库仓、非 Java 技术栈、
    网关配置驱动的路由都可能一条都扫不到——此时「查不到」并不等于「不存在」，
    必须退回 `None`（不判），否则会把整批合规契约打成杜撰。
    """
    if kind == "rest":
        return bool(idx.paths)
    if kind == "mq":
        # `literals` 在索引处已按 `_topic_ok` 过滤：只有「长得像 topic」的字面量才会让
        # 本库被视为可判。否则源码里任何一个 `"x"/>` 都能把整库变成「topic 可判」，
        # 进而把契约里的每个 topic 判成「不存在」。
        return bool(idx.literals)
    return bool(idx.classes)


def _hit_roles(kind: str, key: str, idx: "_CodeIndex", root: Path,
               verb: str = "") -> Set[str]:
    """该库命中的**代码角色**集合；空集 = 没命中（注意 `{""}` 是「命中了但判不出角色」）。

    `verb` 三态与 `flow.iface_key` 一致：`""`（契约没写动词）→ 通配任意动词；
    写了则只认同动词（`@RequestMapping` 无 method 的端点也认——它的 verb 是 `""`）。
    """
    if kind == "rest":
        segs = tuple(x for x in key.split("/") if x)
        if not segs:
            return set()
        roles: Set[str] = set()
        for (v, p), rs in idx.paths.items():
            if verb and v and v != verb:
                continue
            if _paths_compatible(segs, p):
                roles |= rs
        return roles
    if kind == "mq":
        k = _literal_key(key)
        return set(idx.literals.get(k) or ()) if k else set()
    cls, _, meth = key.partition(".")
    rel = idx.classes.get(_norm_literal(cls))
    if not rel:
        return set()
    if meth and not _method_declared(_read_text(root / rel).lower(), meth.lower()):
        return set()
    return _roles_of(_read_text(root / rel)) or {""}


def _hit(kind: str, key: str, idx: _CodeIndex, root: Path) -> bool:
    return bool(_hit_roles(kind, key, idx, root))



def _scan(kind: str, key: str,
          bindings: Optional[List[Dict[str, Any]]],
          verb: str = "") -> Tuple[List[Dict[str, Any]], List[str]]:
    """逐绑定库扫一遍：`(已索引的库记录, 压根没法索引的库名)`。

    每条记录：`{name, id, path, idx, ready, roles}`。`ready` 表示「这个仓里有同类形态」
    （REST 有映射 / MQ 有字面量 / RPC 有类声明），只有 ready 的库才谈得上「此处没有」。

    三者语义严格不同，混用就会误杀：
      - **ready**：查不到就是「此处确实没有」；
      - **有索引但不 ready**：扫过了，但这个仓里一条 Spring 映射都没有——调用方用
        RestTemplate 拼 URL、或纯库仓，都属正常；它不阻断判否（否则每个调用方仓都会把
        「查不到」变成「查不了」），但也不能拿来证明端点存在；
      - **没法索引**（无本地目录 / 索引失败 / 超 80MB）：既不能证明存在也不能证明不存在，
        **只有它们才会阻断判否**。
    """
    records: List[Dict[str, Any]] = []
    unindexed: List[str] = []
    for b in bindings or []:
        name = binding_display_name(b or {}) or "未命名"
        root = ((b or {}).get("local_path") or "").strip()
        idx = _code_index(Path(root)) if root else None
        if idx is None:
            unindexed.append(name)
            continue
        r = Path(root)
        records.append({
            "name": name, "id": (b or {}).get("id") or "", "path": r, "idx": idx,
            "ready": _ready(kind, idx),
            "roles": _hit_roles(kind, key, idx, r, verb),
        })
    return records, unindexed


_LEVEL_LABEL = {"rest": "端点映射", "mq": "topic / 配置字面量", "rpc": "类型声明"}


def _capability(recs: List[Dict[str, Any]], unindexed: List[str],
                kind: str) -> List[Dict[str, Any]]:
    """每个绑定库的**判定能力**，随结论一起下发（判否必须可审计）。

    为什么必须逐库列出：同一个 `verdict=False`，可能是「三个库都查了确实没有」，
    也可能是「只有一个纯调用方仓可判」——后者是误杀。只写「路径不存在」无法区分。
    """
    label = _LEVEL_LABEL.get(kind, "同类形态")
    out = [{"name": r["name"], "id": r.get("id") or "",
            "level": (label if r["ready"] else f"无{label}"),
            "can_judge": bool(r["ready"])} for r in recs]
    out += [{"name": n, "id": "", "level": "无本地目录 / 索引失败", "can_judge": False}
            for n in unindexed]
    return out


def _capability_note(cap: List[Dict[str, Any]]) -> str:
    """能力矩阵的一句话摘要（进 reason，界面与日志都读它）。"""
    yes = [f"{c['name']}（{c['level']}）" for c in cap if c["can_judge"]]
    no = [f"{c['name']}（{c['level']}）" for c in cap if not c["can_judge"]]
    parts = []
    if yes:
        parts.append("可判：" + "、".join(yes))
    if no:
        parts.append("不可判：" + "、".join(no))
    return "；".join(parts)


def verify_iface(iface: str, bindings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """契约声明的接口能否在绑定代码库里核到。

    返回 `{checked, verdict, kind, key, verb, found_in, reason, symbol, unreadable, capability}`：
      - `checked=False`：识别不出接口形态 / 所有绑定库都不可查 → `verdict=None`，不参与门禁；
      - `verdict=True`：在某一个绑定库里核到（`found_in` 给出是哪个系统）；
      - `verdict=False`：**所有可查的绑定库都查不到**——「疑似杜撰」的硬证据，
        `reason` 说明是路径 / 动词 / topic 不存在，还是括号注的 `类.方法` 不存在；
      - `capability`：逐库的判定能力（可判 / 不可判及原因），`reason` 带一句摘要。
    """
    kind, key, verb = iface_key(iface)
    symbol = _iface_symbol(iface)
    res: Dict[str, Any] = {"checked": False, "verdict": None, "kind": kind, "key": key,
                           "verb": verb, "found_in": "", "reason": "", "symbol": "",
                           "unreadable": [], "capability": []}
    if not kind or not key:
        return res
    recs, unindexed = _scan(kind, key, bindings, verb)
    res["unreadable"] = unindexed
    res["capability"] = _capability(recs, unindexed, kind)
    judgeable = [r for r in recs if r["ready"]]
    label = {"rest": "请求路径", "mq": "topic", "rpc": "接口方法"}.get(kind, "接口")
    shown = f"{verb} {key}" if verb else key
    hits = [r for r in recs if r["roles"]]
    if not judgeable:
        return res
    res["checked"] = True
    if not hits:
        # 有库没 clone / 索引失败时不能判「不存在」——那个库里可能就有这个端点。
        # 这条纪律原先只对符号生效，路径判决却无条件 False，会把未 clone 的正常契约打成杜撰。
        if unindexed:
            res["reason"] = (f"{label}「{shown}」在可查的 {len(judgeable)} 个库中未命中，"
                             f"但 {'、'.join(unindexed)} 不可查，放弃判定")
            return res
        res.update({"verdict": False,
                    "reason": (f"{label}「{shown}」在代码中不存在"
                               f"（{_capability_note(res['capability'])}）")})
        return res
    # 符号可能在**另一个**系统里（接口定义在支付、调用方 Client 在订单），所以在全部已索引库里找
    # （含没有映射的仓：Feign Client / 纯接口类往往就在那种仓里）。
    # 有库查不了（未 clone）时不做符号判决——查不了不等于不存在。
    if symbol and not unindexed and not _symbol_skippable(symbol):
        res["symbol"] = f"{symbol[0]}.{symbol[1]}"
        if not any(_symbol_ok(symbol, r["idx"], r["path"]) for r in recs):
            res.update({"verdict": False,
                        "reason": f"括号注的接口符号 {res['symbol']} 在代码中不存在"})
            return res
    res.update({"verdict": True, "found_in": hits[0]["name"]})
    return res


def verify_bilateral(iface: str,
                     bindings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """双侧准核：不只是「两边都查到」，而是「两边各就各位」。

    返回 `{checked, verdict, kind, key, sides, caller, callee, reason, unreadable}`：
      - `verdict="bilateral"`：至少两个**不同**的绑定库里，一侧以调用方角色（Feign Client /
        MQ producer）命中、另一侧以被调方角色（Controller / MQ consumer）命中；
      - `"single"`：只有一侧命中，或两侧都是同一角色（都在报同一个 DTO 不算契约）；
      - `"absent"`：所有可查库都查不到（疑似杜撰）；
      - `"unreadable"`：有库不可查，无法下结论——**不判否**；
      - `"unknown"`：识别不出接口形态（只在正文里写「支付结果回调」这类），无从核起。

    为什么需要角色而不是简单「都命中」：Feign Client 与 Controller 都用 `@PostMapping`，
    DTO 也会被两侧同时引用；只数命中数会把「双方都引用了同一个类」当成契约成立。
    """
    kind, key, verb = iface_key(iface)
    symbol = _iface_symbol(iface)
    res: Dict[str, Any] = {
        "checked": False, "verdict": "unknown", "kind": kind, "key": key, "verb": verb,
        "sides": {}, "caller": None, "callee": None, "reason": "", "unreadable": [],
        "symbol": "", "capability": [],
    }
    if not kind or not key:
        res["reason"] = "识别不出接口形态（无路径 / topic / 类.方法），无从双侧核验"
        return res
    recs, unindexed = _scan(kind, key, bindings, verb)
    res["unreadable"] = unindexed
    res["capability"] = _capability(recs, unindexed, kind)
    judgeable = [r for r in recs if r["ready"]]
    res["checked"] = bool(judgeable)
    label = {"rest": "请求路径", "mq": "topic", "rpc": "接口方法"}.get(kind, "接口")
    shown = f"{verb} {key}" if verb else key
    hits = [r for r in recs if r["roles"]]
    for r in hits:
        res["sides"][r["id"] or r["name"]] = {"name": r["name"],
                                              "roles": sorted(x for x in r["roles"] if x)}
    if not judgeable:
        res["reason"] = (f"没有可判的库（{'、'.join(unindexed) or '未绑定本地目录'}），"
                         f"无法双侧核实")
        return res
    # 括号注的符号也要核（路径对、方法名错同样是假契约）；有库不可查时不做符号判决。
    if symbol and not unindexed and not _symbol_skippable(symbol):
        res["symbol"] = f"{symbol[0]}.{symbol[1]}"
        if not any(_symbol_ok(symbol, r["idx"], r["path"]) for r in recs):
            res.update({"verdict": "absent",
                        "reason": f"括号注的接口符号 {res['symbol']} 在代码中不存在"})
            return res
    callers = [r for r in hits if r["roles"] & _CALLER_ROLES]
    callees = [r for r in hits if r["roles"] & _CALLEE_ROLES]
    pair = next(((c, e) for c in callers for e in callees if c["id"] != e["id"]), None)
    if pair:
        res.update({"verdict": "bilateral",
                    "caller": {"id": pair[0]["id"], "name": pair[0]["name"]},
                    "callee": {"id": pair[1]["id"], "name": pair[1]["name"]},
                    "reason": (f"调用方 {pair[0]['name']}（Feign Client / producer 角色）"
                               f"与被调方 {pair[1]['name']}（Controller / consumer 角色）双侧命中")})
        return res
    if unindexed:
        # 已命中的一侧不足以定论：另一侧可能就在那个没 clone 的库里。
        res.update({"verdict": "unreadable",
                    "reason": (f"{label}「{shown}」在 {'、'.join(r['name'] for r in hits)} 命中，"
                               f"但 {'、'.join(unindexed)} 不可查，无法确认另一侧")})
        return res
    if not hits:
        res.update({"verdict": "absent",
                    "reason": (f"{label}「{shown}」在所有可判库中都不存在"
                               f"（{_capability_note(res['capability'])}）")})
        return res
    res.update({"verdict": "single",
                "reason": (f"只有 {'、'.join(r['name'] for r in hits)} 命中（或两侧同为一种角色），"
                           f"未形成「一侧调用、一侧提供」的双向佐证")})
    return res


def admit_iface(iface: str, detail: str, bindings: Optional[List[Dict[str, Any]]] = None,
                peer_id: str = "") -> Dict[str, Any]:
    """契约**准入**判定：能不能作为正式契约进台账。

    `admission` ∈
      - `bilateral`（正式）：双侧角色一致命中——最强证据；
      - `designed`（正式）：正文声明「新增 / 待实现」，本轮才要建的接口，代码里当然还没有；
      - `external`（正式）：对端是外部系统（无代码可核），只能人工确认；
      - `unverifiable`（正式）：识别不出接口形态，核不了——沿用人工确认，不因此拒收；
      - `single` / `unreadable` / `absent`（**候选**）：证据不足以称为契约，
        进候选池留痕，不投影、不拦门禁，待对端补齐代码或人工转正。
    """
    bound_ids = {(b or {}).get("id") or "" for b in (bindings or [])}
    if peer_id and peer_id not in bound_ids:
        return {"admission": "external", "admission_reason": "对端为外部系统（无代码可核，需人工确认）",
                "bilateral": None}
    if NEW_IFACE_HINT_RE.search(detail or ""):
        return {"admission": "designed", "admission_reason": "正文声明为新增/待实现接口，代码中尚不存在",
                "bilateral": None}
    v = verify_bilateral(iface, bindings)
    verdict = v.get("verdict")
    if verdict == "bilateral":
        return {"admission": "bilateral", "admission_reason": v.get("reason") or "", "bilateral": v}
    if verdict in ("single", "unreadable", "absent"):
        return {"admission": verdict, "admission_reason": v.get("reason") or "", "bilateral": v}
    return {"admission": "unverifiable", "admission_reason": v.get("reason") or "", "bilateral": v}



def verify_code_ref(iface: str,
                    bindings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """唯一判据：接口声明引用的**类 / 方法**（或 REST 路径 / MQ topic）是否在绑定代码库真实存在。

    三态（与 `verify_iface` 完全一致，本函数是它的语义化门面，供「前置准入」调用）：
      - `exists=True`：核到了——类 + 方法（若写了）在代码里真实存在；
      - `exists=False`：可查的库都查了、确证不存在——臆造，不得纳入评估；
      - `exists=None`：查不了（形态识别不出 / 库未 clone / 实现方在绑定库外）——放行不判否。

    为什么单独抽出来：research「先校验、通过才纳入评估」、`inspect_research_interaction`
    门禁、确认时刻重判必须用同一个判据。否则解析时放行、门禁时打回（或反过来），
    同一份产出在不同环节结论摇摆。类.方法核到方法级（`_symbol_ok` + `_method_declared`）：
    调用处 `xxx.method(` 不算声明，因此 `IAfterSaleRpcService.lackCommit` 这类按语义编的
    方法名会被判 False。
    """
    v = verify_iface(iface, bindings)
    return {"exists": v.get("verdict"), "checked": v.get("checked"),
            "kind": v.get("kind"), "key": v.get("key"), "reason": v.get("reason")}


def iface_verdict(iface: str,
                  bindings: Optional[List[Dict[str, Any]]] = None) -> Optional[bool]:
    """`verify_code_ref` 的布尔精简值：True / False / None（无法判定）。

    存进条目字段 `iface_verified`——`None` 必须与 `False` 区分：前者是「没查」，
    后者是「查了没有」。混为一谈会让「未 clone 的仓库」把所有条目都打成杜撰。
    """
    return verify_code_ref(iface, bindings)["exists"]


# 接口形态一致性规约（2026-11-20）：阶段产出写的接口，形态必须与写法自洽。
#   - REST（HTTP）：写「请求路径 + 提供该路径的被调方 Controller 类」，如
#     `POST /api/order/detail（OrderDetailController）`；
#   - RPC（Feign/Dubbo）：写「接口类.方法」，如 `IOrderBackendRpcService.queryOrderDetails()`，
#     **不套 HTTP 路径**；
#   - MQ：写 `topic: TOPIC（Producer/Consumer 类）`。
# 事故原型：`GET /api/order/query（IAfterSaleBackendRpcService.queryOrder）`——REST 路径配
# RPC 服务类，而且这个类和方法都是按命名惯例臆造的。存在性门禁只判「查不查得到」，
# 这类「形态混搭」即使路径侥幸命中也可能流入台账，故单独做一道纯文本形态判据。
#
# 判据刻意保守（守「宁可不判，不可误杀」）：只判一种铁定错误——REST 形态（有 HTTP
# 动词 + 路径）却括号注了 RPC 服务类后缀（`I*Service` / `*RpcService` / `*Facade`…），
# 因为 REST 路径的宿主应是被调方 Controller，绝不会是这些。MQ 与纯 RPC 形态一律不判
# （MQ 的 Listener/Consumer 类与 RPC 后缀重叠，套用会误伤 `topic: X（PayResultListener）`）。
# 复用 `iface_identity` / `_iface_symbol` / `_IFACE_RPC_CLASS_RE`，不另写识别口径。
#
# 2026-11-20 收窄（方案 §6.1）：`Client` / `Api` 后缀是**本侧调用点**，不是被调方宿主。
# 出向契约记录的是「本系统在哪个调用点发起这次 HTTP 调用」，而被调方 Controller 未必可写
# ——外部三方平台（如鲸品云 `ext:9d66a6`）根本没有代码可核，本侧只有
# `JpyOpenPlatformClient.invoke` 这种泛化调用。把「路径 + 调用类」判成混搭，等于要求调用方
# 实现别人的端点，那条契约永远无法写过门禁。事故：C-1
# `POST /openplatform/finance/verifyBill/unVerify/page（JpyOpenPlatformClient.invoke）`。
_CALL_SITE_CLS_RE = re.compile(r"(?:Client|Api)$", re.I)


def iface_shape_issue(iface: str) -> Optional[str]:
    """接口形态混搭则返回人读原因；合规或无从判返回 None。

    唯一判据：kind=rest（有 HTTP 动词 + 请求路径）且括号注的符号类是 RPC **服务**类后缀
    （`I*Service` / `*RpcService` / `*Provider` / `*Facade`…）→「REST 路径配 RPC 服务类」。
    被调方宿主类（Controller / Resource / Endpoint）、本侧调用点（`*Client` / `*Api`）、
    传输对象（`*Req` / `*DTO`）以及其余形态（rpc/mq/识别不出）一律放行。
    """
    kind, _ = iface_identity(iface or "")
    if kind != "rest":
        return None
    sym = _iface_symbol(iface or "")
    if not sym:
        return None
    cls, meth = sym
    # REST 括号里若是 Controller/Resource/Endpoint 等宿主类，属合规写法，放行。
    if re.search(r"(?:Controller|Resource|Endpoint)$", cls, re.I):
        return None
    # 传输对象（*Req/*DTO/…）不是端点宿主，由其它门禁管，形态判据不误判。
    if _NON_HOST_CLS_RE.search(cls):
        return None
    # 本侧调用点（Feign Client / 封装 Api 类）：记录的是「谁发起调用」，不是端点宿主。
    if _CALL_SITE_CLS_RE.search(cls):
        return None
    # REST 路径 + RPC 服务类后缀 = 铁定混搭。
    if _IFACE_RPC_CLASS_RE.fullmatch(cls):
        return (
            f"接口形态混搭：REST 请求路径却括号注了 RPC 服务类「{cls}.{meth}」。"
            "REST 接口应写「请求路径 + 提供该路径的被调方 Controller 类」"
            "（如 `POST /api/order/detail（OrderDetailController）`），"
            "或写本侧调用点（如 `（OrderClient.detail）`）；"
            "RPC 接口才写「接口类.方法」（如 `IOrderBackendRpcService.queryOrderDetails()`），"
            "且不得套 HTTP 路径"
        )
    return None


def clear_iface_cache() -> None:
    """清掉索引缓存（测试 / 代码库路径变更后调用）。"""
    _INDEX_CACHE.clear()
