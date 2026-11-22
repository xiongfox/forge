"""条目视角：本系统在这条交互里是**申报方**（出向）还是**被调方**（入向）。

为什么单独一个模块（2026-11-20，出向契约方案 P1）

阶段产出只申报「本系统发起的调用」；「对端调用本系统」由对端申报。若两侧都写成契约，
同一条交互就有两个申报者，措辞差异必然被 `merge_entries` 判成 conflict——归并碎片与
人工裁决成本都来自这里，而不是来自任何一条代码证据。

视角是**结构判定**（`source` 与方向两端的关系），不是判据：不判对错、不参与三态、
不影响门禁。因此与 `verdict.py`（结论）/ `evidence.py`（证据）严格分开，避免把
「谁写的」混进「对不对」。

三种视角：
  - `outbound`：本系统是调用方——唯一正式契约形态；
  - `inbound`：本系统是被调方、调用方是绑定库——由对端申报，本侧描述只作佐证；
  - `external_inbound`：调用方是外部系统（`ext:*`）——外部没有产出者，回调契约
    必须由本侧记录，照常入账。

方向不完整（历史数据 / 链路拆分出的中间跳）→ 空串，按旧行为处理：不改条数、不改状态。
这是刻意的「宁可不判」——视角判不出时保持原样，比猜错一个视角安全。
"""

from typing import Any, Dict, Tuple

VIEW_OUTBOUND = "outbound"
VIEW_INBOUND = "inbound"
VIEW_EXTERNAL_INBOUND = "external_inbound"
VIEW_UNKNOWN = ""

# 外部系统伪节点前缀（与 entries.is_external_system / direction._resolve_chain_node 同口径）。
_EXT_PREFIX = "ext:"


def direction_key(entry: Dict[str, Any]) -> Tuple[str, str]:
    """条目的调用方向键 `(caller_id, callee_id)`；任一侧缺失返回空元组。"""
    caller = (entry or {}).get("caller_id") or ""
    callee = (entry or {}).get("callee_id") or ""
    return (caller, callee) if (caller and callee) else ()


def entry_view(entry: Dict[str, Any], source_id: str = "") -> str:
    """条目**相对申报系统**的视角；判不出返回空串（调用方按旧行为处理）。

    `source_id` 缺省取条目自身的 `source_id`——入账与读侧都用这一条判据，
    不各自比较 caller/callee，否则「谁是申报方」会出现两套说法。
    """
    src = (source_id or (entry or {}).get("source_id") or "").strip()
    key = direction_key(entry)
    if not key or not src:
        return VIEW_UNKNOWN
    caller, callee = key
    if src == caller:
        return VIEW_OUTBOUND
    if src == callee:
        return (VIEW_EXTERNAL_INBOUND if caller.startswith(_EXT_PREFIX)
                else VIEW_INBOUND)
    return VIEW_UNKNOWN


def awaiting_peer(entry: Dict[str, Any]) -> bool:
    """该条目是否在等对端申报（入向线索，不投影、不拦门禁、不自动转正）。"""
    return bool((entry or {}).get("awaiting_peer"))
