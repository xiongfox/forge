"""证据可核实性：research 产出里的代码路径是否真实存在于绑定代码库。

为什么需要：`parse_code_evidence` 只判断「有没有写证据」，不判断证据是否真实。实测
（2026-11-15，单系统调研支付系统）模型给出了 `order-api/src/main/java/com/x/order/dto/
OrderCreateReq.java`、`order-core/.../OrderRefundListener.java` 这类**仓库里根本不存在的
路径**——`com/x/order` 是编造出来的占位包名。这些假证据会被归并进「跨系统交互契约台账」，
下游 Plan / Design 照着假契约施工，比没有证据更危险。

设计原则：**宁可不判，不可误杀**，但「写了引用就要核」。
  - 校验两类引用：带源码扩展名的相对路径 + 纯类名 / 接口符号（按文件 basename 核对，
    2026-11-24 收紧「引用的代码要先验证存在性」——此前纯类名完全不验）；
  - 路径命中：完整相对路径 / 尾部 2 段；刻意不用「全仓唯一同名文件」兜底（假路径的典型
    形态就是文件名真实、目录编造）；
  - 已被路径 token 覆盖的符号不重复核（`PayClient` 已在 `.../PayClient.java` 里）；
  - 绑定库没有本地目录（未 clone）时整体跳过，返回 checked=False；
  - 仓库文件数超上限时不建索引（避免大仓拖慢），同样跳过。
  - 判定不再依赖 found>0：写了核不到的引用即臆造，同条另有真路径不构成豁免。
"""

