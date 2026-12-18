"""台账判定：全台账唯一的读模型。

为什么要有这个模块（2026-11-17 重构）

此前每条契约的结论由七处独立判据分别产出——`admission` / `confidence` / `missing` /
`dangling` / `needs_action` / `blocking` / `provisional`，前端逐一渲染成徽标。它们彼此
不知道对方，于是同一条事实能同时显示「已确认」与「单侧待确认」；更糟的是其中三个字段
走「落库时写 + 读侧发现缺失才补算」，**存量值永远不会被重算**：真实需求 `f50f55f4` 的
C-1 接口是一句中文（根本没有可识别的请求路径），库里却长期存着 `iface_verified=False`，
界面因此长期显示「疑似杜撰」——这是系统的判断力问题，却被记在契约头上。

本模块只做一件事：**给定条目 + 当前代码事实，算出一个结论**。

  - 不落库：结论是函数不是状态，读一次算一次，代码一变结论立刻跟着变；
  - 不叠加：三态（confirmed / pending / problem）+ 一句原因 + 一句动作，没有第二套并行判据；
  - 不猜：接口形态识别不出 → `verified=None`（无从核实），绝不等于「杜撰」。

`provisional`（台账未定稿）**不参与条目判定**：它是门禁的时序原因（还有系统没调研完），
不是「这条契约不可信」。把它压进条目结论，正是「两侧代码都真实存在却显示单侧待确认」
的由来。门禁侧的措辞见 `mixin_gate.check_ledger_gate`。
"""

import logging

from typing import Any, Dict, List, Optional, Set

from .common import STATUS_CONFIRMED, STATUS_CONFLICT, binding_display_name
from .contract import entry_contract
from .direction import direction_complete
from .endpoints import verify_bilateral
from ..repo_state import unreliable_bindings
from .entries import (
    code_direction_conflict,
    contract_sides,
    iface_check_required,
    iface_flag,
    is_external_system,
    manually_decided,
    parse_code_evidence,
)
from .evidence import evidence_by_system
from .flow import iface_identity

logger = logging.getLogger(__name__)

STATE_CONFIRMED = "confirmed"
STATE_PENDING = "pending"
STATE_PROBLEM = "problem"

STATE_LABEL = {
    STATE_CONFIRMED: "已确认",
    STATE_PENDING: "待确认",
    STATE_PROBLEM: "有问题",
}

# 动作文案：三态各自**只有一个**默认动作。多按钮是上一版不可用的主因——
# 六颗按钮把「确认」这件事拆成了「补正 / 裁决 / 编辑 / 合并 / 删除 / 校准」，
# 用户每次都要先判断自己处在哪一种情形。
ACTION_CONFIRM = "核对无误后点「确认」"
ACTION_FIX = "点「修订」改成代码里真实的接口"
ACTION_RESOLVE = "点「修订」选定一条统一说法"
ACTION_NAME_PEER = "点「修订」写明对端是哪个系统"
ACTION_FIX_DIRECTION = "点「修订」把调用方向改成代码里的事实（谁有 Client / producer 谁是调用方）"
ACTION_SYNC_BRANCH = "先把本地仓库切到绑定分支（或把绑定的分支改成实际检出的），再核验"

# 泛指词不是系统名：`方向：订单系统 → 对端` 只说明「有个对端」，没说明是谁。
# 这类条目会被当成「外部系统」处理（无代码可核 → 永远待确认），真实情况是调研没写清。
_GENERIC_PEER = frozenset({
    "对端", "对方", "外部", "外部系统", "第三方", "三方", "其他", "其它", "未知",
    "待定", "上游", "下游", "客户", "用户", "系统", "平台", "??", "?", "-",
})


def _norm_verdict(value: Any) -> Optional[bool]:
    """接口存在性三态归一的本地别名（实现唯一落在 `entries.iface_flag`）。

    历史原因保留这个私有名：本模块与外部测试都曾直接按它判 True/False/None。
    """
    return iface_flag(value)


def _iface_note(kind: str, key: str, verified: Optional[bool]) -> str:
    """接口核验的一句话说明；`None`（无从核实）时说明为什么，避免被读成「有问题」。"""
    if verified is True:
        return f"接口在代码中核到（{kind}:{key}）"
    if verified is False:
        return f"接口在绑定代码库中都查不到（{kind}:{key}）"
    if not kind or not key:
        return "接口形态识别不出（不是路径 / topic / 类.方法），无法用代码核实"
    return "有代码库不可查，无法核实接口是否存在"


