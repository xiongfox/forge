"""台账渲染：表格 / 文档 / 流程图 / 待确认与已确认卡片。"""

import logging
import re

from datetime import datetime
from typing import (
    Any,
    Dict,
    List,
    Tuple,
)
from ..stage_config import (
    LEDGER_STAGE_ID,
    RESEARCH_STAGE_ID,
)
from ..stage_constants import _PENDING_SECTION_RE, is_checklist_heading

from .common import (
    LEDGER_TABLE_HEADER,
    LEDGER_TITLE,
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
    _ENTRY_ID_IN_TEXT_RE,
    _HEADING_RE,
    _LEDGER_LIST_ITEM_RE,
    _PROJECTION_HEADING_RE,
    _PROJECTION_TAIL,
    _PROJECTION_TAIL_ANCHOR,
    _STATUS_LABEL,
    _cell,
    _clip,
    _direction,
    _entry_sort_key,
    normalize_entry_id,
)
from .direction import (
    direction_complete,
    system_role,
)
from .entries import (
    contract_confidence,
    contract_missing,
    iface_check_required_of,
    ledger_entry_needs_action,
)
from .scope import SCOPE_OUT

logger = logging.getLogger(__name__)

def in_scope_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """需求范围内的条目（`scope != out`）——台账**文档**与整体状态只认这一批。

    为什么必须把 `out` 从文档里摘掉（2026-11-17，用户原话「忽略和删除某项契约时，
    在阶段的输出文档中也需要移除对应的部分，确保阶段文档能正确确认」）：
    阶段文档就是确认面——文档里每一条 `- [ ]` 都会被 `get_own_pending` 当成
    「本阶段自身的待确认事项」。被忽略的契约若还留在文档里，它会一直挂在那里：
    门禁早已按 `_ledger_entry_actionable` 放行（`out` 不拦门禁），阶段却永远确认不掉，
    形成「门禁过了、确认不了」的割裂；被删掉的条目同理（删了却还在文档里 = 幽灵项）。
    `out` 不是删除，所以条目仍留在库里、仍可一键纳回，只是不参与文档 / 门禁 / 投影。
    """
    return [e for e in (entries or []) if (e.get("scope") or "") != SCOPE_OUT]

def all_in_scope_confirmed(entries: List[Dict[str, Any]]) -> bool:
    """台账整体状态：**范围内的条目全部确认**才算定稿（忽略的不参与判定）。

    旧实现在各处直接 `all(条目已确认)`，把忽略掉的条目也算进分母：一条「离线 POS 同步」
    被忽略后，台账永远停在「待定稿」，而面板上已经看不到那条了——用户没有任何办法点掉它。
    全部条目都被忽略时视为已定稿（没有可确认项），但空台账仍为未定稿（须先归并）。
    """
    live = in_scope_entries(entries)
    if not live:
        return bool(entries)
    return all((e.get("status") or "") == STATUS_CONFIRMED for e in live)

def render_ledger_table(entries: List[Dict[str, Any]]) -> str:
    head = "| " + " | ".join(LEDGER_TABLE_HEADER) + " |"
    sep = "| " + " | ".join(["---"] * len(LEDGER_TABLE_HEADER)) + " |"
    rows = [head, sep]
    for e in entries:
        rows.append("| " + " | ".join([
            _cell(e.get("id")),
            _cell(_direction(e)),
            _cell(e.get("iface")),
            _cell(e.get("detail")),
            "v" + str(e.get("version") or 1),
            _cell(_STATUS_LABEL.get(e.get("status") or STATUS_DRAFT, "待确认")),
        ]) + " |")
    return "\n".join(rows)

def _pending_item_text(e: Dict[str, Any]) -> str:
    flag = "【争议】" if e.get("status") == STATUS_CONFLICT else ""
    return f"{e.get('id')} 接口契约{flag}：{_direction(e)} · {e.get('iface')}"

