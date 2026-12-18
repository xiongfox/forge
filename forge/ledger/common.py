"""台账公共常量与基础工具（由 stage_ledger.py 拆分）。"""

import hashlib
import logging
import re

from difflib import SequenceMatcher
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Tuple,
)
from ..stage_constants import normalize_decision_text

logger = logging.getLogger(__name__)

__all__ = [
    "LEDGER_TITLE",
    "LEDGER_TABLE_HEADER",
    "_COL_ID",
    "_COL_PEER",
    "_COL_IFACE",
    "_COL_DETAIL",
    "_COL_VERSION",
    "_COL_STATUS",
    "STATUS_DRAFT",
    "STATUS_CONFIRMED",
    "STATUS_CONFLICT",
    "LEDGER_ENTRY_STATUSES",
    "PHASE_PROVISIONAL",
    "PHASE_FROZEN",
    "_PHASE_LABEL",
    "ADMISSION_BILATERAL",
    "ADMISSION_DESIGNED",
    "ADMISSION_EXTERNAL",
    "ADMISSION_UNVERIFIABLE",
    "ADMISSION_ACCEPTED",
    "ADMISSION_SINGLE",
    "ADMISSION_UNREADABLE",
    "ADMISSION_ABSENT",
    "FORMAL_ADMISSIONS",
    "CANDIDATE_ADMISSIONS",
    "_ADMISSION_LABEL",
    "_STATUS_LABEL",
    "_LABEL_STATUS",
    "_TABLE_ID_RE",
    "_ENTRY_ID_IN_TEXT_RE",
    "_ROW_VERSION_RE",
    "_MERGE_SIM_THRESHOLD",
    "_INTERACTION_HEADING_RE",
    "_EXCLUDE_HEADING_RE",
    "_STRICT_INTERACTION_HEADING_RE",
    "_IFACE_REST_VERB_PATH_RE",
    "_IFACE_REST_PATH_RE",
    "_IFACE_TOPIC_RE",
    "_IFACE_RPC_METHOD_RE",
    "_IFACE_RPC_CLASS_RE",
    "_NON_HOST_CLS_RE",
    "_CATEGORY_RE",
    "_COL_KINDS",
    "_FLOW_RE",
    "_ARROW_RE",
    "_NODE_RE",
    "_LIST_ITEM_RE",
    "_DIR_CHAIN_ARROW_RE",
    "_DIR_CHAIN_BACK_RE",
    "_PSEUDO_NAME_MAX",
    "_CONTRACT_REVISION_RE",
    "_BRACKET_ENTRY_RE",
    "_CELL_SPLIT_RE",
    "_PEER_SPLIT_RE",
    "_DIRECTION_SEG_RE",
    "_ARROW_FORWARD_RE",
    "_ARROW_BACKWARD_RE",
    "_CALLER_LABEL_RE",
    "_CALLEE_LABEL_RE",
    "_SELF_ALIASES",
    "_EVIDENCE_SEG_RE",
    "_CODE_PATH_RE",
    "_CODE_SYMBOL_RE",
    "_REQUIRED_COLS",
    "_PROJECTION_TAIL",
    "_PROJECTION_HEADING_RE",
    "_PROJECTION_TAIL_ANCHOR",
    "_HEADING_RE",
    "_CHECKLIST_SECTION_RE",
    "_LEDGER_LIST_ITEM_RE",
    "_LEGACY_ID_RE",
    "_split_top",
    "_strip_name_noise",
    "_name_segments",
    "_split_row",
    "_is_separator_row",
    "_cell",
    "_clip",
    "_direction",
    "render_entry_id",
    "normalize_entry_id",
    "_entry_sort_key",
    "_entry_serial_key",
    "_max_serial",
    "_similar",
    "_contract_core",
    "contract_body_without_direction",
    "strip_direction_clause",
    "entry_fingerprint",
    "_match_binding_name",
    "binding_repo_name",
    "binding_display_name",
    "binding_aliases",
]

LEDGER_TITLE = "跨系统交互契约台账"

LEDGER_TABLE_HEADER: Tuple[str, str, str, str, str, str] = (
    "ID", "对端系统", "接口/事件", "契约要点", "版本", "状态",
)

