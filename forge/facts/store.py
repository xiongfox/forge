"""事实清单的存储结构与归并（纯函数，不碰编排器）。

存储位置沿用台账的做法：`stage_states(需求, "code_facts", codebase_id=None)` 共享槽，
零新表、复用既有读写与清理链路。与台账的**关键差异**：本清单没有文档确认面——
它是系统派生的读侧产物，人工只能 pin / 摘除单条，不需要「逐条打勾才能放行」。
"""

import hashlib
from typing import Any, Dict, List, Optional, Tuple

from .common import (
    STATE_GONE,
    STATE_VERIFIED,
    TIER_ORDER,
    fact_identity,
    fact_key,
    now_iso,
)

# 已消失条目最多保留多少条（只作审计痕迹与 ID 不复用的依据，不进投影）
MAX_GONE = 80

# 构建合入的文件最多记多少个（每系统）：只作为「重算时的补充来源」，
# 超出的旧条目不再参与核验——一次重构改上百个文件时，清单跟着无限涨没有意义。
MAX_BUILD_PATHS = 200

# 引用判定快照最多留多少个（键 = 阶段|系统）：度量要的是「每次判定各算一次」，
# 留全量只为让老阶段的结论不被新需求挤掉；条数上限按阶段×系统数量级取宽。
MAX_REF_CHECKS = 200


