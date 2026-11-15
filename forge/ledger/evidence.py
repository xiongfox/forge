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
    """
    binds = [b for b in (bindings or []) if b]
    # 有绑定库没给本地目录（未 clone）：无法排除「这条路径属于那个库」，硬判会误杀真实
    # 证据（实测：只给对端 local_path、本系统没给时，本系统真实存在的 Java 文件被判「找不到」）。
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


def reset_index_cache() -> None:
    """清空索引缓存（测试用；生产进程内无需调用）。"""
    _INDEX_CACHE.clear()
