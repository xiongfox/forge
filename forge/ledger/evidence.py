"""证据可核实性：research 产出里的代码路径是否真实存在于绑定代码库。

为什么需要：`parse_code_evidence` 只判断「有没有写证据」，不判断证据是否真实。实测
（2026-11-15，单系统调研支付系统）模型给出了 `order-api/src/main/java/com/x/order/dto/
OrderCreateReq.java`、`order-core/.../OrderRefundListener.java` 这类**仓库里根本不存在的
路径**——`com/x/order` 是编造出来的占位包名。这些假证据会被归并进「跨系统交互契约台账」，
下游 Plan / Design 照着假契约施工，比没有证据更危险。

设计原则：**宁可不判，不可误杀**。
  - 只校验「形似仓库内相对路径」的证据（带源码扩展名）；纯类名 / 接口名无法定位文件，跳过；
  - 允许三种宽松命中：完整相对路径、尾部 3 段、全仓唯一同名文件；
  - 绑定库没有本地目录（未 clone）时整体跳过，返回 checked=False；
  - 仓库文件数超上限时不建索引（避免大仓拖慢），同样跳过。
"""

import logging
import os
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# 只认「带源码/配置扩展名」的路径，避免把 `pay/service` 这类普通词组当路径
_PATH_RE = re.compile(
    r"[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql|properties)",
    re.I)

# 单仓库建索引的文件数上限：超了宁可不校验，也不要为了一次门禁把大仓 walk 一遍
_MAX_INDEX_FILES = 20_000

# root(绝对路径) → 相对路径集合（小写、`/` 分隔）。同一进程内多次校验复用。
_INDEX_CACHE: Dict[str, Set[str]] = {}


def _normalize(p: str) -> str:
    return p.strip().strip("`'\" ").replace("\\", "/").lstrip("./")


def _index(root: Path) -> Optional[Set[str]]:
    """仓库内全部文件的相对路径（小写）。无法建索引时返回 None（= 放弃校验）。"""
    key = str(root)
    if key in _INDEX_CACHE:
        return _INDEX_CACHE[key]
    out: Set[str] = set()
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            # 只跳过明显无关的产物目录；这里不追求精确，索引只是「存在性」白名单
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "node_modules", "target", "build", "dist", ".idea")]
            for f in filenames:
                rel = os.path.relpath(os.path.join(dirpath, f), root)
                out.add(rel.replace("\\", "/").lower())
                if len(out) > _MAX_INDEX_FILES:
                    logger.info(f"[ledger] 仓库 {root} 文件数超 {_MAX_INDEX_FILES}，"
                                f"跳过证据路径校验")
                    _INDEX_CACHE[key] = None  # type: ignore[assignment]
                    return None
    except Exception:
        _INDEX_CACHE[key] = None  # type: ignore[assignment]
        return None
    _INDEX_CACHE[key] = out
    return out


def _roots(bindings: List[Dict[str, Any]]) -> List[Path]:
    roots: List[Path] = []
    for b in bindings or []:
        lp = (b or {}).get("local_path") or ""
        if not lp:
            continue
        p = Path(lp)
        if p.is_dir():
            roots.append(p)
    return roots


def _exists(rel: str, roots: List[Path], indexes: List[Set[str]]) -> bool:
    """一个候选路径是否在任一绑定仓库中存在。

    命中规则（从严到宽，都为「整段路径后缀」匹配，不做文件名模糊匹配）：
      1) 完整相对路径；
      2) 尾部 2 段（`目录/文件名`）——容忍模型漏写模块前缀（`src/main/java/...` 少一层）。
    刻意**不**用「全仓唯一同名文件」兜底：假路径的典型形态就是「文件名真实、目录编造」
    （`order/mq/OrderRefundListener.java` 而真实在 `mq/listener/` 下），按文件名放宽
    等于把编造路径全部放行（实测 3 条假证据里会漏掉 1 条）。
    """
    low = rel.lower()
    # 绝对路径：直接看文件系统（模型偶尔会把 local_path 写进去）
    if rel.startswith("/") and os.path.isfile(rel):
        return True
    for idx in indexes:
        if low in idx:
            return True
    parts = [p for p in low.split("/") if p]
    if len(parts) >= 2:
        tail = "/".join(parts[-2:])
        for idx in indexes:
            if any(p.endswith(tail) for p in idx):
                return True
    return False