_COL_ID, _COL_PEER, _COL_IFACE, _COL_DETAIL, _COL_VERSION, _COL_STATUS = range(6)

STATUS_DRAFT = "draft"

STATUS_CONFIRMED = "confirmed"

STATUS_CONFLICT = "conflict"

LEDGER_ENTRY_STATUSES = (STATUS_DRAFT, STATUS_CONFLICT, STATUS_CONFIRMED)

# 台账**定稿阶段**（与条目 status 是两回事，别混）：
#   provisional —— 还有绑定系统没完成「来源阶段（默认 research）」的确认。此时台账里的条目
#                  只代表**单侧视角**：报出方看过自己的代码，对端既没调研过、也没认过这条交互。
#                  这一阶段禁止任何条目自动闭环（`ledger_entry_auto_closable` 恒 False），
#                  门禁也会拦下游确认（`blocked_by: ledger_provisional`）。
#   frozen      —— 全部绑定系统都确认过来源阶段，双侧信息齐备，可做终局判定 / 人工确认。
# 为什么必须有时序闸门：实测 C-1 的 `POST /pay/pos`、C-3 的 `POST /notify/yeshang` 在支付系统
# 里根本不存在——都是订单系统"替对端编"的，因为那一刻对端代码压根没被注入过上下文。
PHASE_PROVISIONAL = "provisional"
PHASE_FROZEN = "frozen"

_PHASE_LABEL = {PHASE_PROVISIONAL: "待定稿", PHASE_FROZEN: "已定稿"}

# 契约**准入**（admission）：这条条目凭什么算「契约」。与 status（待确认/争议/已确认）
# 正交——准入说的是「有没有资格进契约表」，status 说的是「确认进度」。
#   正式（进 entries，参与投影与门禁）：
#     bilateral    —— 双侧代码角色一致命中（调用方 Client/producer + 被调方 Controller/consumer）
#     designed     —— 正文声明「新增/待实现」，本轮才要建，代码里当然还没有
#     external     —— 对端是外部系统，无代码可核，只能人工确认
#     unverifiable —— 识别不出接口形态，核不了（沿用人工确认，不因此拒收）
#     accepted     —— 曾进候选池，被人工转正（人已背书）
#   候选（进 candidates，只留痕：不投影、不拦门禁、不能被确认）：
#     single       —— 只有一侧命中，或两侧同为一种角色
#     unreadable   —— 有绑定库不可查（未 clone / 索引失败），无法双侧核实
#     absent       —— 所有可查库都查不到（疑似杜撰）
# 为什么必须分开：单侧说法如果能当契约，它就会以 draft 身份卡住 plan/design 门禁，
# 逼用户在一个不具备判断力的时点裁决——实测的 C-1 `/pay/pos`、C-3 `/notify/yeshang`
# 就是这么产生的。候选池让这类线索「留痕但不冒充契约」。
ADMISSION_BILATERAL = "bilateral"
ADMISSION_DESIGNED = "designed"
ADMISSION_EXTERNAL = "external"
ADMISSION_UNVERIFIABLE = "unverifiable"
ADMISSION_ACCEPTED = "accepted"
ADMISSION_SINGLE = "single"
ADMISSION_UNREADABLE = "unreadable"
ADMISSION_ABSENT = "absent"

FORMAL_ADMISSIONS = frozenset({
    ADMISSION_BILATERAL, ADMISSION_DESIGNED, ADMISSION_EXTERNAL,
    ADMISSION_UNVERIFIABLE, ADMISSION_ACCEPTED,
})
CANDIDATE_ADMISSIONS = frozenset({
    ADMISSION_SINGLE, ADMISSION_UNREADABLE, ADMISSION_ABSENT,
})

_ADMISSION_LABEL = {
    ADMISSION_BILATERAL: "双侧代码命中",
    ADMISSION_DESIGNED: "新增（设计定义）",
    ADMISSION_EXTERNAL: "外部系统（无代码可核）",
    ADMISSION_UNVERIFIABLE: "接口形态不可识别",
    ADMISSION_ACCEPTED: "人工转正",
    ADMISSION_SINGLE: "单侧依据",
    ADMISSION_UNREADABLE: "有库不可查",
    ADMISSION_ABSENT: "代码中查不到",
}

