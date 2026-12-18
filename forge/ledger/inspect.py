"""台账自检：条目结论、疑似重复、系统对覆盖。

三件事都属于「机制层可见性」，不下判断、不改数据：
  - `decorate_entry`：在 `verdict.evaluate` 的三态结论上补投影 / 门禁文案所需的旧字段
    （2026-11-17 重构：结论统一由 `verdict.py` 产出，这里不再自带一套判据）；
  - `suspect_duplicates`：两侧对**同一条交互**的称呼天然不同（一边 Kafka topic、一边 DTO 类名），
    三级归并认不出，台账里就会出现两条各带单侧证据的「同一事实」。这里只做提示，
    合并仍走人工（误并两条不同契约的代价远高于多一条待确认）；
  - `system_pair_coverage`：多库场景下「哪两个系统之间一条契约都没有」必须可见——
    门禁只能拦「写错了」，拦不住「压根没写」。
"""

import re

from typing import (
    Any,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
)
from .common import STATUS_CONFIRMED, STATUS_CONFLICT, binding_display_name
from .contract import entry_contract
from .flow import ifaces_compatible
from .entries import (
    contract_confidence,
    contract_missing,
    manually_decided,
)
from .verdict import attach

# 这些词在两个不同交互里也几乎必然共现，不能当「疑似同一交互」的证据
_STOP_WORDS = {
    "支付", "订单", "系统", "字段", "方向", "时机", "幂等", "补偿", "证据", "调用",
    "接口", "事件", "请求", "响应", "回调", "通知", "查询", "服务", "平台", "业务",
    "本系统", "对端", "代码", "实现", "现有", "流程", "数据", "信息", "状态",
    # 同一技术栈里必然出现的动作/属性词：两个不同交互也会同时命中
    "定时", "渠道", "重试", "对账", "签名", "加密", "解密", "金额", "成功", "失败",
    "超时", "异步", "同步", "发送", "接收", "处理", "对应", "相关", "依赖", "机制",
    # 代码结构词（从路径里剥漏的残余）：两个契约都属于同一技术栈，命中它们零信息量
    "com", "org", "net", "java", "main", "src", "impl", "api", "dto", "vo", "bo",
    "service", "services", "controller", "handler", "listener", "client", "common",
    "util", "utils", "model", "models", "entity", "mapper", "repository", "config",
    "request", "response", "result", "param", "params", "get", "set", "list", "page",
    "info", "url", "uri", "path", "file", "code", "type", "name", "value", "test",
}

# 中文必须**先整词剥除再切二元组**：否则「支付系统」会被切成「支付/付系/系统」，
# 「付系」这种跨词残渣既不是停用词也不是特征词，会把每一对都判成疑似重复
# （真实需求里 C-1/C-4 的理由就是「payamount、付系、单系、定时」）。
_ZH_STOP_PHRASES = tuple(sorted(
    (w for w in _STOP_WORDS if re.fullmatch(r"[\u4e00-\u9fa5]{2,}", w)),
    key=len, reverse=True))

# 特征词抽取前先剥掉代码路径 / 行号 / 方法后缀：否则 `com/jy/oms/...`、
# `#L142`、`.java` 会变成 com/java/main/oms 这类高频噪声词，把「疑似重复」的
# 理由污染成「重叠：com、java、main」（实测真实需求里 2 对疑似重复全部是这么报的）。
_PATH_NOISE_RE = re.compile(r"[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs"
                            r"|xml|yaml|yml|sql|properties)", re.I)
_ANCHOR_NOISE_RE = re.compile(r"(?:#L\d+|:\d+|:\w+\(\))")

_ZH_RUN_RE = re.compile(r"[\u4e00-\u9fa5]+")
_EN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")


def _strip_path(raw: str) -> str:
    """把一条代码路径压成「文件名主干」——只丢目录，不丢类名。

    目录是仓库结构（`com/jy/oms/service/...`），同类交互必然共享；文件名主干
    （`KafkaSynService`）才是这条契约的特征，必须留。
    """
    return re.split(r"[\\/]", raw)[-1].split(".")[0]