import logging
import os
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .common import _CODE_SYMBOL_RE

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

    唯一的例外是**作者自己写了省略号段**（`.../PayAuditHandler.java`）：那是「中间我省了」
    的显式声明，不是「目录长这样」的断言，按**全仓唯一同名**兜底不算放宽造假口径；同名
    文件多于一个仍判不命中（宁缺毋滥，绝不替作者挑一个）。见 `_ellipsis_parts`。
    """
    low = rel.lower()
    # 绝对路径：直接看文件系统（模型偶尔会把 local_path 写进去）
    if rel.startswith("/") and os.path.isfile(rel):
        return True
    for idx in indexes:
        if low in idx:
            return True
    parts = [p for p in low.split("/") if p]
    keep = _ellipsis_parts(low)
    if keep is not None:
        parts = keep
    if len(parts) >= 2:
        tail = "/".join(parts[-2:])
        for idx in indexes:
            if any(p.endswith(tail) for p in idx):
                return True
    if keep is not None and parts:
        if _unique_basename(parts[-1], indexes) is not None:
            return True
    return False


# 省略号段（模型主动声明「中间路径省略」的三种写法）
_ELLIPSIS_SEGS = ("...", "…", "..")


def _ellipsis_parts(low: str) -> Optional[List[str]]:
    """路径含省略号段时返回**去掉省略号后**的分段；不含则返回 `None`（口径不变严）。

    尾部 2 段规则会被省略号打穿：`.../X.java` 的第二倒数段就是 `...` 本身，
    于是 `pay/.../PayAuditHandler.java` 明明仓库里有、却整条查不到（实测）。
    """
    parts = [p for p in (low or "").split("/") if p]
    if not any(p in _ELLIPSIS_SEGS for p in parts):
        return None
    return [p for p in parts if p not in _ELLIPSIS_SEGS]


def _unique_basename(base: str, indexes: List[Set[str]]) -> Optional[str]:
    """全绑定集里按文件名唯一命中时返回该相对路径，否则 None。"""
    hits = {p for idx in indexes for p in idx if p == base or p.endswith("/" + base)}
    return hits.pop() if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# 代码引用「行号」核验（2026-11-23，用户拍板「所有代码引用必须带行号 + 精确核验」）
#
# 为什么需要：只核路径 / 类名存在性挡不住「真类 + 假方法」（lackCommit / commitAfterSale）。
# 行号把引用钉到文件的具体一行——模型只能用它在注入上下文里**亲眼看到**的行号（注入侧
# 已给源码片段加 L<n>:，见 stage_repo._repo_summary），编一个行号很容易被「越界 / 该行无
# 此符号」当场戳穿。三态与既有判据一致：checked=False（库未 clone）不判，宁可不判不可误杀。
# ---------------------------------------------------------------------------

# 路径可带 :行号 / :起止行（支持 `-` `~` `至`）。没有行号也算命中，由调用方记「缺行号」。
_PATH_LINE_RE = re.compile(
    r"(?P<path>[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql|properties))"
    r"(?:\s*[:：]\s*(?P<line>\d{1,6})(?:\s*[-–~至]\s*(?P<end>\d{1,6}))?)?",
    re.I)
# 光类名符号也可带行号：`AfterSaleNotifyRpcDto:42`
_SYMBOL_LINE_RE = re.compile(
    r"\b(?P<sym>[A-Z][A-Za-z0-9_]{2,})\s*[:：]\s*(?P<line>\d{1,6})"
    r"(?:\s*[-–~至]\s*(?P<end>\d{1,6}))?")
# 该行是否像真实代码（非纯注释 / 空行）——无显式符号时的兜底判据
_CODE_LINE_RE = re.compile(
    r"\b(?:public|private|protected|static|final|class|interface|enum|return|new|package|import|@\w+)\b"
    r"|\b[A-Za-z_]\w*\s*\(")

# root → {小写相对路径: 真实文件绝对路径}，与 _index 同缓存生命周期
_FILE_MAP_CACHE: Dict[str, Dict[str, Path]] = {}


def _file_map(root: Path) -> Dict[str, Path]:
    key = str(root)
    if key in _FILE_MAP_CACHE:
        return _FILE_MAP_CACHE[key]
    out: Dict[str, Path] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "node_modules", "target", "build", "dist", ".idea")]
            for f in filenames:
                full = Path(dirpath) / f
                out.setdefault(
                    os.path.relpath(str(full), str(root)).replace("\\", "/").lower(), full)
    except Exception:
        pass
    _FILE_MAP_CACHE[key] = out
    return out


def _resolve_file(rel: str, roots: List[Path]) -> Optional[Path]:
    """候选相对路径 → 绑定库里的真实文件。命中规则与 `_exists` 同源（完整 / 尾部 2 段 /
    省略号后唯一同名）。"""
    low = _normalize(rel).lower()
    # 省略号要在 `_normalize` 之前判：它的 `lstrip("./")` 会把 `.../X.java` 直接削成
    # `x.java`，放宽信号随之消失（实测：`_exists` 认、`_resolve_file` 不认）。
    keep = _ellipsis_parts(str(rel or "").lower().replace("\\", "/"))
    for root in roots:
        fmap = _file_map(root)
        if low in fmap:
            return fmap[low]
        parts = keep or [p for p in low.split("/") if p]
        if len(parts) >= 2:
            tail = "/".join(parts[-2:])
            for k, v in fmap.items():
                if k.endswith(tail):
                    return v
        if keep is not None and parts:
            base = parts[-1]
            hits = [v for k, v in fmap.items() if k == base or k.endswith("/" + base)]
            if len(hits) == 1:
                return hits[0]
    return None


def verify_code_lines(evidence: List[str], bindings: List[Dict[str, Any]],
                      iface: str = "", require_lines: bool = True) -> Dict[str, Any]:
    """精确核验每条代码引用：`{checked, bad: [{token, reason}]}`。

    `bad` 的 reason 取三类：`缺行号` / `行号越界（文件共 N 行）` / `行 N 附近无引用符号…`。
    - 路径引用 `path:line`：文件须存在（不存在交给 `verify_evidence` 报，避免双报）、
      行号在 [1, 文件行数]、行 ±2 窗口须含 `iface` 里的方法名或 token 里写的 `:方法()` 符号；
      无显式符号时退回「该行是真实代码行」。
    - 光类名符号 `Class:line`：按 stem 找文件，其余同上。
    `checked=False`（任一库未 clone / 无本地目录）时不判，返回空 bad。
    """
    if not require_lines:
        return {"checked": False, "bad": []}
    binds = [b for b in (bindings or []) if b]
    if any(not (b.get("local_path") or "") for b in binds):
        return {"checked": False, "bad": []}
    roots = _roots(binds)
    if not roots:
        return {"checked": False, "bad": []}

    # 接口列里的 `Class.method` → 方法名，作为「该行须含此符号」的硬锚点。
    # 只认 Java 类名风格（大写开头的标识符）：topic: order.paid 的 `paid` 不是方法，
    # 拿它当符号锚点会把合法 MQ 契约误杀（实测 RESEARCH_ORDER 的 order.paid）。
    iface_method = ""
    m = re.search(r"\b[A-Z]\w*\.(\w+)\b", iface or "")
    if m:
        iface_method = m.group(1)

    bad: List[Dict[str, str]] = []

    def _add(token: str, reason: str) -> None:
        if not any(x["token"] == token and x["reason"] == reason for x in bad):
            bad.append({"token": token, "reason": reason})

    def _check_resolved(fp: Optional[Path], token: str, line_s: str,
                        end_s: Optional[str], symbols: Set[str]) -> None:
        if fp is None:
            return                       # 文件不存在由路径判据报，避免同一条出两条提示
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return
        start = int(line_s)
        end = int(end_s) if end_s else start
        if start < 1 or start > len(lines) or end > len(lines) or start > end:
            _add(token, f"行号越界（文件共 {len(lines)} 行）")
            return
        window = "\n".join(lines[max(0, start - 3): min(len(lines), end + 2)])
        if symbols:
            if not any(re.search(r"\b" + re.escape(s) + r"\b", window) for s in symbols):
                _add(token, f"行 {start} 附近无引用符号（{'/'.join(sorted(symbols))}）")
        elif not any(x.strip() for x in window.splitlines()):
            # 无显式符号可交叉核对时，只要求该行非空行——真正的强制力在「有符号必须对得上」
            # 与「行号不得越界」两处；这里再苛求关键字只会误杀注释行 / 纯数据文件。
            _add(token, f"行 {start} 是空行")

    for raw in evidence or []:
        text = raw or ""
        for m in _PATH_LINE_RE.finditer(text):
            token = m.group(0)
            rel, line_s = m.group("path"), m.group("line")
            if not line_s:
                _add(token, "缺行号")
                continue
            # token 里显式写的 :方法()（如 Foo.java:42(doPre)）也算锚点
            syms: Set[str] = set()
            after = text[m.end():m.end() + 60]
            meth = re.match(r"\s*[（(]\s*(\w+)\s*(?:\(\s*\))?\s*[）)]", after)
            if meth:
                syms.add(meth.group(1))
            if iface_method:
                syms.add(iface_method)
            _check_resolved(_resolve_file(rel, roots), token, line_s, m.group("end"), syms)
        for m in _SYMBOL_LINE_RE.finditer(text):
            token = m.group(0)
            syms = {m.group("sym")}
            if iface_method:
                syms.add(iface_method)
            fp = None
            for root in roots:
                for k, v in _file_map(root).items():
                    if k.rsplit("/", 1)[-1].rsplit(".", 1)[0] == m.group("sym").lower():
                        fp = v
                        break
                if fp is not None:
                    break
            _check_resolved(fp, token, m.group("line"), m.group("end"), syms)
    return {"checked": True, "bad": bad}


# ---------------------------------------------------------------------------
# 「真实行号定位」（2026-12-02，用户报「重跑后依然没有改正」）
#
# 问题不是模型不知道该写行号——驳回意见已经反复要求了；问题是它**拿不到行号**：
# 行号只能抄注入上下文里的 `L<n>:`，而驳回点名的文件（如 IAssTaskRpcService.java）
# 常常没被选进「关键源码」片段，模型看不到源码，就只能省略行号、再被同样的门禁拦下，
# 形成「重跑→同样报错」的死循环。
#
# 所以闭环里要补一环：门禁既然能核出行号不对，也就能算出正确行号。这里按驳回意见里的
# `<文件路径>` + `<接口类.方法>` 在绑定库定位真实行，供反馈注入块直接给出「定位表」——
# 模型只需抄，不必自己读仓库、也不必猜。
# ---------------------------------------------------------------------------

# 驳回意见里的分组形态：`「IAssTaskRpcService.taskCallBack」→ path1（缺行号）、path2（缺行号）`
_FB_GROUP_RE = re.compile(r"「(?P<iface>[^」]+)」\s*(?:→|->)\s*(?P<paths>[^；;。]+)")
# 注释行不算符号命中（接口文件常有示例代码放在注释里）
_COMMENT_LINE_RE = re.compile(r"^\s*(?://|/\*|\*|#)")


def _resolve_with_root(rel: str, roots: List[Path]) -> Tuple[Optional[Path], Optional[Path]]:
    """`_resolve_file` 的变体：同时返回命中的 root，便于给出**仓库内真实相对路径**。"""
    for root in roots:
        fp = _resolve_file(rel, [root])
        if fp is not None:
            return fp, root
    return None, None


def _find_decl_line(lines: List[str], symbol: str) -> Optional[int]:
    """在源码里定位符号声明行：优先 `Class.method(` / `class|interface|enum X`，退化为首次出现。"""
    if not symbol:
        return None
    decl = re.compile(
        r"\b(?:class|interface|enum|record)\s+" + re.escape(symbol) + r"\b"
        r"|\b" + re.escape(symbol) + r"\s*\(")
    loose = re.compile(r"\b" + re.escape(symbol) + r"\b")
    fallback: Optional[int] = None
    for i, raw in enumerate(lines, 1):
        if _COMMENT_LINE_RE.match(raw):
            continue
        if decl.search(raw):
            return i
        if fallback is None and loose.search(raw):
            fallback = i
    return fallback


def evidence_line(path: str, symbol: str, line: int) -> str:
    """把「定位到的真实行」渲染成**整行可复制**的证据串。

    为什么不再让模型自己拼：定位表原先给的是 `Xxx.java（Sym → :14）`，模型要自己
    还原完整相对路径、再把符号挪进括号——两处格式推断，任一步错就又写回「缺行号」。
    这里直接产出最终形态 `证据：<相对路径>:<行号>(<符号>)`，模型只需整行替换。
    """
    return f"证据：{path}:{int(line)}({symbol})"


def ref_snippet(path: str, line: int, bindings: List[Dict[str, Any]],
                ctx: int = 1) -> List[str]:
    """返回定位行前后的源码行（`L<n>: 原文`），供注入块展示。

    只给行号、不给源码时，模型常因为「这段源码没出现在我的上下文里」而不敢照抄，
    又退回不写行号——同一拦截第三轮复现。把真实源码行摆出来，等于让模型亲眼看到，
    与「行号只能抄注入片段」的规则自洽。
    """
    roots = _roots([b for b in (bindings or []) if b and b.get("local_path")])
    if not roots:
        return []
    fp, _root = _resolve_with_root(path, roots)
    if fp is None:
        return []
    try:
        src = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    if not (1 <= line <= len(src)):
        return []
    lo = max(1, line - ctx)
    hi = min(len(src), line + ctx)
    return [f"L{i}: {src[i - 1]}" for i in range(lo, hi + 1)]


def locate_ref_lines(text: str, bindings: List[Dict[str, Any]],
                     max_files: int = 12) -> List[Dict[str, Any]]:
    """从门禁驳回文本里抽取代码引用，并在绑定库定位真实行号。

    返回 `[{"file": 仓库内相对路径, "refs": [{"symbol": 方法/类名, "line": 行号}]}]`；
    定位不到（未 clone / 文件不存在 / 符号找不到）一律不返回该条——宁可少给，
    也不给一个可能错的行号（给错行号比不给更糟：模型会照抄，然后被判「该行无此符号」）。
    """
    binds = [b for b in (bindings or []) if b]
    if not binds or any(not (b.get("local_path") or "") for b in binds):
        return []
    roots = _roots(binds)
    if not roots:
        return []

    out: Dict[str, Dict[str, Any]] = {}
    for grp in _FB_GROUP_RE.finditer(text or ""):
        iface = grp.group("iface") or ""
        # `Class.method` → 方法名；REST 路径 / topic 形态没有方法锚点，只按类声明定位
        mm = re.search(r"\b([A-Z]\w*)\.(\w+)\b", iface)
        iface_cls = mm.group(1) if mm else ""
        method = mm.group(2) if mm else ""
        for rel in dict.fromkeys(_PATH_RE.findall(grp.group("paths") or "")):
            if len(out) >= max_files:
                break
            fp, root = _resolve_with_root(rel, roots)
            if fp is None or root is None:
                continue
            try:
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue
            real_rel = os.path.relpath(str(fp), str(root)).replace("\\", "/")
            # 接口文件用它自己的方法名定位；DTO / 实体等非接口文件用**类名**定位（类声明行）。
            # 这里必须区分：门禁核的是「该行 ±2 行内有没有引用的符号」，DTO 里根本没有
            # 接口方法名，给个方法名会让模型写出「行号对、符号对不上」的引用，照样被拦。
            stem = Path(fp).stem
            is_iface_file = bool(iface_cls) and stem == iface_cls
            symbol = method if (is_iface_file and method) else stem
            line = _find_decl_line(lines, symbol) or _find_decl_line(lines, stem)
            if not line:
                continue
            slot = out.setdefault(real_rel, {"file": real_rel, "refs": []})
            if not any(r["symbol"] == symbol and r["line"] == line for r in slot["refs"]):
                slot["refs"].append({"symbol": symbol, "line": line,
                                     "kind": "method" if symbol == method and is_iface_file
                                     else "class"})
    return list(out.values())


def reset_index_cache() -> None:
    """清空全部索引缓存（测试用）。生产路径请用 `invalidate_bindings`。"""
    _INDEX_CACHE.clear()
    _FILE_MAP_CACHE.clear()


def invalidate_bindings(bindings: Optional[List[Dict[str, Any]]] = None) -> int:
    """让索引缓存失效（构建改码 / 绑定路径变更后调用），返回清掉的 root 数。

    为什么必须显式失效：`_index` / `_file_map` 是**进程级**缓存，缓存的是「仓库里有哪些
    文件」。forge 后端是长驻进程，而 build 阶段会新增文件——不失效的话，这时再跑 research
    或台账准入核验，新建的真实文件会被当成「臆造路径」而拦下，直到重启 8011。这类误判
    只发生在「先构建、后核验」的顺序里，很难复现，但每次发生都是把人真的东西判成假的。

    传 `bindings` 时只清这些绑定库的 root（其它仓库的缓存不受影响，省一次 walk）；
    不传则全清（绑定增删 / 路径未知时用，宁多清一次也不留错）。
    """
    if not bindings:
        reset_index_cache()
        _reset_code_fact_caches()
        return -1
    roots: List[Path] = []
    for b in bindings:
        lp = (b or {}).get("local_path") or ""
        if lp:
            roots.append(Path(lp))
    if not roots:
        # 绑定都还没 clone：无从定位具体 root，保守全清（下次核验自然会重新判「不可核验」）
        reset_index_cache()
        _reset_code_fact_caches()
        return 0
    n = 0
    for root in roots:
        key = str(root)
        for cache in (_INDEX_CACHE, _FILE_MAP_CACHE):
            if cache.pop(key, None) is not None:
                n += 1
    _reset_code_fact_caches(roots)
    return n


def _reset_code_fact_caches(roots: Optional[List[Path]] = None) -> None:
    """清「接口索引」与「漏写反查」的进程级缓存（构建改码 / 绑定变更后调用）。

    这两处缓存都带 TTL（600s），不清也会自愈；但「构建刚加完接口 → 立刻打开台账」
    这 10 分钟里会显示「接口不存在 / 交互漏写」，正是最容易被当成真问题去排查的时刻。
    与证据索引同一个失效入口（本函数），避免出现「一处清了、另一处还挂着旧事实」。

    延迟导入：`endpoints` / `discover` 都依赖 `flow`，模块顶层互相 import 会绕成环。
    """
    from . import discover, endpoints
    if roots is None:
        endpoints._INDEX_CACHE.clear()
        discover.clear_cache()
        return
    for root in roots:
        key = str(root)
        endpoints._INDEX_CACHE.pop(key, None)
        discover._FACT_CACHE.pop(key, None)


def verify_evidence(evidence: List[str],
                    bindings: List[Dict[str, Any]]) -> Dict[str, Any]:
    """校验一条证据里引用的代码，返回 `{checked, missing, found}`。

    两类引用都核（2026-11-24「引用的代码要先验证存在性」）：
      1. 带源码扩展名的相对路径 → `_exists`（完整路径 / 尾部 2 段）；
      2. 纯类名 / 接口符号（Dto/Listener/Controller…）→ 在索引里按**文件名 stem** 核对，
         大小写不敏感。此前纯类名不产生缺失项，于是 `AfterSaleNotifyReqDto` 这种凭空写的
         类名畅通无阻——这正是截图臆造条目里「路径核不到但类名照样写」的口子。

    覆盖去重：某符号若已被同条里一条**核到的真实路径**包含（路径里的文件名就是该类名），
    不再单独核——否则 `.../YeshangCardPayService.java:doPre()` 会被正确地判为已核实路径，
    却因符号名恰好等于文件名而被重复计一次缺失。路径本身核不到时，符号照常独立核。

    库缺失语义：任一绑定库没 clone 时放弃判定（checked=False），避免把属于那个库的真实
    路径/符号误判为不存在。「调研阶段做规划」由 planning_in_research 独立承担。
    `found`（可核实引用数）保留做诊断，但判定不再依赖它（见 fabricated_evidence）。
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

    # 文件名 stem 集合（小写）：纯类名符号按它核对。索引里的路径都是小写 / 分隔。
    stems: Set[str] = set()
    for idx in indexes:
        for p in idx:
            base = p.rsplit("/", 1)[-1]
            stem = base.rsplit(".", 1)[0] if "." in base else base
            if stem:
                stems.add(stem)

    missing: List[str] = []
    found = 0
    for ev in evidence or []:
        raw = ev or ""
        # 先把本条里能核到的路径记下来，用于判断符号是否已被真实路径覆盖
        verified_path_stems: Set[str] = set()
        for cand in {_normalize(m.group(0)) for m in _PATH_RE.finditer(raw)}:
            if not cand:
                continue
            if _exists(cand, roots, indexes):
                found += 1
                base = cand.rsplit("/", 1)[-1].lower()
                verified_path_stems.add(base.rsplit(".", 1)[0] if "." in base else base)
            elif cand not in missing:
                missing.append(cand)
        # 纯类名符号：未被本条已核实路径覆盖的，按 stem 核对
        for m in _CODE_SYMBOL_RE.finditer(raw):
            sym = m.group(0)
            sym_low = sym.lower()
            if sym_low in verified_path_stems:
                continue
            if sym_low in stems:
                found += 1
            elif sym not in missing:
                missing.append(sym)
    return {"checked": True, "missing": missing, "found": found}