def verify_evidence(evidence: List[str],
                    bindings: List[Dict[str, Any]]) -> Dict[str, Any]:
    """校验一条证据里的代码路径，返回 `{checked, missing, found}`。

    `found`（可核实的路径条数）是关键：**按系统推进的 research 只应为本系统侧给可核实
    证据**，对端系统的代码本次没注入，写对端路径本来就无法核实。因此判定口径是
    「一条交互至少有一条本系统侧可核实路径」，而不是「每个路径都必须存在」——
    后者会把「本侧证据真实 + 对端路径待确认」这种合规写法也判成臆造。

    库缺失语义：任一绑定库没 clone 时放弃判定（checked=False），避免把属于那个库的
    真实路径误判为不存在。「调研阶段做规划」由独立判据 planning_in_research 承担（纯文本，
    不依赖代码库）。
    """
    binds = [b for b in (bindings or []) if b]
    # 有绑定库没给本地目录（未 clone）：无法排除「这条路径属于那个库」，硬判会误杀真实
    # 证据（实测：只给对端 local_path、本系统没给时，本系统真实存在的 Java 文件被判「找不到」）。
    # 此纪律只对「通用证据臆造判据」成立；「调研阶段做规划」是文本层判据，不受此一票否决。
    if any(not (b.get("local_path") or "") for b in binds):
        return {"checked": False, "missing": [], "found": 0}
    roots = _roots(binds)
    if not roots:
        return {"checked": False, "missing": [], "found": 0}
    indexes = [ix for ix in (_index(r) for r in roots) if ix is not None]
    if not indexes:
        return {"checked": False, "missing": [], "found": 0}
    missing: List[str] = []
    found = 0
    for ev in evidence or []:
        for cand in {_normalize(m.group(0)) for m in _PATH_RE.finditer(ev or "")}:
            if not cand:
                continue
            if _exists(cand, roots, indexes):
                found += 1
            elif cand not in missing:
                missing.append(cand)
    return {"checked": True, "missing": missing, "found": found}