def _side_gap(entry: Dict[str, Any], sides: Dict[str, List[str]],
              names: Dict[str, str]) -> Optional[str]:
    """两侧里**缺代码依据**且不是外部系统的那一侧（返回人话），没有则 None。

    外部系统（`ext:`）永远没有代码可核，缺依据属正常，不能当缺口报——否则每条涉及
    三方渠道的契约都挂一条「缺代码依据」，用户只能学会无视所有提示。
    """
    for sid, fallback in ((entry.get("caller_id") or "", "调用方"),
                          (entry.get("callee_id") or "", "被调方")):
        if not sid or sides.get(sid) or is_external_system(sid):
            continue
        return names.get(sid) or fallback
    return None


def evaluate(entry: Dict[str, Any],
             bindings: Optional[List[Dict[str, Any]]] = None,
             bound_ids: Optional[Set[str]] = None,
             contract: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """算一条契约的结论（纯函数，不改入参、不落库）。

    判定顺序即优先级，先命中先返回：
      1. 争议 → problem（两侧说法冲突，必须人来裁决）；
      2. 接口在代码中查不到 → problem（下游照不存在的端点施工，比没契约更危险）；
      3. 代码角色与声明方向相反 → problem（照着反方向施工会把调用方实现成服务端）；
      4. 规则表判 `breaking` 的说法冲突 → problem（如两侧 HTTP 动词不同，运行必 405）；
      5. 已确认 → confirmed；
      6. 其余 → pending，原因取「最先要补的那一项」。

    `contract`：调用方已算好的 `entry_contract` 结果（`decorate_entry` 会传，避免重算）；
    不传时本函数自己算一次。severity → 结论的映射**只在这里**：`warn` 不改结论，
    `unclassified` 只展示——不要在 `research.py` / `confirm` 各写一套。
    """
    e = entry or {}
    bindings = list(bindings or [])
    detail = e.get("detail") or ""
    iface = e.get("iface") or ""
    # 契约说法比对（规则表 + 同义表）：调用方已算过就复用，避免台账一页几十条重复解析。
    contract = contract if contract is not None else entry_contract(e)
    breaking = [f for f in (contract.get("findings") or [])
                if (f.get("severity") or "") == "breaking"]

    names = {(b.get("id") or ""): binding_display_name(b) for b in bindings if b.get("id")}
    caller_id = e.get("caller_id") or ""
    callee_id = e.get("callee_id") or ""
    caller = e.get("caller") or names.get(caller_id) or ""
    callee = e.get("callee") or names.get(callee_id) or ""

    involved = [s for s in (e.get("systems") or []) if s]
    if bound_ids is None:
        bound_ids = {b.get("id") for b in bindings if (b.get("id") or "")}
    dangling = bool(involved) and any(s not in (bound_ids or set()) for s in involved)

    kind, key = iface_identity(iface)
    # 一次 `verify_bilateral` 喂三处：接口是否存在（verified）、两侧是否「各就各位」
    # （sides）、代码里的调用方向（`code_sides` → 方向写反判据）。此前这里分别调
    # `iface_verdict`（全库扫一遍）与 `evidence_by_system`（逐库建/查索引），台账一页
    # 几十条就是几十次路径遍历；两者的索引都有缓存，但一次调用够用就不该调两次。
    bilateral: Optional[Dict[str, Any]] = None
    verified: Optional[bool] = None
    # 接口实现方在绑定代码库之外（三方平台 / 未绑定系统）→ 不做存在性核验：端点由对方
    # 提供，本侧只有调用代码（Feign 常量 / SDK / 泛化 invoke），核不到不算杜撰。整次全库扫
    # 一并跳过（台账一页几十条就是几十次路径遍历，而外部条目本来就没有可核的一侧）。
    if (kind and key and bindings
            and iface_check_required(callee_id, bound_ids)):
        bilateral = verify_bilateral(iface, bindings)
        verified = _norm_verdict((bilateral or {}).get("verdict"))
    # 「这一侧有没有事实」与自动确认同源（`contract_sides`）。传了本次的 bilateral 就以
    # 当前代码事实为准；没有册（未传 bindings / 接口形态识别不出）时回落到条目里已落的事实，
    # 而不是把「没算」显示成「两侧都缺证据」。
    sides = contract_sides(e, bilateral)
    if bindings and not e.get("evidence_sides"):
        # 旧口径入库的条目没落 `evidence_sides`：按当前代码把正文里的路径补算一次。
        # 只在它确实为空时才走——正常条目（解析期已落 code_sides / evidence_sides）不付这笔开销。
        evidence = list(e.get("evidence") or []) or parse_code_evidence(detail)
        if evidence:
            for sid, paths in evidence_by_system(evidence, bindings).items():
                bucket = sides.setdefault(sid, [])
                for p in paths:
                    if p not in bucket:
                        bucket.append(p)

    # 展示口径要说明**真实原因**：外部对端的接口不是「库不可查」，而是「实现方在绑定库
    # 之外，本侧根本没有可核的那一侧」。两者混用会让人去 clone 一个不该存在的仓库。
    if not iface_check_required(callee_id, bound_ids):
        note = (f"接口由「{callee or '对端'}」提供（外部系统 / 未绑定代码库），"
                "本侧只有调用代码，不做存在性核验")
    elif verified is True and (bilateral or {}).get("verdict") == "bilateral":
        note = ("接口在两侧代码中各就各位：一侧是调用点（Feign Client / producer），"
                "另一侧是提供方（Controller / consumer）")
    else:
        note = _iface_note(kind, key, verified)

    # 「代码读得到、但读的不是该读的那份」——分支不一致 / 分支不存在 / HEAD 游离。
    # 这是最危险的一类失真：不报错、没痕迹，结论看起来跟真的一样（真实案例：绑的是
    # yas-master_yeshang，工作区停在 yas-master_jpy，两分支互差 10 / 29 个提交）。
    stale = unreliable_bindings(bindings) if bindings else []
    who = "、".join(
        f"{s['name']}（检出 {s['local_branch'] or '游离 HEAD'} ≠ 绑定 {s['bound_branch'] or '未指定'}）"
        for s in stale)
    if stale and verified is not None:
        note = f"{note}；但 {who}：这次核验读的不是绑定分支的代码"

    status = e.get("status") or "draft"
    state, reason, action = STATE_PENDING, "", ACTION_CONFIRM

    gap = _side_gap(e, sides, names)
    # 「哪一侧是外部」必须按方向里真实写的那一侧判断，不能拿 callee 当默认对端：
    # 反向契约（外部 → 本系统）里被调方是本系统，外部在 caller 侧。
    ext_sides = [n for sid, n in ((caller_id, caller), (callee_id, callee))
                 if sid and is_external_system(sid) and n]
    if not ext_sides and is_external_system(e.get("peer_id") or ""):
        ext_sides = [e.get("peer") or "对端"]
    # 泛指对端（「对端」「外部」）不是系统名：写成外部系统会让人以为「本来就核不了」，
    # 实际是方向没写清——这是两回事，动作也不同（前者确认口径，后者补名字）。
    generic = [n for n in ext_sides if (n or "").strip() in _GENERIC_PEER]
    external_peer = bool(ext_sides) and not generic
    # 代码里的调用方向与声明相反（出向模型下唯一的兜底判据，见 `entries.code_direction_conflict`）。
    # 只在这一条上出声：拿不准就不判，不把真实双向契约（ack 回调）冤枉成写反。
    code_dir_conflict = code_direction_conflict(e)

    if status == STATUS_CONFLICT:
        state, reason, action = STATE_PROBLEM, "两侧系统对同一交互的说法不一致，须选定一条", ACTION_RESOLVE
    elif verified is False and stale:
        # 「查不到」不成立：核验读的是另一条分支。把它判成契约写错，等于拿错代码给人定罪。
        state, reason, action = STATE_PENDING, (
            f"接口在当前检出的代码里没核到，但 {who}——不能据此判定契约写错"), ACTION_SYNC_BRANCH
    elif verified is False:
        state, reason = STATE_PROBLEM, (
            f"接口「{iface}」在绑定代码库中都查不到：路径 / 方法名可能写错，或该端点尚未实现")
        action = ACTION_FIX
    elif code_dir_conflict:
        state, reason, action = STATE_PROBLEM, code_dir_conflict, ACTION_FIX_DIRECTION
    elif breaking:
        # 规则表判 breaking 的说法冲突（severity 由配置派生，不按阶段 / 规则名硬编码）：
        # 两侧 HTTP 动词不同、正文字段与代码事实互斥之类，照着施工必然联调失败。
        first = breaking[0]
        state, reason = STATE_PROBLEM, first.get("message") or "两侧契约说法存在硬冲突"
        action = first.get("fix") or ACTION_FIX
    elif status == STATUS_CONFIRMED:
        state = STATE_CONFIRMED
        if manually_decided(e):
            reason = "人工确认，已作为下游唯一事实源"
        elif verified is True:
            reason = "接口在代码中核到，下游按此实现"
        else:
            reason = "已确认（系统按单侧依据自动确认，未经人工）"
        action = ""
    elif not direction_complete(e):
        reason = "方向未标注：不知道谁调谁，下游无法判断自己该实现还是该调用"
        action = "点「修订」标注「调用方 → 被调方」"
    elif generic:
        # 方向写的是泛指词：这比「缺证据」更靠前——对端是谁都不知道，补证据无从谈起
        reason = f"方向里写的是「{generic[0]}」，不是具体系统名——无法判断对端是谁"
        action = ACTION_NAME_PEER
    elif gap:
        reason = f"「{gap}」侧没有可核实的代码依据"
        action = "点「修订」补上出处，或确认接受对端未验证"
    elif external_peer:
        reason = f"「{'、'.join(ext_sides)}」是外部系统（无代码可核），只能按文档确认"
    else:
        unverified = [d for d in (e.get("unverified") or []) if d]
        reason = ("以下维度待对端确认：" + "、".join(unverified)) if unverified else "契约要素齐备，待人工确认"

    return {
        "state": state,
        "label": STATE_LABEL[state],
        "reason": reason,
        "action": action,
        "iface": {"kind": kind, "key": key, "verified": verified, "note": note},
        "sides": {sid: {"name": names.get(sid) or sid, "code": True} for sid in sides},
        "caller": {"id": caller_id, "name": caller},
        "callee": {"id": callee_id, "name": callee},
        "dangling": dangling,
        # 代码核验的可信度：非空说明有条绑定的本地检出与绑定不一致，
        # 「核到 / 没核到」都只能当参考（前端据此在结论旁提示，而不是换一套结论）
        "stale_bindings": stale,
        # 规则表 findings（breaking / warn / unclassified）随结论下发：
        # 前端只渲染，不另起一套判断；`unclassified` 是诚实的盲区刻度。
        "findings": contract.get("findings") or [],
        "finding_counts": contract.get("severity") or {},
        "confirmed_by": ("human" if (status == STATUS_CONFIRMED and manually_decided(e))
                         else "code" if status == STATUS_CONFIRMED else ""),
    }


def attach(entry: Dict[str, Any],
           bindings: Optional[List[Dict[str, Any]]] = None,
           bound_ids: Optional[Set[str]] = None,
           contract: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """给条目挂上结论，并**用当前事实覆盖**落库的历史判据字段。

    覆盖是这一步的关键：`iface_verified` / `evidence_sides` 存的是写库那一刻的代码事实，
    之后代码变了、条目改了、接口被删了，库里那份都不会变。读侧一律以本次计算为准，
    历史值降级为「审计痕迹」而不是结论。
    """
    out = dict(entry or {})
    v = evaluate(out, bindings, bound_ids, contract=contract)
    out["verdict"] = v
    out["state"] = v["state"]
    out["needs_action"] = v["state"] != STATE_CONFIRMED
    # 与需求无关的条目不拦门禁：它不是「没确认」，而是「本次不做」（见 ledger/scope.py）
    out["blocking"] = bool(out["needs_action"] and not v["dangling"]
                           and (out.get("scope") or "") != "out")
    out["dangling"] = v["dangling"]
    # 兼容旧消费方（投影 `render.py` / 门禁文案 `contract_missing`）：填当前算出的值，
    # 不再读库里的旧值。`evidence_sides` 只被当作「这一侧有没有可核实路径」的布尔用。
    out["iface_verified"] = v["iface"]["verified"]
    out["evidence_sides"] = {sid: ["code"] for sid in v["sides"]}
    return out


def summarize(entries: List[Dict[str, Any]]) -> Dict[str, int]:
    """三态计数（前端概览与门禁用同一口径）。"""
    out = {STATE_CONFIRMED: 0, STATE_PENDING: 0, STATE_PROBLEM: 0}
    for e in entries or []:
        s = (e.get("verdict") or {}).get("state") or e.get("state") or STATE_PENDING
        out[s] = out.get(s, 0) + 1
    return out