def _entry_block(e: Dict[str, Any], confirmed: bool) -> List[str]:
    """单条台账条目的清单块（主项 + 建议 / 影响 / 确认子行），格式与阶段产出一致。"""
    block = [f"- [{'x' if confirmed else ' '}] {_pending_item_text(e)}"]
    block.append(f"  - 建议：采用台账契约「{e.get('detail')}」；如需调整请在确认时填写正确契约")
    ev = e.get("evidence") or []
    if ev:
        block.append("  - 代码依据：" + "、".join(ev)
                     + "（字段须与 DTO / 请求体定义或校验逻辑一致，代码与描述冲突时以代码为准）")
    else:
        block.append("  - 代码依据：⚠️ 缺失——该条未给出接口定义 / DTO / 校验逻辑的位置，"
                     "须先核对两侧真实代码补全后再确认（禁止按推测字段确认）")
    if not direction_complete(e):
        block.append("  - 方向：⚠️ 待标注——须在契约要点写明 `方向：调用方 → 被调方`"
                     "（以接口定义所在侧 / MQ producer 与 consumer 为准）")
    # 「还差什么」只说事实，不写「未验证」：不确定的语义由结构字段承载，
    # 已确认条目因此不会再出现自相矛盾的「未验证」字样（事故 C-3）。
    _missing = [m for m in contract_missing(e) if m != "调用方向"]
    if _missing and not confirmed:
        block.append("  - 待补齐：" + "、".join(_missing)
                     + "（跨系统契约须**双方系统代码**都能佐证才自动闭环；"
                       "人工确认即视为对该缺口的裁决）")
    if e.get("peer"):
        block.append(f"  - 影响：对端系统「{e.get('peer')}」的 Plan / Design / Build 须按此契约实现；"
                     f"本条目确认后方可放行下游")
    else:
        block.append("  - 影响：对端系统未识别（待标注），请确认归属后再放行下游")
    if e.get("note"):
        block.append(f"  - 影响：{_clip(e.get('note'), 400)}")
    if confirmed and e.get("confirmation"):
        block.append(f"  - 确认：{e.get('confirmation')}")
    return block