def content_signature(*parts: str) -> str:
    """内容水位线：任一原料变化即不同。

    与台账 `sources` 同一思路（内容没变就不重算），但把**绑定集**与**策略**也折进签名：
    解绑一个系统、或把某阶段的 `facts_mode` 从 consume 改成 strict，都应触发重算，
    否则清单会拿着旧系统的文件继续给新阶段投影。
    """
    h = hashlib.sha1()
    for p in parts:
        h.update((p or "").encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def bindings_signature(bindings: List[Dict[str, Any]]) -> str:
    """绑定集指纹：只取「影响事实存在性判定」的字段（路径变了=换了代码，必须重算）。"""
    rows = [f"{(b or {}).get('id')}@{(b or {}).get('local_path') or ''}"
            for b in (bindings or [])]
    return content_signature("\n".join(sorted(rows)))


def normalize_fact(f: Dict[str, Any]) -> Dict[str, Any]:
    f = dict(f or {})
    f.setdefault("system", "")
    f.setdefault("path", "")
    f.setdefault("line", None)
    f.setdefault("symbol", "")
    f.setdefault("kind", "")
    f.setdefault("tier", "exists")
    f.setdefault("src", "")
    f.setdefault("state", STATE_VERIFIED)
    f.setdefault("pinned", False)
    f.setdefault("snippet", "")
    f["key"] = fact_key(f.get("system") or "", f.get("path") or "",
                        f.get("line"), f.get("symbol") or "")
    return f


def merge_facts(old: List[Dict[str, Any]], new: List[Dict[str, Any]],
                seq: int = 0,
                scope: Optional[List[str]] = None
                ) -> Tuple[List[Dict[str, Any]], int, Dict[str, int]]:
    """按归并键把新解析出的事实并进旧清单，负责发号与标失效。

    ID 规则：`F-<n>` 需求级递增、**永不复用**。删除的事实保留 `state=gone`（带 ID 上限），
    这样正文里已写下的 `[F-7]` 永远指向同一件事，重跑不会让引用串位到别的文件——
    引用串位比引用失效危险得多（失效会被门禁发现，串位不会）。

    `pinned` 的条目即使本轮没再核到也原样保留（人工断言优先于系统推断），且不标 gone。

    `scope` 给定时（只重算这几个系统）：范围外系统的既有条目**原样保留**——本轮根本没
    核验它们，标失效等于把「A 系统重新调研」变成「B 系统的事实凭空消失」。

    归并匹配分两层：先按 `fact_key` 精确认人；行号漂移的（同一 system+path+symbol）
    按 `fact_identity` 就近匹配续籍——构建合入后代码挪行是常态，不能算「新增+失效」
    一对假账（假账会触发下游失效传导，2026-12-22 实测误标脏三个阶段）。

    返回 `(facts, next_seq, diff)`，`diff = {added, renewed, vanished, dropped}`。
    """
    scope_sys = {str(s) for s in scope} if scope else None
    by_key: Dict[str, Dict[str, Any]] = {}
    next_id = int(seq or 0)
    diff = {"added": 0, "renewed": 0, "vanished": 0, "dropped": 0}

    for o in old or []:
        f = normalize_fact(o)
        if not f.get("id"):
            next_id += 1
            f["id"] = f"F-{next_id}"
        by_key[f["key"]] = f

    # 同一性分组（有行号锚点的条目行号无关）；无锚点的条目 identity 是自己的精确键。
    ident_bucket: Dict[str, List[Dict[str, Any]]] = {}
    for f in by_key.values():
        ident_bucket.setdefault(fact_identity(f["key"]), []).append(f)

    fresh_keys = set()
    for n in new or []:
        f = normalize_fact(n)
        fresh_keys.add(f["key"])
        prev = by_key.get(f["key"])
        if prev is not None:
            # 精确命中也要从同一性桶里消耗掉，否则后续新事实会重复认领同一条旧事实
            # （把「一条新增」错记成「两次续籍」，事实凭空合并）。
            bucket_exact = ident_bucket.get(fact_identity(f["key"])) or []
            if prev in bucket_exact:
                bucket_exact.remove(prev)
        else:
            # 精确键没认出：试同一性就近匹配（重载同名按行号就近，匹配即从桶里消耗掉，
            # 防止重载减员时两条新事实认领同一条旧事实）。
            bucket = ident_bucket.get(fact_identity(f["key"])) or []
            if bucket:
                prev = min(bucket, key=lambda o: (abs(int(o.get("line") or 0)
                                                       - int(f.get("line") or 0)), o["key"]))
                bucket.remove(prev)
        if prev is not None:
            pinned = bool(prev.get("pinned"))
            by_key.pop(prev["key"], None)   # 旧键位让出：续籍后键位随新行号走，
            prev.update({k: v for k, v in f.items() if v not in (None, "")})  # 挪行后同符号
            prev["state"] = STATE_VERIFIED  # 新位置的精确键才能被后续事实精确认出
            if pinned:
                prev["pinned"] = True
            prev["seen_at"] = now_iso()
            by_key[prev["key"]] = prev
            diff["renewed"] += 1
        else:
            next_id += 1
            f["id"] = f"F-{next_id}"
            f["first_seen"] = now_iso()
            by_key[f["key"]] = f
            diff["added"] += 1

    out: List[Dict[str, Any]] = []
    gone: List[Dict[str, Any]] = []
    for f in by_key.values():
        if f["state"] == STATE_GONE:
            gone.append(f)
            continue
        if scope_sys is not None and str(f.get("system") or "") not in scope_sys:
            out.append(f)     # 本轮未重算该系统：既不复核，也不标失效
            continue
        if f["key"] not in fresh_keys and not f.get("pinned"):
            # 本轮核不到了：要么文件被删，要么键算歪了。一律降级为 gone（不再投影），
            # 但保留条目与 ID，供 P2 的失效传导与审计使用。
            f["state"] = STATE_GONE
            f["gone_at"] = now_iso()
            diff["vanished"] += 1
            gone.append(f)
            continue
        out.append(f)

    # gone 只留最近的若干条（审计够用，存储不涨）；按插入序（旧条目在前）截断即保留最新
    if len(gone) > MAX_GONE:
        diff["dropped"] = len(gone) - MAX_GONE
        gone = gone[-MAX_GONE:]
    out.extend(gone)
    out.sort(key=lambda f: (_tier_rank(f), f.get("id") or ""))
    return out, next_id, diff


def _tier_rank(f: Dict[str, Any]) -> int:
    try:
        return TIER_ORDER.index(f.get("tier") or "")
    except ValueError:
        return len(TIER_ORDER)


def live_facts(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """投影 / 判定只读活条目（gone 不参与任何结论）。"""
    return [f for f in (facts or []) if (f or {}).get("state") != STATE_GONE]


def count_by_tier(facts: List[Dict[str, Any]]) -> Dict[str, int]:
    out = {t: 0 for t in TIER_ORDER}
    for f in live_facts(facts):
        out[f.get("tier") or ""] = out.get(f.get("tier") or "", 0) + 1
    return out


def empty_state() -> Dict[str, Any]:
    """空清单形状。水位线只有一个：`signature`（来源产出 + 绑定集 + 策略的合成签名）。"""
    return {"facts": [], "seq": 0, "contract_only": [], "new_decls": [], "gaps": [],
            "build_paths": {}, "ref_checks": [], "signature": "", "updated_at": "",
            "status": "materialized"}


def merge_ref_check(checks: List[Dict[str, Any]], snap: Dict[str, Any],
                    cap: int = MAX_REF_CHECKS) -> List[Dict[str, Any]]:
    """按「(阶段, 系统)」覆盖式记下引用判定快照——每个产出只留最新一次结论。

    为什么落库而不是让度量端现算：判定要读整仓索引，`/api/effect-metrics` 是只读诊断口，
    为了几个比例把接口拖成分钟级不划算；而且事后重算用的清单早已不是产出时那一份。
    覆盖式的代价是拿不到「同一阶段判了几轮」的迭代轨迹——那属于运行明细，不在这里。
    """
    out = [c for c in (checks or []) if c and (c.get("stage"), c.get("codebase_id"))
           != (snap.get("stage"), snap.get("codebase_id"))]
    out.append(dict(snap or {}))
    return out[-cap:] if cap > 0 else out


__all__ = ["content_signature", "bindings_signature", "normalize_fact", "merge_facts",
           "live_facts", "count_by_tier", "empty_state", "merge_ref_check",
           "MAX_GONE", "MAX_BUILD_PATHS", "MAX_REF_CHECKS"]
