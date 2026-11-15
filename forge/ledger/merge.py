"""条目归并：三级匹配（字面 / 归一化 / 近邻）。"""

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
    _MERGE_SIM_THRESHOLD,
    _contract_core,
    _direction,
    _entry_serial_key,
    _max_serial,
    _similar,
    contract_body_without_direction,
    entry_fingerprint,
    render_entry_id,
)
from .direction import direction_complete
from .entries import has_code_evidence

logger = logging.getLogger(__name__)

def _pair_compatible(a: set, b: set) -> bool:
    """系统对是否可视为同一交互：完全一致，或任一侧缺对端（历史数据 / 未标注）。"""
    if not a or not b:
        return True
    return a == b

def _find_match(p: Dict[str, Any], entries: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """三级匹配：字面精确 → 归一化精确 → 唯一近邻（≥0.82）。

    返回 `(命中的条目 | None, 是否歧义)`。歧义（多个候选同样接近）时保守**不合并**——
    把两条不同交互误并成一条，会让下游按错误的契约施工，代价远大于多出一条待确认条目。
    另有旧数据修正兜底（见函数体注释）。
    """
    pair = set(p.get("pair") or [])
    cands = [e for e in entries if _pair_compatible(pair, set(e.get("pair") or []))]
    iface = p.get("iface") or ""
    if cands:
        literal = [e for e in cands if (e.get("iface") or "") == iface]
        if literal:
            return literal[0], False
        norm = normalize_decision_text(iface)
        same_norm = [e for e in cands if normalize_decision_text(e.get("iface")) == norm]
        if same_norm:
            return same_norm[0], False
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
            return same_src[0], False
    if not cands:
        return None, False
    best: Optional[Dict[str, Any]] = None
    best_ratio = 0.0
    tie = False
    for e in cands:
        ratio = SequenceMatcher(None, norm,
                                normalize_decision_text(e.get("iface"))).ratio()
        if ratio > best_ratio + 1e-9:
            best, best_ratio, tie = e, ratio, False
        elif abs(ratio - best_ratio) <= 1e-9 and best is not None:
            tie = True
    if best is not None and best_ratio >= _MERGE_SIM_THRESHOLD:
        if tie:
            logger.warning(f"[ledger] 条目「{iface}」有多个同样接近的既有条目，保守不合并（按新增处理）")
            return None, True
        return best, False
    return None, False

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
                  removed: List[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]], int]:
    """把本次解析出的条目并入既有台账（三级匹配归并 + 版本 / 冲突判定 + ID 分配）。

    返回 `(entries, changes, next_serial)`；
    `changes = {"added": [id...], "revised": [...], "conflict": [...], "suppressed": [...]}`。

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
        match, _ambiguous = _find_match(p, entries)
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
            # 干净（方向 + 代码依据齐全）的新条目直接自动确认，无需人工点「确认」
            e["status"] = (STATUS_CONFIRMED
                           if (direction_complete(p) and has_code_evidence(p.get("detail") or ""))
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

        details = dict(match.get("details") or {})
        if not details and match.get("detail"):
            details[match.get("source") or "?"] = match.get("detail")
        # 基线：该系统此前的描述 → 人工裁决值（`*`）→ 任一既有描述（另一侧已报过同一接口
        # 时，就该拿它的描述来比对——两侧说法一致才算「一致归并」，不一致才是争议）
        baseline = (details.get(p.get("source")) or details.get("*")
                    or next((v for v in details.values() if v), ""))
        same = _similar(_contract_core(baseline), _contract_core(p.get("detail")))
        details[p.get("source")] = p.get("detail")
        match["details"] = details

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
            # 契约完整（方向 + 代码依据齐全）或无争议且曾确认 → 自动确认，无需人工点「确认」
            if (prev_status.get(match.get("id")) == STATUS_CONFIRMED
                    or (direction_complete(match)
                        and has_code_evidence(match.get("detail") or ""))):
                match["status"] = STATUS_CONFIRMED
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