def unverifiable_evidence(evidence: List[str],
                          bindings: List[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """`verify_evidence` 的二元组薄封装：`(checked, missing)`。"""
    res = verify_evidence(evidence, bindings)
    return bool(res["checked"]), list(res["missing"])


# 「证据臆造」判据的唯一来源。research 门禁（research.py）与台账入账准入（endpoints.py）
# 必须都调它——曾经两处各写一套「checked + found==0 + 无豁免」，迟早漂移。
# 语义与既有 verify_evidence 一致：checked=False（库没 clone）不判；一条可核实
# 路径都没有才判。
#
# 「引用的代码要先验证存在性」（2026-11-24 二次收紧）：
#   - 过去「未验证」标注是免检令牌（已反转：peer_unresearched 不再改变判定）；
#   - 再过去只要 found>0（有一条真路径）就整体放过——于是本侧真路径 + 对端假路径 / 假类名
#     混在一条里照样入账，截图臆造三连正是这种形态。
#   现在逐条核：任一引用（路径或纯类名符号）核不到即判臆造，与同条里有没有真路径无关。
#   合法写法靠「根本不写核不到的引用」来满足——对端未调研就只写「待对端调研确认」文字，
#   不填具体类名/路径；这类文字不产生引用 token，自然不会被判。
# 保留的两处保护（在调用方，不在这里）：external 准入免降级（外调调用点可能落未注入库）、
# iface_verified=True 免降级（接口本体已双侧命中，证据写歪不改契约事实）。
def fabricated_evidence(evidence: List[str], bindings: List[Dict[str, Any]],
                        peer_unresearched: bool = False) -> List[str]:
    """返回核不到的代码引用（路径或类名符号）列表；不该判时返回空列表。

    - `evidence` 为空（无任何引用）→ 不判，交给「缺少真实代码依据」那道门禁；
    - `checked=False`（有绑定库未 clone）→ 不判，物理上无法核实；
    - 任一引用核不到（missing 非空）→ 判臆造，**与 found 多少、是否标注未调研无关**。
    """
    if not evidence:
        return []
    rec = verify_evidence(evidence, bindings)
    if not rec["checked"]:
        return []
    if rec["missing"]:
        return list(rec["missing"])
    return []


# 行号臆造判据（2026-11-23）：与路径存在性正交的一道独立门禁。
# 调用方把 verify_code_lines 的 bad 列表转成人话；本函数只做单一判定，便于测试与复用。
def fabricated_code_lines(evidence: List[str], bindings: List[Dict[str, Any]],
                          iface: str = "", require_lines: bool = True) -> List[str]:
    """返回行号不合规的引用描述（缺行号 / 越界 / 该行无符号）；不该判返回空列表。"""
    if not evidence or not require_lines:
        return []
    rec = verify_code_lines(evidence, bindings, iface=iface, require_lines=require_lines)
    if not rec["checked"]:
        return []
    return [f"{x['token']}（{x['reason']}）" for x in rec["bad"]]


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