def _tokens(text: str) -> Set[str]:
    """可比较的特征词：中文按二元组、英文按 3 字符以上单词（都小写、去停用词）。

    三步，顺序不能换：
      1. 路径压成文件名主干（剥目录）；
      2. 中文停用词整词剥除（避免跨词二元组残渣）；
      3. 切中文二元组 + 英文单词，再去停用词。
    """
    out: Set[str] = set()
    s = _ANCHOR_NOISE_RE.sub(" ", _PATH_NOISE_RE.sub(lambda m: " " + _strip_path(m.group(0)) + " ",
                                                    text or ""))
    for phrase in _ZH_STOP_PHRASES:
        s = s.replace(phrase, "、")
    for run in _ZH_RUN_RE.findall(s):
        for i in range(len(run) - 1):
            gram = run[i:i + 2]
            if gram not in _STOP_WORDS:
                out.add(gram)
    for word in _EN_TOKEN_RE.findall(s):
        low = word.lower()
        if low not in _STOP_WORDS and len(low) >= 3:
            out.add(low)
    return out


def decorate_entry(entry: Dict[str, Any], bound_ids: Optional[Set[str]] = None,
                   bindings: Optional[List[Dict[str, Any]]] = None,
                   provisional: bool = False) -> Dict[str, Any]:
    """给条目挂结论 + 投影 / 门禁用的旧字段（不改原对象）。

    结论（state / reason / action）**只由 `verdict.evaluate` 产出**，且每次读都按当前代码
    重算；本函数只补三样东西：

      - `confidence` / `missing`：`render.py` 的投影措辞与门禁文案仍在用（「双侧代码佐证」
        与「还差什么」要随契约一起下发给下游），口径由 `entries.py` 统一维护；
      - `provisional`：台账未定稿标记。它只影响**投影措辞的保守程度**，不影响条目结论——
        上一版拿它把已确认条目压成「单侧待确认」，徽标与事实相反，是本次重构要消除的。
    """
    contract = entry_contract(entry)
    out = attach(entry, bindings or [], bound_ids, contract=contract)
    out["provisional"] = bool(provisional)
    out["confidence"] = contract_confidence(out, provisional=provisional)
    out["missing"] = contract_missing(out)
    # 契约要点结构化（只读派生）：把自由文本里的「字段 / 时机 / 幂等 / 补偿」拆出来，
    # 并标出**两侧说法不一致的维度**——整体相似度只回答「像不像同一件事」，
    # 不回答「异步还是同步」，后者才是施工会踩的坑。不落库：正文被人工编辑后自动跟随。
    out["contract"] = contract
    out["both_sides_code"] = out["confidence"] == "both_sides_code"
    # 旧口径自动确认（无人工背书、也非双侧代码）：保留标记供「校准」接口与审计查看，
    # 主表不再渲染成徽标——三态结论已经把「可信到什么程度」讲清楚了。
    out["rejudge_needed"] = bool(
        (out.get("status") or "") == STATUS_CONFIRMED
        and out["confidence"] == "single_side"
        and not manually_decided(out))
    return out


def _feature_weight(token: str) -> int:
    """特征词权重：长标识符（≥8 字符，`payamount`/`paymentresult` 这类）算 2 分。

    为什么加权而不是单纯降阈值：单一长标识符就已经是「同一业务字段」的强信号，
    而 `orderid`/`rrn` 这种公共路由键只是弱信号——两者都能出现在同一对系统的不同交互里，
    但只有前者值得单独提示。
    """
    return 2 if len(token) >= 8 else 1


