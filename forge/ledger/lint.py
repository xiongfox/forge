"""台账自检（lint）：条目**自身**的一致性事实，不下判决、不改数据。

为什么单独一层（2026-12-06 台账准确性方案 P1，借 Spectral 的 ruleset 形态）
--------------------------------------------------------------------------
`verdict.evaluate` 回答「这条契约能不能用」，`discover` 回答「代码里还有没有漏的」，
但两者都不回答「这本账本身是否自查干净」：同一个端点被记成两条、条目挂在未绑定的系统上、
已确认却一条证据都没有、争议挂了很久没人裁决——这些都不是某一条的错，是台账整体的
卫生问题，而且**只提示不拦门禁**（拿它拦门禁会把用户逼去删条目）。

规则包形态（与 `contract_rules.yaml` 一致）：每条规则有 id / 说明 / 只读判据，
输出 `{findings: {规则 id: [条目 id / 条目对]}, counts: {...}, duplicate_rate}`。
`ledger_duplicate_rate` 在这里算（唯一分母来源），不同调用方不各算一套。
"""

from typing import Any, Dict, List, Optional, Set

from .contract import entry_contract
from .entries import is_external_system
from .flow import iface_key

# lint 规则清单（id → 人读说明）。前端 / 报告直接用这张表渲染，不另写一套文案。
LINT_RULES: Dict[str, str] = {
    "duplicate_key": "同一端点（canonical key + 同向系统对）被记成多条",
    "orphan": "条目挂在未绑定 / 已解绑的系统上（不会投影、不拦门禁）",
    "direction_conflict": "同一端点在同一系统对上出现两个相反方向",
    "no_evidence": "两端都在本系统内、已确认 / 待确认，却没有任何代码依据（对外契约端不要求，见 lint 注释）",
    "unresolved_conflict": "两侧说法冲突仍未被裁决",
}


def duplicate_groups(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一 `iface_key` + 同一有向系统对的条目分组（>= 2 条才算重复）。

    判据用 `iface_key`（含 HTTP 动词三态），不用宽松键：`GET /pay/pos` 与
    `POST /pay/pos` 是两条不同契约，把它们算成重复会让「去重」把真契约删掉。
    """
    buckets: Dict[tuple, List[Dict[str, Any]]] = {}
    for e in entries or []:
        if e.get("dangling"):
            continue
        kind, key, verb = iface_key(e.get("iface") or "")
        if not kind or not key:
            continue
        cid, eid = e.get("caller_id") or "", e.get("callee_id") or ""
        buckets.setdefault((kind, key, verb, cid, eid), []).append(e)
    out: List[Dict[str, Any]] = []
    for bucket_key, rows in buckets.items():
        if len(rows) < 2:
            continue
        out.append({
            "kind": bucket_key[0], "key": bucket_key[1], "verb": bucket_key[2],
            "caller_id": bucket_key[3], "callee_id": bucket_key[4],
            "ids": [r.get("id") for r in rows],
            "ifaces": sorted({(r.get("iface") or "") for r in rows}),
        })
    out.sort(key=lambda g: (g["key"], g["ids"]))
    return out


def duplicate_rate(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """重复率 = **冗余副本数** / 条目总数（分母 0 → None，不返回 0）。

    用「冗余副本」而不是「条目对数」做分子：对数在三条重复时会变成 3 对/3 条 = 1.0，
    看起来像「100% 重复」；冗余副本 = Σ(每组条数−1)，语义是「这本账里有多少条是多余的」。
    """
    groups = duplicate_groups(entries)
    total = len([e for e in (entries or []) if not e.get("dangling")])
    redundant = sum(len(g["ids"]) - 1 for g in groups)
    return {"numerator": redundant, "denominator": total,
            "value": (round(redundant / total, 4) if total else None),
            "groups": len(groups)}


def _has_evidence(e: Dict[str, Any]) -> bool:
    if e.get("evidence"):
        return True
    if any((v or []) for v in (e.get("evidence_sides") or {}).values()):
        return True
    return False


def lint(entries: List[Dict[str, Any]],
         bound_ids: Optional[Set[str]] = None) -> Dict[str, Any]:
    """跑全部 lint 规则；只读、不拦门禁。"""
    entries = [e for e in (entries or []) if isinstance(e, dict)]
    bound_ids = set(bound_ids or set())
    findings: Dict[str, List[Any]] = {k: [] for k in LINT_RULES}

    for g in duplicate_groups(entries):
        findings["duplicate_key"].append({"ids": g["ids"], "key": g["key"],
                                          "verb": g["verb"], "ifaces": g["ifaces"]})

    # 相反方向：同一 key、同一系统对的两个方向各有一条
    dirs: Dict[tuple, Dict[tuple, str]] = {}
    for e in entries:
        kind, key, verb = iface_key(e.get("iface") or "")
        if not kind or not key:
            continue
        pair = frozenset({e.get("caller_id") or "", e.get("callee_id") or ""})
        if len(pair) < 2:
            continue
        direction = (e.get("caller_id") or "", e.get("callee_id") or "")
        dirs.setdefault((kind, key, verb, pair), {})[direction] = e.get("id") or ""
    for (_kind, key, _verb, pair), rows in dirs.items():
        if len(rows) >= 2:
            findings["direction_conflict"].append({
                "key": key, "pair": sorted(pair), "ids": sorted(rows.values()),
            })

    for e in entries:
        eid = e.get("id") or ""
        syms = e.get("systems") or []
        if bound_ids and syms and any(s not in bound_ids for s in syms):
            findings["orphan"].append(eid)
        if (e.get("status") or "") in ("confirmed", "draft"):
            # 证据只在「两端都在本系统内」时才要求：外部端（`ext:`）永远没有代码可核，
            # 而代码端到底有没有这次调用，是漏写清单（discover）的职责，不在这里重复计。
            # 两端都空（未绑定）走 orphan 规则，也不在此挂「无证据」。
            peers = [p for p in (e.get("caller_id") or "", e.get("callee_id") or "") if p]
            has_external_side = any(is_external_system(p) for p in peers)
            if not _has_evidence(e) and peers and not has_external_side:
                findings["no_evidence"].append(eid)
        if (e.get("status") or "") == "conflict":
            findings["unresolved_conflict"].append(eid)

    counts = {k: len(v) for k, v in findings.items()}
    return {
        "findings": findings,
        "counts": counts,
        "duplicate_rate": duplicate_rate(entries),
        "rules": LINT_RULES,
    }


def finding_counts(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """契约规则表 findings 的严重度分布（`unclassified_rate` 的分子分母来源）。

    只解析正文（`entry_contract`），不核代码——度量端点不该为此重扫仓库。
    """
    counts = {"breaking": 0, "warn": 0, "unclassified": 0}
    for e in entries or []:
        c = entry_contract(e)
        sev = c.get("severity") or {}
        for k in counts:
            counts[k] += int(sev.get(k) or 0)
    total = sum(counts.values())
    return {"counts": counts, "total": total,
            "unclassified_rate": (round(counts["unclassified"] / total, 4)
                                  if total else None)}
