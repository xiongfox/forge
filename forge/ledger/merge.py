"""条目归并：三级匹配（字面 / 归一化 / 近邻）。"""

import hashlib
import logging

from datetime import datetime
from difflib import SequenceMatcher
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Tuple,
)
from ..stage_constants import normalize_decision_text

from .common import (
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
    _contract_core,
    _direction,
    _entry_serial_key,
    _max_serial,
    _similar,
    contract_body_without_direction,
    entry_fingerprint,
    render_entry_id,
)
from .contract import parse_contract_detail
from .direction import direction_complete
from .entries import ledger_entry_auto_closable
from .flow import iface_key, ifaces_compatible, same_iface
from .rules import merge_config, normalize_value
from .view import direction_key

logger = logging.getLogger(__name__)

def same_statement(a: str, b: str) -> bool:
    """两段契约描述是否「同一说法」（剥离方向子句后相似）。

    唯一判据源：`merge_entries` 的归并判定与入向佐证的「并入 / 争议」都调它，
    避免两处对「说法是否一致」各用一套阈值。
    """
    return _similar(_contract_core(a or ""), _contract_core(b or ""))


def mark_statement_conflict(entry: Dict[str, Any], other_source: str,
                            other_detail: str) -> None:
    """对同一契约的两份不同说法标争议（形状与 `merge_entries` 的争议分支一致）。

    争议的三要素必须齐：版本 +1（历史可追）、双方描述都留在 `details`、
    正文合并成 `A ||| B` 并写 note——人工裁决时要能一眼看到两种说法。
    """
    details = dict(entry.get("details") or {})
    if other_source:
        details[other_source] = other_detail
    entry["details"] = details
    entry["version"] = int(entry.get("version") or 1) + 1
    entry["status"] = STATUS_CONFLICT
    sides = [(k, v) for k, v in details.items() if k != "*" and v]
    entry["detail"] = " ||| ".join(dict.fromkeys(v for _, v in sides))
    entry["note"] = ("两侧描述不一致："
                     + "；".join(f"「{k}」记为 {v}" for k, v in sides))
    entry["updated_at"] = datetime.now().isoformat()


def _pair_compatible(a: set, b: set) -> bool:
    """系统对是否可视为同一交互：完全一致，或任一侧缺对端（历史数据 / 未标注）。"""
    if not a or not b:
        return True
    return a == b


def render_candidate_id(entry: Dict[str, Any]) -> str:
    """候选条目的稳定 ID（K-xxxxxxxx）。

    候选来自「还不能算契约」的单侧说法，会随代码补齐而转正、也可能被修正后消失；
    用内容指纹（接口名 + 剥离方向后的正文）派生，同一线索多次归并保持同一个 K 号，
    人工才好在候选池里指着它说话。
    """
    fp = entry_fingerprint(entry) or (entry.get("iface") or "")
    return "K-" + hashlib.sha1(fp.encode("utf-8")).hexdigest()[:8]


def _cand_key(e: Dict[str, Any]) -> Tuple[str, str]:
    return ((e.get("source_id") or ""),
            normalize_decision_text(e.get("iface") or ""))


