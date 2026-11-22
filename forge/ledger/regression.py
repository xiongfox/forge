"""Build 后契约回归核验：把「文档可信」推进到「实现可信」。

为什么需要它
------------
台账的链路原本止于人工确认：research 抽取 → 代码核验 → 人确认 → 投影给下游。
但**确认之后代码还会变**——Build 阶段直接改码，可能改名端点、删路由、换 topic。
此时契约条目仍是 `confirmed`，下游按它施工，而代码里那个接口已经不存在了。
这就是「承诺」与「实现」分叉，靠人肉复查发现不了（没人会改完代码再回去逐条比对台账）。

判据只有一条：**拿确认那一刻的代码事实（`iface_verified` 快照）与当前事实比**。
  - 确认时核到、现在核不到 → `regressed`（承诺的接口消失了，必须拦）
  - 确认时核到、现在无从核实 → `unverifiable`（库没 clone / 分支不一致，只提示不拦）
  - 确认时没有、现在核到 → `implemented`（「新增待实现」的契约落地了，正向信号）
  - 其余 → `intact`

两条铁律（与 verdict 同源，不能在这里另立一套）：
  1. `verified=None` 是「无从核实」，**不是**「没有」——分支不一致时更不能判回归，
     否则就是拿另一条分支的代码给契约定罪（见 repo_state.unreliable_bindings）。
  2. 只看 `confirmed` 且范围内的条目：草案条目不是承诺，忽略的条目本次不做。

本模块是纯函数：不落库、不改入参，每次调用都按当前代码重算。
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from .common import STATUS_CONFIRMED
from .endpoints import NEW_IFACE_HINT_RE
from .verdict import STATE_CONFIRMED, evaluate

logger = logging.getLogger(__name__)

RESULT_REGRESSED = "regressed"
RESULT_UNVERIFIABLE = "unverifiable"
RESULT_IMPLEMENTED = "implemented"
RESULT_INTACT = "intact"

RESULT_LABEL = {
    RESULT_REGRESSED: "承诺失效",
    RESULT_UNVERIFIABLE: "无从核实",
    RESULT_IMPLEMENTED: "新增已实现",
    RESULT_INTACT: "一致",
}


def _item(entry: Dict[str, Any], result: str, note: str,
          baseline: Optional[bool], current: Optional[bool]) -> Dict[str, Any]:
    return {
        "id": entry.get("id") or "",
        "iface": entry.get("iface") or "",
        "systems": list(entry.get("systems") or []),
        "result": result,
        "label": RESULT_LABEL[result],
        "note": note,
        "baseline_verified": baseline,
        "current_verified": current,
        "detail": (entry.get("detail") or "")[:200],
    }


def compare(entries: List[Dict[str, Any]],
            bindings: Optional[List[Dict[str, Any]]] = None,
            bound_ids: Optional[Set[str]] = None) -> Dict[str, Any]:
    """比对「确认时的代码事实」与「当前代码事实」，返回回归报告（纯函数）。

    入参 `entries` 为台账原始条目（含 `status` / `iface_verified` / `detail`），
    保证结论只由 `verdict.evaluate` 产出，不在本模块另加判据。
    """
    bindings = list(bindings or [])
    if bound_ids is None:
        bound_ids = {b.get("id") for b in bindings if b.get("id")}

    counts = {RESULT_REGRESSED: 0, RESULT_UNVERIFIABLE: 0,
              RESULT_IMPLEMENTED: 0, RESULT_INTACT: 0, "skipped": 0}
    blocking: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    improved: List[Dict[str, Any]] = []
    unreliable: Dict[str, Dict[str, Any]] = {}

    for e in entries or []:
        if (e.get("status") or "") != STATUS_CONFIRMED:
            counts["skipped"] += 1
            continue
        if (e.get("scope") or "") == "out":
            # 与需求无关的条目本次不做：确认过也不代表这次构建要兑现它
            counts["skipped"] += 1
            continue

        v = evaluate(e, bindings, bound_ids)
        cur = (v.get("iface") or {}).get("verified")
        baseline = e.get("iface_verified")
        baseline = None if baseline is None else bool(baseline)
        stale = v.get("stale_bindings") or []
        for s in stale:
            unreliable[s.get("id") or s.get("name") or "?"] = s

        note = (v.get("iface") or {}).get("note") or ""

        if stale and baseline is not None:
            # 读的不是绑定分支 → 当前结论不可用于定罪，只能报「没核到」
            counts[RESULT_UNVERIFIABLE] += 1
            warnings.append(_item(
                e, RESULT_UNVERIFIABLE,
                f"当前检出与绑定分支不一致，无法判定契约是否仍成立：{note}",
                baseline, cur))
        elif baseline is True and cur is False:
            counts[RESULT_REGRESSED] += 1
            blocking.append(_item(
                e, RESULT_REGRESSED,
                f"确认时接口在代码中核到，构建后已查不到：{note}", baseline, cur))
        elif baseline is True and cur is None:
            counts[RESULT_UNVERIFIABLE] += 1
            warnings.append(_item(
                e, RESULT_UNVERIFIABLE,
                f"确认时核到，但当前无法核实（代码库不可查）：{note}", baseline, cur))
        elif baseline is not True and cur is True:
            hint = "（契约声明的「新增待实现」）" if NEW_IFACE_HINT_RE.search(
                e.get("detail") or "") else ""
            counts[RESULT_IMPLEMENTED] += 1
            improved.append(_item(
                e, RESULT_IMPLEMENTED, f"契约接口已在代码中核到{hint}：{note}", baseline, cur))
        elif baseline is None:
            # 早期条目没有确认时快照：只能说「这次核到/没核到」，不能判回归
            counts[RESULT_INTACT] += 1
        else:
            counts[RESULT_INTACT] += 1

    checked = (counts[RESULT_REGRESSED] + counts[RESULT_UNVERIFIABLE]
               + counts[RESULT_IMPLEMENTED] + counts[RESULT_INTACT])
    ok = counts[RESULT_REGRESSED] == 0
    reason = ""
    if not ok:
        ids = "、".join(i["id"] or i["iface"] for i in blocking)
        reason = (f"构建后有 {counts[RESULT_REGRESSED]} 条已确认契约在代码中已核不到（{ids}）："
                  "要么把实现补回去，要么在台账里把它修订成代码里真实存在的接口。")
    summary_bits = [f"核验 {checked} 条"]
    if counts[RESULT_REGRESSED]:
        summary_bits.append(f"承诺失效 {counts[RESULT_REGRESSED]}")
    if counts[RESULT_UNVERIFIABLE]:
        summary_bits.append(f"无从核实 {counts[RESULT_UNVERIFIABLE]}")
    if counts[RESULT_IMPLEMENTED]:
        summary_bits.append(f"新增已实现 {counts[RESULT_IMPLEMENTED]}")

    return {
        "ok": ok,
        "reason": reason,
        "counts": counts,
        "checked": checked,
        "blocking": blocking,
        "warnings": warnings,
        "implemented": improved,
        "bindings_unreliable": list(unreliable.values()),
        "summary": " · ".join(summary_bits),
        "checked_at": datetime.now().isoformat(),
    }