def suspect_duplicates(entries: List[Dict[str, Any]],
                       min_score: int = 2) -> List[Dict[str, Any]]:
    """找出「疑似同一条交互被记成两条」的条目对（只提示，不自动合并）。

    判据（同时满足）：
      1. 同一个**无向**系统对（两端系统集合相同）；
      2. 同一个**有向**调用关系（caller / callee 都一致）——方向不同是不同契约；
      3. **接口身份不冲突**（`ifaces_compatible`）：两边都能识别出请求路径 / topic /
         `类.方法` 且明确不同时直接判否——同一对系统的两个端点天然共用 `mchId`、
         `outTradeNo` 这类字段，光靠词重叠会把 `POST /pay/pos` 和 `POST /trade/sync`
         报成「疑似同一条交互」，而两者请求连接根本不同；
      4. 特征词加权分 ≥ `min_score`（中文二元组 + 英文单词，去停用词；长标识符算 2 分）。

    第 4 条只用于「接口名对不上但语义同一」的情形：一边记的是 topic、另一边记的是 DTO
    类名时，接口身份无从比较，才退回词重叠找线索。特征词必须**先剥代码路径、再整词剥
    中文停用词**：否则每条都共享 `com/java/main/oms` 或 `付系/单系` 这类残渣。
    """
    alive = [e for e in (entries or []) if not e.get("dangling")]
    out: List[Dict[str, Any]] = []
    for i in range(len(alive)):
        a = alive[i]
        a_pair = frozenset(a.get("systems") or [])
        a_dir = (a.get("caller_id") or "", a.get("callee_id") or "")
        if not a_pair or not all(a_dir):
            continue
        a_iface = a.get("iface") or ""
        a_tokens = _tokens(f"{a_iface} {a.get('detail') or ''}")
        if not a_tokens:
            continue
        for j in range(i + 1, len(alive)):
            b = alive[j]
            if frozenset(b.get("systems") or []) != a_pair:
                continue
            if (b.get("caller_id") or "", b.get("callee_id") or "") != a_dir:
                continue
            b_iface = b.get("iface") or ""
            # 接口身份是**否决性**证据：请求连接 / topic / 类.方法 明确不同，就不是同一条
            # 交互——哪怕两边字段名高度重合（同一对系统的两个端点天然共用 mchId/outTradeNo）。
            # 无此判别时 `POST /pay/pos` 与 `POST /trade/sync` 会被报成疑似重复（真实误报）。
            if not ifaces_compatible(a_iface, b_iface):
                continue
            shared = a_tokens & _tokens(f"{b_iface} {b.get('detail') or ''}")
            if sum(_feature_weight(t) for t in shared) < min_score:
                continue
            out.append({
                "a": a.get("id"), "b": b.get("id"),
                "a_iface": a.get("iface"), "b_iface": b.get("iface"),
                "shared": sorted(shared)[:6],
                "reason": ("同一系统对、同一调用方向，且契约特征词重叠："
                           + "、".join(sorted(shared)[:4])),
            })
    return out


def system_pair_coverage(entries: List[Dict[str, Any]],
                         bindings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """系统对覆盖矩阵：每个**有向**系统对的契约数 / 状态分布。

    只统计两端都绑定的系统（外部伪节点不计）；零契约的有向对也列出来——
    它可能是真的没有交互，也可能是本轮漏调研，需要人看一眼，因此**不参与门禁**。
    """
    ids = [(b.get("id") or "", binding_display_name(b)) for b in (bindings or []) if b.get("id")]
    rows: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for c, n in ids:
        for ce, ne in ids:
            if c == ce:
                continue
            rows[(c, ce)] = {"caller": n, "callee": ne,
                             "caller_id": c, "callee_id": ce,
                             "total": 0, "confirmed": 0, "pending": 0, "conflict": 0}
    for e in entries or []:
        key = (e.get("caller_id") or "", e.get("callee_id") or "")
        row = rows.get(key)
        if row is None:
            continue
        row["total"] += 1
        status = e.get("status") or ""
        if status == STATUS_CONFIRMED:
            row["confirmed"] += 1
        elif status == STATUS_CONFLICT:
            row["conflict"] += 1
        else:
            row["pending"] += 1
    return [rows[k] for k in sorted(rows)]