def merge_candidates(prev: List[Dict[str, Any]],
                     incoming: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把本次解析出的候选并入既有候选池（同来源 + 同接口 → 以最新为准）。

    候选池与正式 entries **完全分开**：它不投影、不拦门禁、不能被确认，
    只用来留痕——「这条交互被提出过，但还不足以成为契约」。
    """
    out = [dict(c) for c in (prev or [])]
    index = {_cand_key(c): i for i, c in enumerate(out)}
    now = datetime.now().isoformat()
    for p in incoming or []:
        e = dict(p)
        e["updated_at"] = now
        k = _cand_key(e)
        if k in index:
            old = out[index[k]]
            e["id"] = old.get("id") or render_candidate_id(e)
            e["first_seen_at"] = old.get("first_seen_at") or old.get("updated_at") or now
            out[index[k]] = e
        else:
            e["id"] = render_candidate_id(e)
            e["first_seen_at"] = now
            index[k] = len(out)
            out.append(e)
    out.sort(key=lambda x: (x.get("source") or "", x.get("id") or ""))
    return out


def _dir_pair(x: Dict[str, Any]) -> Tuple[str, str]:
    return (x.get("caller_id") or "", x.get("callee_id") or "")


def _match_score(p: Dict[str, Any], e: Dict[str, Any]) -> Tuple[float, List[str]]:
    """两个条目「是同一条交互」的分值 + 可读解释（替代 0.82 这个魔数）。

    为什么换掉编辑距离阈值：`0.82` 是一个数，不是一组可解释的判断——用户看到
    「这两条并成一条了」无法反驳，也没法指着某一项说「这里判错了」。换成特征加权后，
    每条归并都带解释串（`接口键相同 +14`、`方向相反 -6`），人工判断本身就是下一轮权重的标签。

    特征与权重全部来自 `config/contract_rules.yaml:merge`（改权重不用改代码）：
      - canonical key 完全相同（`iface_key`）：近决定性证据；
      - key 宽容相同（网关前缀 / 参数名差异，`same_iface`）：降一档加分；
      - 系统对相同；方向相同 +4 / 相反 -6（相反仍进候选，但分数掉到 review 档）；
      - 正文相似度（`_contract_core`，剥离方向子句后）：只作加分，不作否决；
      - 维度交集 ≥ 2：结构证据（两侧都按「维度：值」写了同一组维度）。
    """
    w = merge_config().get("weights") or {}
    score = 0.0
    explain: List[str] = []

    ka, va, _ = iface_key(p.get("iface") or "")
    kb, vb, _ = iface_key(e.get("iface") or "")
    if va and vb and ka == kb:
        if va == vb:
            score += float(w.get("same_key", 14))
            explain.append(f"接口键相同 +{w.get('same_key', 14)}")
        elif same_iface(p.get("iface") or "", e.get("iface") or ""):
            score += float(w.get("same_key_lenient", 10))
            explain.append(f"接口键宽容相同（前缀/参数差异）+{w.get('same_key_lenient', 10)}")

    pa, pb = set(p.get("pair") or []), set(e.get("pair") or [])
    if pa and pb and pa == pb:
        score += float(w.get("pair_same", 3))
        explain.append(f"系统对相同 +{w.get('pair_same', 3)}")

    dp, de = _dir_pair(p), _dir_pair(e)
    if all(dp) and all(de):
        if dp == de:
            score += float(w.get("direction_same", 4))
            explain.append(f"方向相同 +{w.get('direction_same', 4)}")
        elif dp[0] == de[1] and dp[1] == de[0]:
            score += float(w.get("direction_reversed", -6))
            explain.append(f"方向相反 {w.get('direction_reversed', -6)}")

    body_a = normalize_value("", _contract_core(p.get("detail") or ""))
    body_b = normalize_value("", _contract_core(e.get("detail") or ""))
    if body_a and body_b:
        ratio = SequenceMatcher(None, body_a, body_b).ratio()
        add = round(ratio * float(w.get("body_ratio_scale", 3)))
        if add:
            score += add
            explain.append(f"正文相似 {ratio:.2f} +{add}")

    da = set(parse_contract_detail(p.get("detail") or ""))
    db = set(parse_contract_detail(e.get("detail") or ""))
    shared = da & db
    if len(shared) >= int(w.get("dims_overlap_min", 2)):
        score += float(w.get("dims_overlap", 2))
        explain.append(f"维度交集 {len(shared)} 个 +{w.get('dims_overlap', 2)}")
    return score, explain


def _find_match(p: Dict[str, Any], entries: List[Dict[str, Any]]
                ) -> Tuple[Optional[Dict[str, Any]], bool, Dict[str, Any]]:
    """唯一归并入口：字面精确 → 归一化精确 → 加权打分（分档见 `contract_rules.yaml:merge`）。

    返回 `(命中的条目 | None, 是否歧义, 解释)`；`解释` = `{score, explain, review}`。
    歧义（多个候选同样高分）时保守**不合并**——把两条不同交互误并成一条，会让下游按
    错误的契约施工，代价远大于多出一条待确认条目。另有旧数据修正兜底（见函数体注释）。
    """
    pair = set(p.get("pair") or [])
    iface = p.get("iface") or ""
    # 接口身份不同的既有条目一律不并：`/pay/pos` 与 `/pay/posV2`、`PosPayController.posPay`
    # 与 `PosPayController.payPos` 这类字面极像但确属不同端点的，近邻匹配能把相似度顶到
    # 0.9 以上——误并成一条后下游会按错误契约施工，代价远大于多出一条待确认。
    # `ifaces_compatible` 同时管 HTTP 动词三态：两侧都写了不同动词 → 直接出局。
    cands = [e for e in entries
             if _pair_compatible(pair, set(e.get("pair") or []))
             and ifaces_compatible(iface, e.get("iface") or "")]
    if cands:
        # 方向优先（2026-11-20，出向契约方案 P1）：同一 iface 可能在两个方向上都存在
        # （ack 回调、双向同步），方向是比字面/近邻更可靠的同一性证据。两侧方向都完整时
        # 只跟同向条目比；没有同向的才退回原规则（方向缺失的历史数据照旧可并）。
        #
        # 刻意**不**把「方向相反」判成两条独立交互：方向写反与真实双向在文字上无法区分，
        # 而前者的代价是下游把调用方实现成服务端。相反方向仍并进来、由下面的 dir_conflict
        # 判争议交人工裁决——多一次人工，好过两条互相矛盾的真契约。
        dkey = direction_key(p)
        if dkey:
            same_dir = [e for e in cands if direction_key(e) == dkey]
            if same_dir:
                cands = same_dir
        literal = [e for e in cands if (e.get("iface") or "") == iface]
        if literal:
            return literal[0], False, _meta(*_match_score(p, literal[0]))
        norm = normalize_decision_text(iface)
        same_norm = [e for e in cands if normalize_decision_text(e.get("iface")) == norm]
        if same_norm:
            return same_norm[0], False, _meta(*_match_score(p, same_norm[0]))
    # 旧数据修正兜底：对端从错误绑定修正为外部伪节点（或反向）后 pair 变化，pair 兼容
    # 候选可能为空、也可能被同伪节点的其它交互占住（如同一 ext 对端的通知回调行）。
    # 此时按「来源系统相同 + iface 字面一致 + 方向残缺」的**唯一**条目认回同一条交互——
    # 旧错配条目的方向 id 必有缺失（对端解析失败才会错配）；方向齐备的同 iface 条目
    # （如复合链拆出的两跳）是不同交互，绝不能并进来。
    src = p.get("source_id") or ""
    if iface and src:
        same_src = [e for e in entries
                    if (e.get("source_id") or "") == src
                    and (e.get("iface") or "") == iface
                    and not direction_complete(e)]
        if len(same_src) == 1:
            return same_src[0], False, _meta(*_match_score(p, same_src[0]))
    if not cands:
        return None, False, {}
    best: Optional[Dict[str, Any]] = None
    best_score = 0.0
    best_explain: List[str] = []
    tie = False
    for e in cands:
        score, explain = _match_score(p, e)
        if score > best_score + 1e-9:
            best, best_score, best_explain, tie = e, score, explain, False
        elif abs(score - best_score) <= 1e-9 and best is not None:
            tie = True
    cfg = merge_config()
    auto = float(cfg.get("auto", 14))
    review = float(cfg.get("review", 8))
    if best is not None and best_score >= review:
        if tie:
            logger.warning(f"[ledger] 条目「{iface}」有多个同样接近的既有条目，保守不合并（按新增处理）")
            return None, True, {"score": best_score, "explain": best_explain,
                                "review": True}
        return best, False, _meta(best_score, best_explain, auto=auto)
    return None, False, {}


def _meta(score: float, explain: List[str], auto: float = None) -> Dict[str, Any]:
    """归并解释包：`{score, explain, review}`。review=True 表示「并了但要人看一眼」。"""
    auto = float(merge_config().get("auto", 14)) if auto is None else auto
    return {"score": score, "explain": explain, "review": score < auto}

def _is_tombstoned(p: Dict[str, Any], removed: List[Dict[str, Any]]) -> bool:
    """该条目是否已被人工删除且内容未变（不该原样回归）。

    为什么需要：删除一条「不正确的契约」后，只要有人点「重新归并」或某个系统重跑
    research 并确认，同一份内容就会以同 ID / 新 ID 再次入账——删除因此只是临时生效，
    阶段确认环节被反复卡住。

    只按**内容指纹**判同（接口名 + 剥离方向后的正文）：research 若已修正了这条契约，
    指纹变了就照常入账；「重建台账」会清空墓碑，是需要恢复时的逃生口。
    """
    if not removed:
        return False
    fp = entry_fingerprint(p)
    iface = normalize_decision_text(p.get("iface") or "")
    body = contract_body_without_direction(p.get("detail") or "")
    for r in removed:
        stored = r.get("fingerprint") or ""
        if stored:
            if stored == fp:
                return True
            continue
        # 兼容早期无指纹的删除记录（detail 只存了前 500 字符，比对仅作尽力而为）
        if (normalize_decision_text(r.get("iface") or "") == iface
                and contract_body_without_direction(r.get("detail") or "") == body):
            return True
    return False


def merge_entries(prev_entries: List[Dict[str, Any]], prev_status: Dict[str, str],
                  parsed: List[Dict[str, Any]],
                  next_serial: int = 1,
                  removed: List[Dict[str, Any]] = None,
                  provisional: bool = False) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]], int]:
    """把本次解析出的条目并入既有台账（三级匹配归并 + 版本 / 冲突判定 + ID 分配）。

    返回 `(entries, changes, next_serial)`；
    `changes = {"added": [id...], "revised": [...], "conflict": [...], "suppressed": [...]}`。

    `provisional=True`（台账尚未定稿：还有绑定系统没跑完来源阶段）时禁止一切自动确认——
    新条目一律 draft，命中已有条目也不因「双方代码佐证」而翻成 confirmed。见
    `ledger_entry_auto_closable` 的时序说明。

    判定规则：
      - 无匹配 → 新增条目（status=draft，version=1，ID 取 `next_serial` 递增，不复用）；
        **例外**：该内容已被人工删除（`removed` 墓碑命中）→ 不再入账，计入 `suppressed`；
      - 匹配且契约一致（该系统的基线描述相同，或与人工裁决值相同）→ 跳过，保留原状态；
      - 同一系统再次报同一接口但契约变了 → **修订**：版本 +1、状态回落待确认；
      - 另一侧系统报同一接口但契约明显不同（相似度 < 0.85 或差异明显）→ **冲突**：
        版本 +1、状态 conflict，detail 保留双方描述（`<A> ||| <B>`）并写 note。
    """
    entries = [dict(e) for e in (prev_entries or [])]
    for e in entries:
        if not e.get("details") and e.get("detail"):
            e["details"] = {e.get("source") or "?": e.get("detail")}
    changes: Dict[str, List[str]] = {"added": [], "revised": [], "conflict": [],
                                     "suppressed": []}
    serial = max(int(next_serial or 1), _max_serial(entries) + 1)
    now = datetime.now().isoformat()
    tombstones = [r for r in (removed or []) if isinstance(r, dict)]

    for p in parsed:
        match, ambiguous, meta = _find_match(p, entries)
        if ambiguous:
            # 并列最佳：按新增处理，但留一条提示——人工指一句「这两条不该并」就是下一轮的标签
            changes.setdefault("possible_duplicate", []).append(p.get("iface") or "")
        if match is None:
            if _is_tombstoned(p, tombstones):
                # 人工已判定这条契约不正确并删除 → 不再入账（想恢复请走「重建台账」）
                changes["suppressed"].append(p.get("iface") or "")
                logger.info(f"[ledger] 条目「{p.get('iface')}」曾被人工删除且内容未变，"
                            f"本次入账跳过（如需恢复请重建台账）")
                continue
            e = dict(p)
            e["id"] = render_entry_id(serial)
            e["flow"] = p.get("flow") or ""
            e["flow_code"] = p.get("flow_code") or ""
            e["route"] = p.get("route") or ""
            serial += 1
            # 自动确认的唯一条件：**双方系统代码都能佐证**。新条目只来自一个系统的
            # 一次调研，因此这里恒为 draft——等对端也报同一交互并归并后才具备条件。
            # （旧口径「方向 + 有代码依据」实为单侧自证，导致 C-3/C-4/C-5 事故。）
            e["status"] = (STATUS_CONFIRMED
                           if ledger_entry_auto_closable(p, provisional=provisional)
                           else STATUS_DRAFT)
            e["version"] = 1
            e["sources"] = [p.get("source") or ""]
            e["updated_at"] = now
            entries.append(e)
            changes["added"].append(e["id"])
            continue

        prev_sources = list(match.get("sources") or [])
        is_new_source = (p.get("source") or "") not in prev_sources
        if is_new_source:
            match["sources"] = prev_sources + [p.get("source")]
        # 归并解释（只读痕迹，不参与判定）：用户能指着解释串说「这两条不该并」，
        # 这句人工判断就是下一轮权重的标签。`merge_review` = 分数落在 review 档，
        # 合并但**禁止自动确认**——证据不够硬时把「并了」和「并对了」分开。
        if meta:
            match["merge_score"] = meta.get("score")
            match["merge_explain"] = meta.get("explain") or []
            match["merge_review"] = bool(meta.get("review"))

        details = dict(match.get("details") or {})
        if not details and match.get("detail"):
            details[match.get("source") or "?"] = match.get("detail")
        # 基线：该系统此前的描述 → 人工裁决值（`*`）→ 任一既有描述（另一侧已报过同一接口
        # 时，就该拿它的描述来比对——两侧说法一致才算「一致归并」，不一致才是争议）
        baseline = (details.get(p.get("source")) or details.get("*")
                    or next((v for v in details.values() if v), ""))
        same = same_statement(baseline, p.get("detail") or "")
        details[p.get("source")] = p.get("detail")
        match["details"] = details

        # 证据按系统并集：两侧各报一次同一交互后，才可能凑齐「双方代码都佐证」。
        # 这也是归并机制真正的价值——单侧的字段 / 证据在这里合成一条完整契约。
        sides = {k: list(v) for k, v in (match.get("evidence_sides") or {}).items()}
        for sid, evs in (p.get("evidence_sides") or {}).items():
            bucket = sides.setdefault(sid, [])
            for ev in evs or []:
                if ev not in bucket:
                    bucket.append(ev)
        if sides:
            match["evidence_sides"] = {k: v for k, v in sides.items() if v}
        # 代码事实按「本次解析」刷新：`code_sides` / `iface_verified` / `code_direction`
        # 都是解析那一刻的代码。重报时不刷新，下一次自动闭环就会拿旧接口的命中给新结论背书。
        if p.get("code_sides") is not None:
            match["code_sides"] = dict(p.get("code_sides") or {})
        if p.get("iface_verified") is not None:
            match["iface_verified"] = p["iface_verified"]
        if p.get("code_direction"):
            match["code_direction"] = p["code_direction"]
        # 字段级不确定：任一侧提出就保留，直到人工补齐（不因另一侧说「没问题」就消失）
        unv = list(match.get("unverified") or [])
        for d in (p.get("unverified") or []):
            if d not in unv:
                unv.append(d)
        if unv:
            match["unverified"] = unv

        # 同步流/路由字段（拓扑派生，供流视图分组展示链路全景）；
        # ID 一律为自增唯一键 C-N，不把路径编码写进 ID——
        # 依赖/链路关系由 flow 字段 + 各跳 caller/callee 表达，可反查链路位置。
        match["flow"] = p.get("flow") or match.get("flow") or ""
        match["flow_code"] = p.get("flow_code") or match.get("flow_code") or ""
        match["route"] = p.get("route") or match.get("route") or ""

        # 之前没识别出对端，本次识别到了 → 补全归属（不改版本，不算修订）
        if not match.get("peer_id") and p.get("peer_id"):
            for k in ("peer", "peer_id", "systems", "pair"):
                if p.get(k):
                    match[k] = p[k]

        # 方向：本次两侧都对上绑定才算「可施工」；比既有更完整时补全，双方方向相反则判争议。
        # 方向矛盾比措辞差异更危险——照着反方向施工会把调用方实现成服务端，必须拦成待裁决。
        prev_dir = _direction(match)
        dir_conflict = False
        if direction_complete(p):
            if not direction_complete(match):
                for k in ("caller", "caller_id", "callee", "callee_id", "direction"):
                    if p.get(k):
                        match[k] = p[k]
                # 对端一并以本次解析为准（被调方即对端）：旧数据可能把对端错配成
                # 其它绑定系统（如「三方直调」被两绑定兜底错配），且行 1929 只在
                # peer_id 缺失时才补——不在这里同步，错配会一直残留并污染影响文案。
                if p.get("peer_id"):
                    for k in ("peer", "peer_id", "systems", "pair"):
                        if p.get(k):
                            match[k] = p[k]
            elif (p.get("caller_id"), p.get("callee_id")) != (
                    match.get("caller_id"), match.get("callee_id")):
                dir_conflict = True
                logger.warning(f"[ledger] 条目「{match.get('iface')}」两侧方向相反："
                               f"既有 {prev_dir} vs 本次 {p.get('caller')} → {p.get('callee')}"
                               f"（source={p.get('source')}）→ 判争议")

        if same and not dir_conflict:
            # 曾人工确认过 → 保持（人工裁决是更高权威）；否则仅当双方代码都佐证才自动确认。
            # 争议例外：`same` 是「本系统这次说的与自己上次说的一样」，它证明不了争议已解——
            # 争议只有人能裁决。重新入账把 conflict 洗回 draft/confirmed，等于让一份矛盾契约
            # 靠「再跑一次」蒙过关。
            if prev_status.get(match.get("id")) == STATUS_CONFLICT:
                match["status"] = STATUS_CONFLICT
            elif (prev_status.get(match.get("id")) == STATUS_CONFIRMED
                    or (ledger_entry_auto_closable(match, provisional=provisional)
                        and not match.get("merge_review"))):
                match["status"] = STATUS_CONFIRMED
            else:
                match["status"] = STATUS_DRAFT
            match["updated_at"] = now
            continue

        match["version"] = int(match.get("version") or 1) + 1
        match["updated_at"] = now
        if dir_conflict or is_new_source:
            # 两侧描述不一致 / 方向相反 → 争议：detail 保留双方描述（`A ||| B`），note 记明细
            sides = [(k, v) for k, v in details.items() if k != "*" and v]
            match["status"] = STATUS_CONFLICT
            match["detail"] = " ||| ".join(dict.fromkeys(v for _, v in sides))
            if dir_conflict:
                match["note"] = (f"两侧调用方向相反：既有「{prev_dir}」（产出方 {match.get('source')}），"
                                 f"本次「{p.get('caller')} → {p.get('callee')}」（产出方 {p.get('source')}）；"
                                 "请按代码事实（接口定义所在侧 / MQ producer 与 consumer）裁决")
            else:
                match["note"] = ("两侧描述不一致："
                                 + "；".join(f"「{k}」记为 {v}" for k, v in sides))
            changes["conflict"].append(match["id"])
        else:
            match["status"] = STATUS_DRAFT
            match["detail"] = p.get("detail") or match.get("detail")
            match.pop("note", None)
            changes["revised"].append(match["id"])

    # ID 唯一性兜底（同 流+路由+接口 的两条本应已归并为一条；极端情况下防撞）
    seen: Dict[str, int] = {}
    for e in entries:
        i = e.get("id") or ""
        if i in seen:
            n = 2
            while f"{i}-{n}" in seen:
                n += 1
            e["id"] = f"{i}-{n}"
        seen[e["id"]] = 1

    entries.sort(key=_entry_serial_key)
    return entries, changes, serial