_STATUS_LABEL = {STATUS_DRAFT: "待确认", STATUS_CONFLICT: "争议", STATUS_CONFIRMED: "已确认"}

_LABEL_STATUS = {v: k for k, v in _STATUS_LABEL.items()}

_TABLE_ID_RE = re.compile(r"^C-(?:\d+|[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)$")

_ENTRY_ID_IN_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9.])(C-(?:\d+|[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+))(?![A-Za-z0-9.])")

_ROW_VERSION_RE = re.compile(r"^v?(\d+)$", re.I)

_MERGE_SIM_THRESHOLD = 0.82

_INTERACTION_HEADING_RE = re.compile(
    r"交互|数据流|调用关系|接口清单|接口约定|接口契约|耦合|集成|联动|协作|同步接口|消息|mq",
    re.I)

_EXCLUDE_HEADING_RE = re.compile(
    r"待确认|已确认|风险|影响范围|参考借鉴|可行性|结论|建议|背景|目标|目录", re.I)

_STRICT_INTERACTION_HEADING_RE = re.compile(
    r"跨\s*\S{0,8}(代码库|系统|仓库|服务)"      # 跨代码库 / 跨系统 / 跨服务
    r"|系统间|代码库之间|仓库之间|服务之间"
    r"|多代码库|多系统|对端系统"
    r"|(交互|调用|接口|契约)\s*(清单|矩阵|契约|约定|关系)"  # 交互清单 / 接口契约 / 调用关系
    , re.I)

_IFACE_REST_VERB_PATH_RE = re.compile(
    # 路径字符集必须限定：原先用 `[^\s]*` 贪婪到下一个空白，而中文正文里
    # `POST /api/trade/sync（TradeSyncController.tradeInfoSync）` 括号紧贴路径、
    # 中间没有空格 → 括号注被吃进路径键（`trade/sync（tradesynccontroller…）`），
    # 拿去和代码里的 `@RequestMapping` 比对必然不相等，真实接口被整批判成「代码中查不到」。
    # 动词必须是**捕获组**：端点身份是 `(path, method)` 二元组，只取路径会让
    # `GET /pay/pos` 与 `POST /pay/pos` 变成同一个键（假阳 + 假阴同一根因）。
    r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+"
    r"(/[^\s（）()，。、；;,：:？?！!】\"'`]*)", re.I)

_IFACE_REST_PATH_RE = re.compile(
    r"(?<![\w.])/(?:[\w\-./{}:]|%[0-9A-Fa-f]{2}){3,}")

_IFACE_TOPIC_RE = re.compile(
    r"(?:topic|queue|exchange)\s*[:：=]\s*`?([\w\-.]{3,})`?", re.I)

_IFACE_RPC_METHOD_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]+\.[a-z][A-Za-z0-9_]+)\b")

# 传输对象不是端点宿主：`TPosPayRequest.pay()` 说的是「用这个请求类发起调用」，
# 不是「该类是一个 RPC 端点」。把它当接口身份，真实调用会被整批判成「代码中查不到」。
_NON_HOST_CLS_RE = re.compile(
    r"(?:Request|Req|Response|Resp|DTO|Dto|VO|Vo|BO|Entity|Param|Params|Payload|Body)$")

# 括号注里把文件名当方法名（`OrderPosSubmitCompleteNoticeHandler.java`）不是接口身份
_FILE_EXT_METH = frozenset({
    "java", "kt", "kts", "scala", "groovy", "py", "ts", "tsx", "js", "jsx",
    "go", "rs", "rb", "php", "cs", "xml", "yml", "yaml", "json", "sql", "md",
})

_IFACE_RPC_CLASS_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9_]*(?:Service|Client|Api|API|Provider|Consumer|Listener|"
    r"Facade|Remote|Stub|Proxy|RPC))\b")

_CATEGORY_RE = re.compile(r"^(同步|异步|共享|定时|消息|接口|调用|数据|交互|MQ|RPC|HTTP|HTTP 调用)", re.I)

