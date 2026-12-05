"""交互条目解析：表格行 → entries（含接口/证据/ID）。"""

import logging
import re

from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
)
from ..stage_constants import (
    _PENDING_SECTION_RE,
    normalize_decision_text,
)

from .common import (
    LEDGER_TABLE_HEADER,
    binding_display_name,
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
from .endpoints import (
    _CALLEE_ROLES,
    _CALLER_ROLES,
    NEW_IFACE_HINT_RE,
    admit_iface,
    iface_verdict,
)
from .direction import (
    _chain_flow,
    _direction_chain_nodes,
    _prose_auto_flows,
    _resolve_chain_node,
    direction_complete,
    parse_declared_direction,
)
from .evidence import evidence_by_system, sides_covered
from .sanitize import (
    has_scope_marker,
    sanitize_contract_detail,
    sanitize_iface,
)
from .flow import (
    FlowDef,
    _classify_entry,
    _extract_iface,
    _is_category_only,
    parse_flow_declarations,
)

logger = logging.getLogger(__name__)


class ParsedEntries(list):
    """解析结果列表，附带前置关卡的剔除痕迹（普通 list 无法挂属性）。

    遍历 / 长度 / 索引与原生 list 完全一致；`skipped_fabricated` / `fabricated_ifaces`
    供 research 门禁在「全部条目被剔除」时给出准确提示，避免误报成「对端系统列没匹配」。
    """
    def __init__(self, *args, skipped_fabricated: int = 0,
                 fabricated_ifaces: Optional[List[str]] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.skipped_fabricated = skipped_fabricated
        self.fabricated_ifaces = fabricated_ifaces or []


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

def iface_flag(verdict: Any) -> Optional[bool]:
    """接口存在性三态：True（某处核到）/ False（可判库都没有）/ None（核不了）。

    唯一归一实现。`verify_iface` 给的是 `True / False / "absent" / "unknown"`，
    `verify_bilateral` 另给 `"bilateral" / "single"`——调用方各自 `is False` 判断，
    漏一种就静默当成「没问题」（真实事故：`"absent"` 被当成「没查」）。
      - `bilateral` / `single` → True：接口确实在某处代码里存在（单侧也算存在）；
      - `absent` → False：所有可判库都查不到，这是问题态；
      - `unknown` / `unreadable` / None → None：没查 ≠ 没有。
    """
    if verdict is True or verdict in ("present", "bilateral", "single"):
        return True
    if verdict is False or verdict == "absent":
        return False
    return None


def sides_from_bilateral(bilateral: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    """把 `verify_bilateral` 的结论折成「系统 id → 这一侧命中的代码角色」。

    只认两种能落地的结论，其余一律 `{}`（**「核不了」不是「不存在」**）：
      - `bilateral`：两个不同库分别以调用方 / 被调方角色命中 → 两侧都给出；
      - `single`：只有一侧命中（或两侧同为一种角色）→ 只给命中的那一侧；
      - `absent` / `unreadable` / `unknown` → `{}`。

    值写成 `role:client` 这类带前缀的串，是为了与 `evidence_sides` 里的文件路径共存而不
    互相污染：两者都是「这一侧有可核实代码事实」，只是来源不同（见 `contract_sides`）。
    """
    if not bilateral:
        return {}
    if (bilateral.get("verdict") or "") not in ("bilateral", "single"):
        return {}
    out: Dict[str, List[str]] = {}
    for sid, info in (bilateral.get("sides") or {}).items():
        if not sid:
            continue
        roles = [str(r) for r in ((info or {}).get("roles") or []) if r]
        out[sid] = [f"role:{r}" for r in roles] or ["role:?"]
    return out


def contract_sides(entry: Dict[str, Any],
                   bilateral: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    """契约两侧的可核实性——**唯一派生源**（自动确认 / 置信度 / 缺口文案都读它）。

    「这一侧到底有没有事实」由两个来源共同回答，取并集：
      - **代码角色**（`verify_bilateral`）：接口在这一侧以 client / controller 角色真实存在。
        出向模型下这是对侧的主要佐证——对端不申报，但它的 Controller 就在代码里；
      - **证据路径**（`evidence_sides`）：产出方正文引用的文件在这一侧真实存在。
        存量条目、以及「人工补写了对端路径」的情形仍按它判。

    两个都要留的原因：`verify_bilateral` 在仓库没有可判形态时给 `unknown`（调用方用
    RestTemplate 拼 URL、纯库仓、非 Java 栈都属正常），此时把已核实的证据路径一并丢掉，
    会把一批本来合规的契约打回单侧待确认——那是把「宁可不判」做成了「宁可误杀」。

    传 `bilateral`（本次算出的结论）时，它替换条目里解析期落下的 `code_sides`：读侧以当前
    代码事实为准，落库值降级为审计痕迹（与 `verdict.attach` 同一纪律）。
    """
    e = entry or {}
    if bilateral is not None:
        code = sides_from_bilateral(bilateral)
    elif "code_sides" in e:
        code = dict(e.get("code_sides") or {})
    else:
        code = {}
    sides: Dict[str, List[str]] = {sid: list(v) for sid, v in code.items() if sid and v}
    for sid, evs in (e.get("evidence_sides") or {}).items():
        if not sid or not evs:
            continue
        bucket = sides.setdefault(sid, [])
        for ev in evs or []:
            if ev not in bucket:
                bucket.append(ev)
    return sides


def _code_direction_of_sides(code_sides: Any) -> Optional[Tuple[str, str]]:
    """从 `code_sides` 推出「代码里谁调谁」；判不清时返回 None。

    只在**判得清**时下结论：恰好两个系统，且各自角色单纯（一侧只有 client / producer，
    另一侧只有 controller / consumer）。同名接口双向存在（ack 回调、双向同步）时同一侧会
    同时含两类角色，此时必须返回 None——否则会把一条真实双向契约判成「方向写反」。
    """
    if not isinstance(code_sides, dict) or len(code_sides) != 2:
        return None
    caller = callee = ""
    for sid, items in code_sides.items():
        roles = {str(x).split(":", 1)[-1] for x in (items or []) if x}
        roles.discard("")
        is_caller = bool(roles & _CALLER_ROLES)
        is_callee = bool(roles & _CALLEE_ROLES)
        if is_caller == is_callee:      # 都占（双向）或都不占（判不出）→ 不判
            return None
        if is_caller:
            caller = sid or ""
        else:
            callee = sid or ""
    if not (caller and callee) or caller == callee:
        return None
    return caller, callee


def code_direction_conflict(entry: Dict[str, Any]) -> Optional[str]:
    """代码里的调用方向与条目声明**恰好相反**时返回人读原因（否则 None）。

    方向写反比措辞差异更危险：下游照着反方向施工，会把调用方实现成服务端。两侧都申报时
    归并还能靠 `dir_conflict` 发现；出向模型下只有一方申报，只能靠代码角色判。

    只在「恰好相反」时出声；判不清（代码只判出一侧 / 同侧双角色）一律不判，交人工。
    """
    declared = (entry.get("caller_id") or "", entry.get("callee_id") or "")
    if not all(declared):
        return None
    code = _code_direction_of_sides(entry.get("code_sides"))
    if not code or code == declared:
        return None
    if code != (declared[1], declared[0]):
        return None
    cn = entry.get("caller") or "调用方"
    ce = entry.get("callee") or "被调方"
    return (f"代码里「{ce}」是调用方（Feign Client / producer 角色）、「{cn}」是被调方"
            f"（Controller / consumer 角色），与声明的方向「{cn} → {ce}」相反")


def contract_code_complete(entry: Dict[str, Any],
                           bilateral: Optional[Dict[str, Any]] = None) -> bool:
    """契约是否已被**双方系统的代码**佐证（跨系统契约自动确认的唯一硬条件）。

    判据是 `contract_sides` 覆盖方向两端（见该函数：代码角色 ∪ 证据路径）。因此：
      - 只有一侧有事实 → False（那只是「产出方自证」，不是双方共识）；
      - 两侧各有一条事实（对端 Controller 命中 / 对端路径真实存在）→ True；
      - 代码库没 clone 到本地（无法核实）→ False（宁可让人确认一次，也不放行无依据契约）。

    `bilateral` 传本次算出的结论时结果以它为准；接口在所有可判库里都**不存在**时直接
    False——那是「伪造」，与「核不了」必须分开。
    """
    caller = entry.get("caller_id") or ""
    callee = entry.get("callee_id") or ""
    if not (caller and callee):
        return False
    if bilateral is not None and (bilateral.get("verdict") or "") == "absent":
        return False
    return sides_covered(contract_sides(entry, bilateral), caller, callee)

def ledger_entry_auto_closable(entry: Dict[str, Any], provisional: bool = False) -> bool:
    """条目是否可由系统自动闭环（无需人工确认）。

    五项同时成立：方向两侧都落到绑定系统、双方代码都能佐证、**接口本身在代码中存在**、
    声明的方向与代码角色不矛盾（2026-11-20 P2 补）、正文没有遗留的「待对端确认」维度。
    任一不满足都必须走人工确认——跨系统契约的确认由两侧共同完成，不承认单侧自证。

    第三项（`iface_verified`）是 2026-11-16 补的：证据真 ≠ 接口真。实测 C-3 声明
    `POST /notify/yeshang`，证据 `AbstractNotifyHandler.java` 真实存在，但支付系统里
    根本没这个映射（那是按 channelId 分发的内部处理器）。只核证据会让这种契约自动闭环。

    第四项（`code_direction_conflict`）是 P2 补的：出向模型下只有一方申报，方向写反不会
    再被「两侧措辞不同」暴露，只能靠代码角色（谁有 Client / producer 谁是调用方）兜住。
    它是 `contract_code_complete` 的补充而非替代——两侧都佐证也可能把方向写反。

    `provisional=True`（台账尚未定稿：还有绑定系统没跑完 research）时**一律 False**。
    这是时序闸门，不是又一条证据判据：`evidence_sides` / `code_sides` 由仓库代码索引算出，
    它只能证明「这条事实在两边代码里都存在」，不能证明「对端调研过并认可这条交互」。
    对端还没被调研时让它自动闭环，等于承认一份从没被对端看过的契约。
    """
    if provisional:
        return False
    if entry.get("unverified"):
        return False
    if entry.get("iface_verified") is False:
        return False
    if code_direction_conflict(entry):
        return False
    return direction_complete(entry) and contract_code_complete(entry)

def manually_decided(entry: Dict[str, Any]) -> bool:
    """该条目的「已确认」是否有人工背书（确认 / 裁决 / 手工编辑任一痕迹）。

    用途两处，必须同一判据：
      - 重判：有人工背书的已确认条目不被机器推翻（人已经拍过板）；
      - 读回：区分「人工裁决确认」与「旧口径自动确认」——后者是待校准的历史数据，
        不能让它在 UI 上冒充人工成果。
    """
    return bool(entry.get("confirmation") or entry.get("resolved_by")
                or entry.get("edited_by"))

def contract_confidence(entry: Dict[str, Any], provisional: bool = False) -> str:
    """条目置信度（前端徽标 / 投影块用，由结构派生、不落库以免过期）。

    - `both_sides_code`：双方代码都佐证（系统自动确认）；
    - `adjudicated`：人工确认 / 裁决过（单侧依据也算数，因为人已背书）；
    - `single_side`：仅一侧有依据，待对端确认；
    - `conflict`：两侧说法或方向冲突，待裁决。

    注意 `single_side` 也覆盖「状态=已确认、但既没有双方代码、也没有人工背书」的**旧口径
    遗留条目**（旧规则只要产出方一侧有依据就自动确认）。它们不该显示成「人工裁决」——
    那会把「机器自证」冒充成「人拍过板」。这类条目由 `decorate_entry` 另标
    `rejudge_needed`，提示走一次存量重判。

    `provisional=True`（台账未定稿）时，除争议外一律回落 `single_side`：`both_sides_code`
    的含义是「两侧代码都能佐证」，但定稿前它并不等于「两侧都认可」——对端系统可能还没被
    调研过。此时把它显示成「双方共识」会让徽标与事实相反（正是 C-1 那种杜撰条目的观感）。
    """
    status = entry.get("status") or STATUS_DRAFT
    if status == STATUS_CONFLICT:
        return "conflict"
    if contract_code_complete(entry) and not provisional:
        return "both_sides_code"
    if status == STATUS_CONFIRMED and manually_decided(entry):
        return "adjudicated"
    return "single_side"

def is_external_system(system_id: str) -> bool:
    """是否外部系统伪节点（`ext:xxxx`）。

    外部系统（冶商平台、微信、银行渠道…）在本需求里没有代码库绑定，**永远不可能**有代码
    佐证。这类条目的「缺口」是「需人工确认外部接口」，不是「对侧漏了代码依据」——两种
    措辞对应两种动作，混用会让人去翻一个根本不存在的仓库。
    """
    return (system_id or "").startswith("ext:")

def iface_check_required(callee_id: str,
                         bound_ids: Optional[Set[str]] = None) -> bool:
    """接口**存在性**校验是否应强制（接口由被调方实现）。

    端点是实现方提供的：REST 是对方的 Controller，MQ 是对方的 consumer，RPC 是对方
    实现的接口。只有「实现方在本需求的绑定代码库里」时才可能核到映射；否则本侧能核到的
    只有调用代码（Feign 常量 / SDK / 泛化 invoke / 配置项），拿「本侧没有这个映射」判
    杜撰，等于要求调用方实现别人的端点。

    实测（2026-11-20，雅斯需求 C-1）：鲸品云是三方平台，被记为外部节点 `ext:9d66a6`，
    条目准入已是 `external`，但确认门禁仍拿本侧订单库去核
    `POST /openplatform/finance/verifyBill/unVerify/page`——本侧只有
    `JpyOpenPlatformClient.invoke` 这个泛化调用，于是被判「疑似杜撰」拦住。

    ⚠️ 判据只看**被调方**，不看准入通道：反向契约（外部系统调本系统）的准入同样是
    `external`，但它的接口由本系统实现，核不到就是真问题（`POST /notify/yeshang`
    那类虚构端点仍须拦）。拿 `admission == "external"` 一刀切会把这批全放过。

    `bound_ids` 给了就以「被调方在不在绑定清单」为准；没给（展示 / 缺口文案只拿到条目）
    就按 `ext:` 伪节点判断——外部对端在解析期已归一成 `ext:`。
    """
    cid = callee_id or ""
    if is_external_system(cid):
        return False
    if bound_ids is not None and cid:
        return cid in bound_ids
    return True


def iface_check_required_of(entry: Dict[str, Any],
                            bound_ids: Optional[Set[str]] = None) -> bool:
    """`iface_check_required` 的条目版本（读法统一，避免各处各拆字段）。"""
    return iface_check_required((entry or {}).get("callee_id") or "", bound_ids)


# 「接口/类/方法臆造」判据的唯一来源（2026-11-23 前置关卡）。
# 解析阶段先过这道关卡：确证杜撰的条目整条不纳入评估/台账，从源头杜绝假引用污染产出。
# 与 research.py 的 `fake_iface` 门禁、contract_missing 的「疑似杜撰」项必须同一口径——
# 因此三处都调本函数或复用 iface_verified，别各自手写 `is False`。
# 三态严格区分（唯一判据 verify_code_ref / endpoints.verify_iface）：
#   - False：可查库都查了、类/方法确证不存在 → 杜撰，剔除；
#   - True：核到 → 保留；
#   - None：库未 clone / 识别不出 / 实现方在库外 → 放行（宁可不判不可误杀）。
# 另两类豁免：声明为新增接口（代码里本就没有）、本就不要求存在性校验的外部对端。
def is_fabricated_ref(entry: Dict[str, Any],
                      bound_ids: Optional[Set[str]] = None) -> bool:
    """条目引用的类/方法是否被确证杜撰——`True` 才该从评估集合剔除。"""
    if (entry or {}).get("iface_verified") is not False:
        return False
    if not iface_check_required_of(entry, bound_ids):
        return False
    if NEW_IFACE_HINT_RE.search(entry.get("detail") or ""):
        return False
    return True


def contract_missing(entry: Dict[str, Any]) -> List[str]:
    """还差什么才能闭环（人话，供门禁提示与 UI 徽标）。"""
    out: List[str] = []
    if not direction_complete(entry):
        out.append("调用方向")
    # 接口本身不存在是**最先要看**的一条：路径都写错了，补双方证据没有意义。
    # 但只对「实现方在可核范围内」的条目成立：外部对端的端点本侧根本不可能核到，
    # 拿它报「疑似杜撰」会让人去改一个正确的 URL（见 `iface_check_required`）。
    if entry.get("iface_verified") is False and iface_check_required_of(entry):
        out.append("接口在代码中不存在（疑似杜撰，请改成真实的映射路径 / topic / 方法）")
    caller = entry.get("caller_id") or ""
    callee = entry.get("callee_id") or ""
    # 「这一侧有没有事实」必须与自动确认同一判据（`contract_sides`）：只读 `evidence_sides`
    # 的话，出向条目会一直挂着「对端侧代码依据」——而对端 Controller 其实早就核到了。
    sides = contract_sides(entry)
    for sid, fallback in ((caller, "调用方"), (callee, "被调方")):
        if not sid or (sides.get(sid) or []):
            continue
        name = (entry.get("caller") if sid == caller else entry.get("callee")) or fallback
        if is_external_system(sid):
            out.append(f"「{name}」为外部系统（无代码可核，需人工确认）")
        else:
            out.append(f"「{name}」侧代码依据")
    for dim in entry.get("unverified") or []:
        out.append(f"{dim}待对端确认")
    return out

def ledger_entry_needs_action(entry: Dict[str, Any]) -> bool:
    """条目是否仍需要人工处理（确认 / 裁决 / 补正）。

    判定只看**状态**：`status` 是唯一权威，写入点只有三处——归并时的自动确认、
    人工确认 / 裁决、以及存量重判。三者都走 `ledger_entry_auto_closable` 这一条判据，
    因此读侧不再另算一套（旧实现在这里又按「方向 + 证据」推导一次，导致「门禁放行但
    条目仍未确认」「UI 显示已确认但门禁在拦」这类自相矛盾）。
    """
    return (entry.get("status") or STATUS_DRAFT) != STATUS_CONFIRMED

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

# 契约子句：列表通路判「这一行是在声明契约，还是叙述业务流时顺带提到某个类」的依据。
# 只认契约要点里有明确语义的字段名，不认箭头——箭头在业务流说明里同样常见。
_CONTRACT_CLAUSE_RE = re.compile(
    r"(?:字段|入参|出参|请求参数|响应|方向|调用方|被调方|时机|幂等|补偿|证据|topic)\s*[:：]",
    re.I)


def _declares_contract(blob: str, iface: str, main: str, slack: int = 12) -> bool:
    """列表项是否在**声明一条契约**（而不是叙述业务流时顺带提到某个类）。

    两个通道任一成立即可：
      1) 含契约子句（`字段：` / `方向：` / `时机：` / `证据：` / `topic:` …）；
      2) 整条以接口标识开头——这一行本身就是接口声明（`- POST /api/pay/deduct`）。
         `slack` 容下 HTTP 动词前缀（`POST `）与反引号。

    反例（实测 2026-11-20，鲸品云渠道接入）：
    `- **鲸品云 → 订单系统（现状）**：鲸品云开放平台通过 HTTP 回调…订单系统通过
    `JpyOrderNoticeService` 接收并落库`
    这是业务流说明，类名只是被提及。旧判据把它当条目入账，research 门禁随即报
    「未写明可用的调用方向：JpyOrderNoticeService」——要求人给一句背景说明补方向。
    """
    if _CONTRACT_CLAUSE_RE.search(blob or ""):
        return True
    if not iface:
        return False
    head = re.sub(r"^[\s`*_>+\-]+", "", main or "")
    if not head:
        return False
    idx = head.find(iface)
    if idx >= 0:
        return idx <= slack
    n_head, n_iface = normalize_decision_text(head), normalize_decision_text(iface)
    if not n_iface:
        return False
    j = n_head.find(n_iface)
    return 0 <= j <= slack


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
    # 名称取绑定信息（name 优先、空则仓库名）——不用 research 原文，避免同一系统多个叫法
    source_name = binding_display_name(source) or "未命名系统"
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
    out = ParsedEntries()
    skipped_peer = 0
    skipped_fabricated = 0
    fabricated_ifaces: List[str] = []

    def _push(iface: str, detail: str, peer_binding: Optional[Dict[str, Any]],
              weight_text: str, peer_cell: str = "") -> None:
        nonlocal skipped_peer
        iface = sanitize_iface(re.sub(r"\s+", " ", (iface or "")).strip("` "))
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
        # 契约正文只留系统之间的事实：调研范围标注（「本次未调研该系统的代码」）摘掉，
        # 字段级不确定转记 `unverified`；否则「已确认」条目会挂着「未验证」（事故 C-3）。
        detail_text, _unverified = sanitize_contract_detail(detail)
        if not detail_text:
            detail_text = "（待补充：字段 / 方向 / 时机 / 幂等 / 补偿）"

        def _build_entry(dirn: Dict[str, str],
                         binding: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            pid = (binding or {}).get("id") or ""
            pname = binding_display_name(binding) if binding else ""
            if dirn["caller_id"] and dirn["callee_id"]:
                rel = ("outbound" if dirn["caller_id"] == source_id
                       else "inbound" if dirn["callee_id"] == source_id else "")
            else:
                rel = ""
            # 角色单一化：「对端」必须等于本系统之外的那一方，由方向两端派生，
            # 而不是与方向各自独立解析。历史数据里出现过对端列写成本系统自身，
            # 导致影响文案（peer）与待确认归属（callee）各说各话。
            other_id, other_name = pid, pname
            cid, ceid = dirn["caller_id"], dirn["callee_id"]
            if cid and ceid and source_id in (cid, ceid):
                if cid == source_id:
                    other_id, other_name = ceid, dirn["callee"]
                else:
                    other_id, other_name = cid, dirn["caller"]
            evidence = parse_code_evidence(detail_text)
            # 准入：这条凭什么算契约（正式 / 候选）。角色一致的双侧命中才算「双方都查到了」，
            # 单侧 / 有库不可查 / 双侧都查不到 → 候选池，见 common.ADMISSION_* 的说明。
            admit = admit_iface(iface, detail_text, bindings, peer_id=other_id)
            bila = admit.get("bilateral") or {}
            entry = {
                "id": "",
                "pair": sorted([s for s in (source_id, other_id) if s]),
                "iface": iface,
                "detail": detail_text,
                "details": {source_name: detail_text},
                "source": source_name,
                "source_id": source_id,
                "peer": other_name,
                "peer_id": other_id,
                "systems": [s for s in (source_id, other_id) if s],
                "caller": dirn["caller"],
                "caller_id": dirn["caller_id"],
                "callee": dirn["callee"],
                "callee_id": dirn["callee_id"],
                "direction": rel,
                "evidence": evidence,
                # 每条证据真实存在于哪个绑定库（调用方 / 被调方各一份）——自动确认的硬依据
                "evidence_sides": evidence_by_system(evidence, bindings),
                # 接口声明是否在代码里核到：True/False/None（None=查不了，例如库未 clone）。
                # 与 evidence 分开：证据是「文件存在」，这里是「端点/方法存在」。
                # 准入已扫过全库（`bilateral`）就直接复用它的结论，不重复扫；
                # 只有准入短路（外部对端 / 声明为新增接口）时没扫过，才单独核一次存在性。
                # 但**实现方落在绑定库之外**时（外部对端 / `admission=external`）一律 None：
                # 端点由被调方提供，本侧只有调用代码，核不到不能算杜撰（`iface_check_required`）。
                "iface_verified": (
                    None if not iface_check_required(
                        dirn["callee_id"], {(b.get("id") or "") for b in bindings})
                    else (iface_flag(bila.get("verdict")) if bila
                          else iface_verdict(iface, bindings))),
                # 准入通道（bilateral/single/unreadable/absent/designed/external/unverifiable）
                # 与理由：正式条目进 entries，候选进 candidates（见 mixin_sync 的分流）。
                "admission": admit.get("admission") or "unverifiable",
                "admission_reason": admit.get("admission_reason") or "",
                # 代码反推的方向（哪侧是 Feign Client / producer，哪侧是 Controller / consumer）。
                # 与正文声明的「方向：A → B」不一致时由 merge / 读侧标出——照着反方向施工
                # 会把调用方实现成服务端，比措辞差异更危险。
                "code_direction": ({
                    "caller": bila["caller"], "callee": bila["callee"],
                } if bila.get("caller") and bila.get("callee") else None),
                # 两侧各自命中的**代码角色**（`role:client` / `role:controller`…）。
                # 出向模型下对端不申报，这条就是「对侧也真实成立」的唯一佐证；
                # 读侧会按当前代码重算（`contract_sides`），这里存的是解析那一刻的事实。
                "code_sides": sides_from_bilateral(bila),
                # 双侧结论来自哪条证据链（"" = 代码索引 / "sdk" = 被调方发布的 SDK 声明）。
                # 只有 SDK 通道能解释「调用方源码里没有 URL、却确实是它在调」这类契约。
                "verify_via": bila.get("via") or "",
                "unverified": list(_unverified),
                # 原文写过调研范围标注（对端未调研）——正文已清洗掉，布尔痕迹留在这里，
                # 供 research 门禁区分「合规的对端待确认」与「凭空编造路径」。
                "peer_unresearched": has_scope_marker(detail),
                "status": STATUS_DRAFT,
                "version": 1,
            }
            # 前置关卡（2026-11-23）：接口引用的类/方法在可查代码库里确证不存在（杜撰）的，
            # 整条不纳入评估 / 台账——从源头杜绝假引用污染产出，而不是事后打回拖累整份研究。
            # 判据与 research 门禁 fake_iface 同源（is_fabricated_ref），三态只拦 False；
            # 库未 clone / 外部对端 / 新增接口声明一律放行（宁可不判不可误杀）。
            if is_fabricated_ref(entry, {(b.get("id") or "") for b in bindings}):
                nonlocal skipped_fabricated
                skipped_fabricated += 1
                fabricated_ifaces.append(iface)
                logger.warning(
                    f"[ledger] 丢弃臆造接口条目 {iface!r}（类/方法在绑定代码库核不到），"
                    f"codebase={source_id or '-'}")
                return None
            return entry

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
        # 列表通路只收「在声明契约」的条目：模型常在同一章里用列表写业务流说明，
        # 顺带提到某个类名。把那种句子当契约入账，门禁会要求人给背景说明补方向。
        if iface and not _is_category_only(main) and _declares_contract(blob, iface, main):
            _push(iface, blob, None, blob)
        i = j

    if skipped_peer:
        logger.warning(f"[ledger] {skipped_peer} 行「对端系统」无法与绑定的代码库名匹配，已跳过"
                       f"（codebase={source_id or '-'}）")
    if skipped_fabricated:
        logger.warning(f"[ledger] {skipped_fabricated} 条交互引用的类/方法在绑定代码库核不到"
                       f"（疑似杜撰），已在 parse 前置关卡整条剔除、不纳入评估与台账"
                       f"（codebase={source_id or '-'}）")
    out.skipped_fabricated = skipped_fabricated
    out.fabricated_ifaces = fabricated_ifaces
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