def unverifiable_evidence(evidence: List[str],
                          bindings: List[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """`verify_evidence` 的二元组薄封装：`(checked, missing)`。"""
    res = verify_evidence(evidence, bindings)
    return bool(res["checked"]), list(res["missing"])


# 「证据臆造」判据的唯一来源。research 门禁（research.py）与台账入账准入（endpoints.py）
# 必须都调它——曾经两处各写一套「checked + found==0 + 无豁免」，迟早漂移。
# 语义与既有 verify_evidence 完全一致：checked=False（库没 clone）不判；一条可核实
# 路径都没有才判；对端待调研豁免由调用方通过 `peer_unresearched` 传入（原始正文痕迹）。
def fabricated_evidence(evidence: List[str], bindings: List[Dict[str, Any]],
                        peer_unresearched: bool = False) -> List[str]:
    """返回确证为臆造的缺失路径列表；不该判时返回空列表。

    - `evidence` 为空（纯类名 / 无依据）→ 不判，交给「缺少真实代码依据」那道门禁；
    - `peer_unresearched=True`（原文写了「待对端调研确认 / 本次未调研」等范围标注）
      → 豁免，允许对端路径无法核实；
    - 有任意一条路径可核实（found>0）→ 不判，本侧真实 + 对端待确认是合规写法。
    """
    if not evidence:
        return []
    if peer_unresearched:
        return []
    rec = verify_evidence(evidence, bindings)
    if not rec["checked"]:
        return []
    if rec["missing"] and rec["found"] == 0:
        return list(rec["missing"])
    return []


# 「调研阶段做规划」判据（2026-11-20 反转）。
# 原则：**需求调研阶段只记录现状事实，规划由单独的 Plan / Design 阶段完成**。
# 因此交互表里出现「需新建 / 需改造 / 新增（代码中尚无，待实现）」这类规划性内容，
# 本身就是不合规——不管它写的路径是真是假、是否挂了「待对端调研确认」豁免。
# 这与 fabricated_evidence 正交：后者判「证据路径是编的」，本判据判「这里根本不该谈规划」。
# 纯文本检测，不依赖代码库、不看对端豁免——规划内容无论落在哪一侧、证据是否可核实，
# 都不属于调研产出。
_PLANNING_RE = re.compile(
    r"需新建|需改造|待新建|待改造|计划新建|计划改造|待新增"
    r"|新增接口|新建接口|新写接口"
    r"|新增（代码中尚无|改造（代码中尚无|新增\(代码中尚无|改造\(代码中尚无"
)


def planning_in_research(evidence: List[str]) -> List[str]:
    """返回交互证据里属于「规划」的标记词列表；无规划内容返回空列表。

    判据：evidence 原文命中 `_PLANNING_RE`（需新建 / 需改造 / 新增接口 /
    新增（代码中尚无，待实现）等）即返回命中的标记词，供报错文案回显。

    - 不依赖代码库：规划内容不是「证据真假」问题，而是「阶段职责」问题；
    - 不看 peer_unresearched：对端未调研的合法标注是「待对端调研确认」，本身不含
      规划标记；一旦写了「需新建 XxxClient.java」就是本侧规划，不该蹭对端豁免。
    """
    out: List[str] = []
    for ev in evidence or []:
        for m in _PLANNING_RE.finditer(ev or ""):
            if m.group(0) not in out:
                out.append(m.group(0))
    return out


def suggest_paths(missing: List[str], bindings: List[Dict[str, Any]],
                  limit: int = 2) -> Dict[str, List[str]]:
    """为每个找不到的路径给出仓库内最可能的真实相对路径（仅供报错提示，绝不自动改写）。

    复用 `_index` 的真实路径白名单，按 basename 相似度排序（SequenceMatcher），
    只在有明确相近候选时返回——宁可不给建议，也不给误导性的假路径。判据与
    `_exists` 同源：候选本身必须是仓库里真实存在的相对路径。
    """
    if not missing:
        return {}
    # 仅供报错展示（research.py 只取 miss[:2]），限制处理数量避免 miss 很多时
    # 对全仓路径反复跑 SequenceMatcher 拖慢门禁。
    missing = missing[:6]
    roots = _roots(bindings)
    indexes = [ix for ix in (_index(r) for r in roots) if ix is not None]
    if not indexes:
        return {}
    # 所有真实路径（原始大小写，转成小写 key 供匹配、原值回显）
    real: Dict[str, str] = {}
    for root in roots:
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames
                               if d not in (".git", "node_modules", "target", "build", "dist", ".idea")]
                for f in filenames:
                    rel = os.path.relpath(os.path.join(dirpath, f), root).replace("\\", "/")
                    real.setdefault(rel.lower(), rel)
        except Exception:
            continue
    if not real:
        return {}
    out: Dict[str, List[str]] = {}
    for miss in missing:
        norm = _normalize(miss)
        base = norm.rsplit("/", 1)[-1].lower()
        # basename 完全相同或高度相似的候选；相似度阈值避免给出误导建议
        scored = []
        for low, orig in real.items():
            cand_base = low.rsplit("/", 1)[-1]
            if cand_base == base:
                score = 1.0
            elif base and (base in cand_base or cand_base in base):
                score = 0.85
            else:
                score = SequenceMatcher(None, base, cand_base).ratio()
                if score < 0.6:
                    continue
            # 目录后缀也近似时加分（同名文件很多时靠目录消歧）
            miss_dirs = norm.lower().split("/")[:-1]
            cand_dirs = low.split("/")[:-1]
            dir_bonus = 0.1 if miss_dirs and cand_dirs[-1:] == miss_dirs[-1:] else 0.0
            scored.append((score + dir_bonus, orig))
        scored.sort(key=lambda x: (-x[0], x[1]))
        picks = []
        for _, orig in scored:
            if orig not in picks:
                picks.append(orig)
            if len(picks) >= limit:
                break
        if picks:
            out[miss] = picks
    return out


def evidence_by_system(evidence: List[str],
                       bindings: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """把每条证据归到「它真实存在于哪个绑定代码库」。

    返回 `{系统 id: [证据原文…]}`，只含**至少有一条可核实路径**的系统。

    为什么需要「按系统归属」而不是「整体有没有证据」：跨系统契约的确认必须是
    **双方代码都能佐证**——只凭产出方一侧的路径就把契约标成「已确认」，等于让下游
    按「一半事实」施工（真实事故：C-3/C-4/C-5 三条已确认契约，正文都写着对端未验证）。
    归属判定用仓库级索引：路径在 A 仓存在即属 A 侧，不做跨仓模糊匹配。
    """
    out: Dict[str, List[str]] = {}
    scoped: List[Tuple[str, Path, Set[str]]] = []
    for b in bindings or []:
        sid = (b or {}).get("id") or ""
        lp = (b or {}).get("local_path") or ""
        if not sid or not lp:
            continue
        root = Path(lp)
        if not root.is_dir():
            continue
        idx = _index(root)
        if idx is not None:
            scoped.append((sid, root, idx))
    if not scoped:
        return out
    for ev in evidence or []:
        for cand in {_normalize(m.group(0)) for m in _PATH_RE.finditer(ev or "")}:
            if not cand:
                continue
            for sid, root, idx in scoped:
                if _exists(cand, [root], [idx]):
                    bucket = out.setdefault(sid, [])
                    if ev not in bucket:
                        bucket.append(ev)
                    break
    return out


def sides_covered(evidence_sides: Optional[Dict[str, Any]],
                  *system_ids: str) -> bool:
    """这些系统是否**每一方**都有可核实的代码证据。"""
    if not evidence_sides:
        return False
    for sid in system_ids:
        if not sid:
            return False
        if not (evidence_sides.get(sid) or []):
            return False
    return True


def reset_index_cache() -> None:
    """清空索引缓存（测试用；生产进程内无需调用）。"""
    _INDEX_CACHE.clear()