_COL_KINDS: Tuple[Tuple[str, "re.Pattern"], ...] = (
    ("id", re.compile(r"^id$|条目|编号", re.I)),
    ("peer", re.compile(r"对端|目标系统|对方系统|接收方|调用方|被调用|方向", re.I)),
    ("interface", re.compile(r"接口|事件|api|端点|topic|消息|主题|调用|交互|方式", re.I)),
    ("detail", re.compile(r"契约|要点|字段|参数|载荷|payload|数据|说明|内容|时机|幂等|补偿", re.I)),
    ("version", re.compile(r"版本", re.I)),
    ("status", re.compile(r"状态", re.I)),
)

_FLOW_RE = re.compile(
    r"^\s*flow\s+([^\s=\[\]{}]+)\s*(?:\[([A-Za-z0-9_]+)\])?\s*=\s*(.+)$", re.I | re.M)

_ARROW_RE = re.compile(r"\s*(?:->|→)\s*")

_NODE_RE = re.compile(r"^\s*([^\s\[\]{},;]+?)\s*(?:\[([A-Za-z0-9_]+)\])?\s*$")

_LIST_ITEM_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+?)\s*$")

_DIR_CHAIN_ARROW_RE = re.compile(r"\s*(?:→|⇒|->|-->|==>)\s*")

_DIR_CHAIN_BACK_RE = re.compile(r"\s*(?:←|⇐|<-|<--)\s*")

_PSEUDO_NAME_MAX = 12          # 伪节点（外部三方等未绑定名）截断长度

_CONTRACT_REVISION_RE = re.compile(r"契约\s*修订")

_BRACKET_ENTRY_RE = re.compile(r"\[\s*(C-[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\s*\]", re.I)

_CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")

_PEER_SPLIT_RE = re.compile(r"[→⇒>-]+|[/／|｜、,，;；()（）\[\]【】]|\s+")

_DIRECTION_SEG_RE = re.compile(r"方向\s*[:：]\s*([^；;。|]+)")

_ARROW_FORWARD_RE = re.compile(r"([^\s→⇒]+?)\s*(?:→|⇒|->|-->|==>)\s*([^\s；;。|，,]+)")

_ARROW_BACKWARD_RE = re.compile(r"([^\s←⇐]+?)\s*(?:←|⇐|<-|<--)\s*([^\s；;。|，,]+)")

_CALLER_LABEL_RE = re.compile(
    r"(?:调用方|发起方|生产方|发送方|producer|caller)\s*[:：]?\s*([^\s；;。|，,]+)", re.I)

_CALLEE_LABEL_RE = re.compile(
    r"(?:被调方|被调用方|接收方|消费方|订阅方|consumer|callee)\s*[:：]?\s*([^\s；;。|，,]+)", re.I)

_SELF_ALIASES = {"本系统", "我方", "本地", "本服务", "本代码库", "本项目", "self"}

_EVIDENCE_SEG_RE = re.compile(r"(?:代码证据|代码依据|证据|依据|来源)\s*[:：]\s*([^；;。|]+)")

_CODE_PATH_RE = re.compile(
    r"[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql)\b")

_CODE_SYMBOL_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9_]*(?:Controller|FeignClient|Client|ServiceImpl|Service|Listener|Consumer|"
    r"Producer|Handler|Mapper|Repository|Scheduler|Job|Task|Request|Response|Req|Resp|DTO|Dto|"
    r"VO|Vo|Entity|Model|Message|Event|Enum)\b")

_REQUIRED_COLS = ("peer", "interface", "detail")

_PROJECTION_TAIL = (
    "以上契约已与对端系统对齐，直接采用，不得自行偏离。每条方向均按「调用方 → 被调方」声明，"
    "括号内是本系统角色：调用方负责发起调用（Feign / HTTP / MQ producer），被调方负责提供接口或消费消息"
    "（Controller / Listener），**不得反写方向或两边都实现**；契约字段须与代码里的 DTO / 请求体定义一致。"
    "若发现契约与代码现状冲突，不得静默绕开，须在待确认事项中新增『- [ ] 契约修订：[C-xx] <冲突说明>』"
)

_PROJECTION_HEADING_RE = re.compile(r"^#\s*跨系统交互契约台账（已确认")

_PROJECTION_TAIL_ANCHOR = "以上契约已与对端系统对齐，直接采用"

_HEADING_RE = re.compile(r"^#{1,6}\s")

_CHECKLIST_SECTION_RE = re.compile(r"待确认事项|已确认事项|已确认决策")