def render_ledger_doc(entries: List[Dict[str, Any]], requirement_name: str = "",
                      revision: int = 0,
                      chains: List[Dict[str, Any]] = None) -> str:
    """渲染台账文档（需求链路 + 表格 + 业务流 + 待确认 / 已确认事项）。

    链路写在文档顶端是有意的：台账文档会被投影进各系统的下游报告，读者第一眼要知道
    「这次需求要打通哪条链路」，再去看逐条契约——否则一串 C-x 条目看不出实现路径。
    两个清单章节沿用阶段产出的既有格式，因此条目级确认可以**原样复用**
    `confirm_pending_item`（勾除 `- [ ]` → 迁入「## 已确认事项」）。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 文档只渲染需求范围内的条目（忽略 / 删除的都不该在这里出现，见 in_scope_entries）
    live = in_scope_entries(entries)
    ignored = [e for e in (entries or []) if (e.get("scope") or "") == SCOPE_OUT]
    pending = [e for e in live if ledger_entry_needs_action(e)]
    confirmed = [e for e in live if not ledger_entry_needs_action(e)]
    parts: List[str] = [
        f"# {LEDGER_TITLE}",
        "",
        "> 需求级共享产物（虚拟阶段 `interaction_ledger`，不归属任何单一系统）。",
        "> 由各系统 Research 阶段「跨代码库数据交互」章节自动归并入账；条目级确认后，相关系统方可继续下游。",
        "> 「对端系统」列形如 `来源系统 → 对端系统`；状态 ∈ 待确认 / 争议 / 已确认；"
        "> ID 为路径编码（`C-<流码>.<系统路由>.<接口码>`），前缀即上游依赖——在二元条目上直接看多元流向。",
    ]
    if requirement_name:
        parts.append(f"> 需求：{requirement_name}")
    chain_lines = [f"> 需求链路：{c.get('name')} = {' → '.join(c.get('nodes') or [])}"
                   for c in (chains or []) if (c.get("nodes") or [])]
    parts += chain_lines
    parts.append(f"> 最后归并：{now}（第 {revision} 次入账，共 {len(live)} 条）")
    if ignored:
        # 忽略不是删除：文档里不出现，但要说清「有多少条被忽略了」，否则用户会以为台账丢条目
        parts.append(
            f"> 已忽略 {len(ignored)} 条与本次需求无关的交互（"
            + "、".join(str(e.get("id") or "") for e in ignored)
            + "）：不参与本文档、门禁与投影，可在台账面板「不在需求链路上」纳回")
    parts += ["", render_ledger_table(live), ""]
    flow_view = render_flow_view(live)
    if flow_view:
        parts += flow_view
    parts.append("## 待确认事项")
    parts.append("")
    if pending:
        for e in pending:
            parts.extend(_entry_block(e, confirmed=False))
    else:
        parts.append("（无：全部条目已闭环）")
    parts.append("")
    parts.append("## 已确认事项")
    parts.append("")
    if confirmed:
        for e in confirmed:
            parts.extend(_entry_block(e, confirmed=True))
    else:
        parts.append("（暂无）")
    return "\n".join(parts).strip() + "\n"

def render_flow_view(entries: List[Dict[str, Any]]) -> List[str]:
    """台账文档里的「业务流（宏观路径）」章节：按流分组列出路径编码 ID，宏观流向一目了然。"""
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for e in entries:
        f = e.get("flow") or ""
        if not f:
            continue
        groups.setdefault((e.get("flow_code") or "", f), []).append(e)
    if not groups:
        return []
    lines: List[str] = ["## 业务流（宏观路径）", ""]
    for (code, name), es in sorted(groups.items()):
        lines.append(f"### {name}（{code}）")
        lines.append("")
        for e in sorted(es, key=_entry_sort_key):
            lines.append(f"- `{e.get('id')}` {_direction(e)} · {e.get('iface')}")
        lines.append("")
    return lines

def _ledger_peer_impact(e: Dict[str, Any]) -> str:
    """条目「影响」文案：对端系统须按此契约实现、确认后方可放行下游。"""
    peer = e.get("peer")
    if peer:
        return (f"对端系统「{peer}」的 Plan / Design / Build 须按此契约实现；"
                f"本条目确认后方可放行下游")
    return "对端系统未识别（待标注），请确认归属后再放行下游"

def ledger_pending_cards(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """待确认 / 争议条目 → 前端「待确认卡片」数据（**一条条目一张卡**）。

    以结构化 `entries` 为唯一事实源，不再从 markdown `confirmed_content` / `draft_content`
    反解 —— 否则一条实体条目块（主项 + 建议 / 代码依据 / 方向 / 影响 子行）会被拆成多张
    已确认卡片（见历史 bug：确认一条待确认事项后变成多条已确认事项）。

    `text` 取条目标题（= 渲染出的 `- [ ] C-1 接口契约：…` 主项文案），与文档行精确一致，
    因此前端「确认此项」回传的 text 能被 `confirm_pending_item` 精准定位到该条目。
    """
    out: List[Dict[str, Any]] = []
    for e in in_scope_entries(entries):
        if not ledger_entry_needs_action(e):
            continue
        out.append({
            "text": _pending_item_text(e),
            "suggestion": (e.get("detail") or "").strip(),
            "impact": _ledger_peer_impact(e),
            "needs_input": False,
            "input_hint": "",
            "confirmation": "",
            "decision": "",
        })
    return out

def ledger_confirmed_cards(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """已确认条目 → 前端「已确认卡片」数据（**一条条目一张卡**）。

    同上：以结构化 `entries` 为唯一事实源。已确认结论 `decision` 优先用用户填入的
    `confirmation`，未填则沿用契约 `detail`（即直接采纳台账契约）。
    """
    out: List[Dict[str, Any]] = []
    for e in in_scope_entries(entries):
        if ledger_entry_needs_action(e):
            continue
        out.append({
            "text": _pending_item_text(e),
            "decision": (e.get("confirmation") or e.get("detail") or "").strip(),
            "impact": _ledger_peer_impact(e),
            "suggestion": "",
            "needs_input": False,
            "input_hint": "",
            "confirmation": e.get("confirmation") or "",
        })
    return out

def _ledger_entry_actionable(entry: Dict[str, Any], bound_ids: set) -> bool:
    """条目是否为「本需求内可闭环」的跨系统契约：涉及的全部系统（来源 + 对端）都必须已绑定。

    对端系统未绑定（例如某系统 research 提到「调用订单系统查询余额」，但订单系统
    已不在绑定代码库列表中）→ 该契约无法在 forge 内闭环，不应投影进任何系统的报告，
    也不应拦截门禁（否则需求会被一条永远无法确认的悬空契约永久卡住）。
    以 `systems`（= 来源 id + 对端 id）为判定依据，比单看 `peer_id` 更稳——两个端点
    任一未绑定即视为悬空。`bound_ids` 为 None 时退化为「不过滤」（纯函数测试 / 不感知绑定）。

    另一个前提是**在需求范围内**：research 按「跨代码库数据交互」章节如实交出整章，
    其中可能夹着与本需求无关的既有交互（真实案例：冶商购物卡支付需求里混进「离线 POS
    订单同步」）。这类条目不投影、不拦门禁，折叠在「与需求无关」里等人确认——
    见 `ledger/scope.py`。
    """
    if (entry.get("scope") or "") == "out":
        return False
    syms = entry.get("systems") or []
    if not syms:
        return False
    if bound_ids is None:
        return True
    return all(s in bound_ids for s in syms)

def _is_checklist_line(line: str) -> bool:
    """标题行是否为确认类清单章节（待确认事项 / 已确认事项 / 已确认决策）。

    必须走 `is_checklist_heading`（剥括注 + 整名比对）：旧实现用
    `_CHECKLIST_SECTION_RE.search(line)` 直接匹配整行，`### 设计约束（来自已确认决策）`
    因括注里的「已确认决策」被当成清单章，清理台账时会误删其中的 `[C-x]` 列表项。
    """
    m = _PENDING_SECTION_RE.match(line)
    return bool(m and is_checklist_heading(m.group(2).strip()))


def purge_ledger_from_document(text: str) -> str:
    """从阶段文档里摘除「跨系统交互契约」投影块与台账衍生的待确认项。

    用于「清空台账」/「删除已确认条目」后与各系统文档联动：否则 stale 文档里仍残留
    已作废的契约 / `[C-xx]` 行，造成「台账已清、文档未清」的割裂。

    两段处理：
      1) 删除渲染出的投影块（见 `strip_ledger_projection`）；
      2) 在 `## 待确认事项` / `## 已确认事项` / 「已确认决策」章节内，删除仍引用 `[C-xx]`
         的列表项（台账衍生的待确认 / 已确认条目），其余章节不受影响。

    只删**单条**条目时不要用本函数（会把其它有效契约的投影一起清掉），改用
    `purge_ledger_entry_refs`。
    """
    if not text:
        return text
    p1 = strip_ledger_projection(text).split("\n")

    # Pass 2：章节内删除 `[C-xx]` 列表项
    p2: List[str] = []
    in_checklist = False
    for line in p1:
        if _HEADING_RE.match(line):
            in_checklist = _is_checklist_line(line)
            p2.append(line)
            continue
        if in_checklist and _LEDGER_LIST_ITEM_RE.match(line) and _ENTRY_ID_IN_TEXT_RE.search(line):
            continue
        p2.append(line)

    out = "\n".join(p2).strip("\n")
    out = re.sub(r"\n{3,}", "\n\n", out)
    return (out + "\n") if out else ""


def strip_ledger_projection(text: str) -> str:
    """只摘除文档里已渲染的台账投影块，清单章节原样保留。

    投影块由提示词注入后被模型抄进产出，内容不可信（可能与台账当前状态不一致）；
    契约一旦变更，就必须整块摘除后靠重跑重新注入——就地改写不可靠。
    """
    if not text:
        return text
    out: List[str] = []
    in_block = False
    for line in text.split("\n"):
        if in_block:
            if _PROJECTION_TAIL_ANCHOR in line:
                in_block = False
                continue
            if _HEADING_RE.match(line):
                in_block = False
                out.append(line)
                continue
            continue
        if _PROJECTION_HEADING_RE.match(line):
            in_block = True
            continue
        out.append(line)
    return "\n".join(out)

def purge_ledger_entry_refs(text: str, entry_ids) -> str:
    """从阶段文档的勾选清单里摘除**指定**台账条目的引用项（删除 / 编辑单条时用）。

    与 `purge_ledger_from_document` 的分工：
      - 那个用于「台账整体清空」——无差别摘除投影块 + 所有 `[C-xx]` 行；
      - 这个是「只删掉一条错误契约」——只摘引用该 ID 的列表项，其它条目引用原样保留。

    为什么必须精确：下游 Plan / Design / Build 发现契约与代码冲突时会写
    `- [ ] 契约修订：[C-5] …`。若这条契约随后被删（本就是错的），该项就成了指向不存在
    条目的僵尸：`get_own_pending` 会一直把它当未确认项 → 阶段永远确认不掉，而
    `check_ledger_gate` 早已放行，形成「门禁过了但确认不了」的割裂。

    同时按**整块**删除（主项 + 其缩进子行「建议 / 代码依据 / 影响」），避免留下孤儿
    子行被下游解析成新的待确认项。
    """
    ids = {normalize_entry_id(i) for i in (entry_ids or []) if i}
    if not text or not ids:
        return text
    lines = text.split("\n")
    out: List[str] = []
    in_checklist = False
    skip_indent = None          # 正在跳过被删项的块（记主项缩进）
    changed = False
    for line in lines:
        if _HEADING_RE.match(line):
            in_checklist = _is_checklist_line(line)
            skip_indent = None
            out.append(line)
            continue
        if not in_checklist:
            out.append(line)
            continue
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if skip_indent is not None:
            # 块内子行（缩进更深）→ 一并丢弃；空行不额外消耗（交给下面保留）
            if stripped and indent > skip_indent:
                changed = True
                continue
            skip_indent = None
        if stripped and _LEDGER_LIST_ITEM_RE.match(line):
            hit = {normalize_entry_id(m) for m in _ENTRY_ID_IN_TEXT_RE.findall(line)} & ids
            if hit:
                skip_indent = indent
                changed = True
                continue
        out.append(line)
    if not changed:
        return text
    res = "\n".join(out)
    res = re.sub(r"\n{3,}", "\n\n", res)
    return res if res.endswith("\n") else res + "\n"


def _ledger_downstream_stages(self) -> List[str]:
    """消费台账投影的下游阶段（research 不消费、台账本身除外）。"""
    return [s["id"] for s in (getattr(self, "stage_order", []) or [])
            if s.get("id") not in (RESEARCH_STAGE_ID, LEDGER_STAGE_ID)]

def render_ledger_projection(entries: List[Dict[str, Any]], codebase_id: str = None,
                             stage_id: str = "", bound_ids: set = None) -> str:
    """渲染 `{interaction_ledger}` 投影块（注入 Plan / Design / Build 提示词）。

    只投影**本系统相关且已确认且对端已绑定**的条目（未闭环条目由门禁拦截，不应流到下游
    当既成事实；对端未绑定的悬空契约则既不投影也不拦门禁）；detail 在 research / plan 阶段
    截断到 120 字符（省 token），design / build 给全文（要照此施工）。无条目 → 返回空串，
    且**不输出任何残留标题**（调用方模板里只放占位符）。
    """
    if not entries or not codebase_id:
        return ""
    involved = [e for e in entries
                if codebase_id in (e.get("systems") or [])
                and (e.get("status") or "") == STATUS_CONFIRMED
                and _ledger_entry_actionable(e, bound_ids)]
    if not involved:
        return ""
    truncate = stage_id in (RESEARCH_STAGE_ID, "plan")
    lines = [
        "# 跨系统交互契约台账（已确认，跨系统唯一事实源，直接采用）",
        "",
    ]
    for e in involved:
        detail = _clip(e.get("detail"), 120) if truncate else (e.get("detail") or "")
        role = system_role(e, codebase_id)
        arrow = _direction(e)
        role_note = f"；{role}" if role else ""
        # 事实强度随投影一起下发：下游据此判断这条契约是「双方代码都佐证」还是
        # 「人工裁决接受了对端未验证的缺口」，施工时对后者的字段留一份警觉。
        strength = {"both_sides_code": "双侧代码佐证",
                    "adjudicated": "人工裁决"}.get(contract_confidence(e), "")
        # 接口本身在代码里核不到（人工裁决接受的风险项）：必须随投影一起下发，
        # 否则下游会照着不存在的端点施工——比没有契约更危险。
        # 外部对端（三方平台 / 未绑定系统）的端点本侧核不到是正常的，不标这条。
        if e.get("iface_verified") is False and iface_check_required_of(e):
            strength = (strength + "，但接口未在代码中核实") if strength else "接口未在代码中核实"
        tail = f"（{strength}）" if strength else ""
        lines.append(f"- **[{e.get('id')}]** {e.get('iface')} — 方向：{arrow}"
                     f"{role_note} — {detail}{tail}")
    lines += ["", _PROJECTION_TAIL]
    return "\n".join(lines) + "\n"