_LEDGER_LIST_ITEM_RE = re.compile(r"^\s*[-*]\s*(\[[ xX]\])?")

_LEGACY_ID_RE = re.compile(r"^C-(\d+)$")

def _split_top(s: str, ch: str) -> List[str]:
    """按顶层分隔符 `ch` 切分（忽略大括号内的 `ch`），用于拆分 `;` 或 `,`。"""
    out, depth, cur = [], 0, []
    for c in s:
        if c == "{":
            depth += 1
            cur.append(c)
        elif c == "}":
            depth -= 1
            cur.append(c)
        elif c == ch and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    if cur:
        out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]

def _strip_name_noise(name: str) -> str:
    """去掉名字里的 markdown / 反引号 / 括号注 / 标点（`支付系统（pay-core）` → `支付系统`）。

    额外剥离 markdown 加粗符 `**`：research 用 `**POS 提交订单**` 标注重点时，
    方向解析若把整段捕获进 caller/callee，会留下 `**` 脏字符（如 `** →`），故在此归一化。
    """
    s = re.sub(r"\*\*", "", name or "")
    s = re.sub(r"[`'\"“”‘’《》<>]", "", s)
    s = re.sub(r"[（(][^（()）]*[)）]", "", s)
    return s.strip(" ：:，,、。*")

def _name_segments(text: str) -> List[str]:
    return [s for s in (normalize_decision_text(x) for x in _PEER_SPLIT_RE.split(text or "")) if s]

def _split_row(line: str) -> List[str]:
    """`| a | b |` → ["a","b"]（保留空单元格，去掉首尾空段）。

    必须识别 `\\|` 转义：契约要点里出现 `|||`（争议双方描述的分隔符）这类竖线时，`_cell`
    会转义成 `\\|\\|\\|`，若这里仍按裸 `|` 切分，整行会错位成多列 → 版本 / 状态列读空，
    表现为「台账状态莫名其妙回到待确认」。切分后统一去转义还原原始文本。
    """
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in _CELL_SPLIT_RE.split(s)]

def _is_separator_row(cells: List[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells)

def _cell(v: Any) -> str:
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    return s.replace("|", "\\|") or "—"

def _clip(text: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit <= 0 or len(s) <= limit:
        return s
    return s[:limit].rstrip() + "…"

def _direction(entry: Dict[str, Any]) -> str:
    """方向表达式：`调用方 → 被调方`（来自契约声明）；未声明则显式标待标注，不伪造方向。"""
    caller = entry.get("caller") or ""
    callee = entry.get("callee") or ""
    if caller and callee:
        return f"{caller} → {callee}"
    peer = entry.get("peer") or "待标注"
    return f"{peer}（方向待标注）"

def render_entry_id(serial: int) -> str:
    return f"C-{int(serial)}"

def normalize_entry_id(entry_id: str) -> str:
    """把用户/文档里的条目引用归一化为规范 ID（路径编码或旧序号格式）。

    路径编码 ID（`C-<段>.<段>…`）直接原样返回（大写化以便与存储值比对）；
    旧的 `C-3` / `c3` / `3` 序号写法仍兼容，映射回 `C-3`。
    """
    s = str(entry_id or "").strip().upper()
    m = _TABLE_ID_RE.match(s)
    if m:
        return s
    m = re.fullmatch(r"C?[-_ ]?(\d+)", s)
    if m:
        return render_entry_id(m.group(1))
    return s

def _entry_sort_key(e: Dict[str, Any]) -> Tuple[str, str, str]:
    """流视图内各跳的排序键：先按流码，再按系统路由（点分字典序即链路深度序），最后按 ID。
    仅用于「业务流（宏观路径）」分组视图——链路跳序由 route 深度决定，语义比入账序号更准。"""
    e = e or {}
    return (e.get("flow_code") or "~", e.get("route") or "", str(e.get("id") or ""))

def _entry_serial_key(e: Dict[str, Any]) -> Tuple[int, str]:
    """主表排序键：按契约 ID 的自增序号 C-1, C-2, C-3…（**数字序**，非字典序——
    字典序会出现 C-1, C-10, C-2 的错序）。无法解析序号的 ID（异常/历史格式）排最后。"""
    i = str((e or {}).get("id") or "")
    m = re.match(r"^C-(\d+)", i)
    return (int(m.group(1)), "") if m else (10**9, i)

def _max_serial(entries: List[Dict[str, Any]]) -> int:  # 仅识别 C-<数字> 序号；路径 ID 返回 0
    return max((int(m.group(1)) for e in (entries or [])
                if (m := _LEGACY_ID_RE.match(str(e.get("id") or "")))), default=0)

def _similar(a: str, b: str, threshold: float = 0.85) -> bool:
    na, nb = normalize_decision_text(a), normalize_decision_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return SequenceMatcher(None, na, nb).ratio() >= threshold

def _contract_core(text: str) -> str:
    """剔除「证据：…」段与路径 / 类名 token，用于**契约语义**比较。

    两侧调研会给出各自视角的证据（调用方写 Feign Client、被调方写 Controller），
    这是正常差异，不代表契约不同；拿带路径的原文比相似度会把同一契约误判成争议。
    字段 / 方向 / 时机 / 幂等这些语义项仍原样保留参与比较。
    """
    s = _EVIDENCE_SEG_RE.sub("", text or "")
    s = _CODE_PATH_RE.sub("", s)
    s = _CODE_SYMBOL_RE.sub("", s)
    s = re.sub(r"[（(]\s*[)）]", "", s)
    return re.sub(r"[；;]{2,}", "；", s).strip(" ；;，,、")

def strip_direction_clause(text: str) -> str:
    """剥离「方向 / 调用方 / 被调方」子句，保留正文原文（不做归一化）。

    与 `contract_body_without_direction` 的区别：那个要用于等价比较，额外做了归一化；
    这里要用于**回写**（编辑契约时替换方向子句），因此必须保留原有排版与用词。
    """
    t = _DIRECTION_SEG_RE.sub("", text or "")
    t = _CALLER_LABEL_RE.sub("", t)
    t = _CALLEE_LABEL_RE.sub("", t)
    t = re.sub(r"^[；;。\s]+|[；;。\s]+$", "", t)
    t = re.sub(r"[；;]{2,}", "；", t)
    return t.strip()


def contract_body_without_direction(text: str) -> str:
    """剥离「方向 / 调用方 / 被调方」子句后的契约正文（归一化，用于等价比较）。

    用途：判定一次裁决是否**只补了方向元数据**、而没有改写契约声明（字段 / 时机 /
    幂等 / 补偿 / 证据）。历史已确认条目可能压根没有代码依据（旧提示词产物），
    给它补方向不该被证据门禁锁死；但一旦改动契约正文，仍必须补齐代码依据。

    与前端 InteractionLedgerPanel.stripDirectionClause 口径对齐：同时兼容
    `方向：A → B` 与 `调用方：A；被调方：B` 两种写法；再去掉首尾分隔符 / 句号，
    并用 normalize_decision_text 抹平全半角与空白差异。仅做结构净化，
    不参与任何持久化。
    """
    return normalize_decision_text(strip_direction_clause(text))


def entry_fingerprint(entry: Dict[str, Any]) -> str:
    """条目内容指纹：判定「刚删掉的这条契约是不是又原样回来了」。

    只覆盖契约实质——接口名 + 剥离方向子句后的正文。方向单独修订不应改变指纹，
    否则给历史条目补一次调用方向，墓碑就失效了。
    """
    iface = normalize_decision_text(str((entry or {}).get("iface") or ""))
    body = contract_body_without_direction(str((entry or {}).get("detail") or ""))
    return hashlib.sha1(f"{iface}|{body}".encode("utf-8")).hexdigest()[:16]


def binding_repo_name(binding: Dict[str, Any]) -> str:
    """绑定代码库的**仓库名**：`git_url` 末段（去 `.git`）→ `local_path` 末段 → 空串。

    为什么需要：契约里的系统名必须来自「需求绑定代码库的信息」，不能采信 research 原文。
    模型会随手写「支付平台」「支付中心」「Pay」，同一系统在台账里就有三个名字——归并认不出、
    对端判成悬空、投影进各系统文档时名字还各写一套。绑定信息里唯一稳定且跨系统一致的
    标识是仓库名（`t-payment` / `jy-base-oms`）。
    """
    url = (binding or {}).get("git_url") or ""
    if url:
        seg = re.split(r"[/\\:]", url.rstrip("/"))[-1].strip()
        if seg:
            return re.sub(r"\.git$", "", seg, flags=re.I)
    lp = ((binding or {}).get("local_path") or "").rstrip("/")
    if lp:
        seg = re.split(r"[/\\]", lp)[-1].strip()
        if seg and seg not in (".", ".."):
            return seg
    return ""


def binding_display_name(binding: Dict[str, Any]) -> str:
    """绑定的**展示名**：绑定 name 优先（人给的业务名最可读），为空才回退仓库名。

    口径（用户定）：名称一律取自绑定信息——有 name 用 name，name 空才用仓库名；
    **绝不用 research 原文**。仓库名始终作为别名参与匹配（见 `_match_binding_name`），
    因此模型写 `t-payment` 或写 `支付系统` 都会落到同一条绑定上。
    """
    b = binding or {}
    return (b.get("name") or "").strip() or binding_repo_name(b)


def binding_aliases(binding: Dict[str, Any]) -> List[str]:
    """一个绑定可被认出的全部名字（`name` / 仓库名 / 本地目录名），按可信度降序。"""
    b = binding or {}
    out: List[str] = []
    for cand in (b.get("name") or "", binding_repo_name(b)):
        c = (cand or "").strip()
        if c and c not in out:
            out.append(c)
    lp = (b.get("local_path") or "").rstrip("/")
    if lp:
        seg = re.split(r"[/\\]", lp)[-1].strip()
        if seg and seg not in out:
            out.append(seg)
    return out


def _name_core(raw: str) -> str:
    """系统名主干：去掉「系统 / 平台 / 中心 / 中台 / 服务 …」这类通用尾巴。

    用途：模型爱把同一个系统写成「支付系统」「支付平台」「支付中心」，字面既不相等也不
    互相包含，精确与包含两级都认不出——条目会被判成「未绑定系统」，进而造出 ext 伪节点、
    整条契约变悬空（真实需求里就是这样把对端名字写花的）。剥掉通用尾巴后三者主干都是
    「支付」，只要绑定里主干唯一就能落回同一系统。
    """
    s = normalize_decision_text(_strip_name_noise(raw))
    if not s:
        return ""
    for suf in ("业务系统", "系统", "平台", "中心", "中台", "服务", "模块",
                "组件", "应用", "子系统", "侧", "端"):
        if len(s) > len(suf) + 1 and s.endswith(suf):
            s = s[:-len(suf)]
            break
    return s


def _match_binding_name(name: str, bindings: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """系统名 → 绑定记录：归一化精确 → 唯一包含（容忍 `订单系统` / `订单系统服务` 这类前后缀差异）。

    参与匹配的不只是 `name`：仓库名（`t-payment`）与本地目录名也算别名——模型有时直接写
    仓库名，只认 name 会把它判成「未绑定系统」，进而造出一个 ext 伪节点、条目变悬空。
    精确命中按「name → 仓库名 → 目录名」的顺序逐个后缀试；模糊匹配仍只在 name 上做，
    避免 `pay` 这种仓库名把 `payment-service` 之类的绑定误配进来。
    """
    n = normalize_decision_text(_strip_name_noise(name))
    if not n:
        return None
    # 逐级别名精确匹配：先所有绑定的 name，再仓库名，再目录名（同一级内才算「谁先」
    for pick in (lambda b: b.get("name") or "",
                 binding_repo_name,
                 lambda b: re.split(r"[/\\]", (b.get("local_path") or "").rstrip("/"))[-1]):
        for b in bindings:
            if normalize_decision_text(_strip_name_noise(pick(b) or "")) == n:
                return b
    fuzzy = [b for b in bindings
             if n in normalize_decision_text(b.get("name") or "")
             or normalize_decision_text(b.get("name") or "") in n]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if fuzzy:
        return None
    # 主干匹配（`支付中心` → `支付系统`）：只在「主干唯一」时命中，
    # 两个绑定主干相同（如 `支付系统` / `支付平台`）时宁可判不出来，也不猜错。
    core = _name_core(name)
    if not core:
        return None
    same = [b for b in bindings if _name_core(b.get("name") or "") == core]
    return same[0] if len(same) == 1 else None
