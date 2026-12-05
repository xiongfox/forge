"""产出正文的「代码引用完整性」判定（三态 + 无法判定，纯函数、可独立测试）。

**要消灭的行为**：plan / design 正文把仓库里不存在的类、方法、行号写成既有代码。
P0 已经把「可抄的真引用」放进提示词，本模块负责事后核对：产出里每一条像代码引用的东西
要么来自清单、要么当场能在仓库核到，否则就是臆造。

三态判据（与 `ledger/evidence.py` 同一口径，不另造存在性判定）：

  - `listed`       引用命中已核验清单（路径 + 行号都对得上）——最可信，不计入任何异常；
  - `fresh_true`   清单里没有，但**当场在仓库核到**——判真。它暴露的是清单漏收
                   （`fact_miss`），不是产出造假，所以不拦确认，只喂 P2 的扩源指标；
  - `fabricated`   清单没有 + 仓库核不到 + 也没声明「新增」——判假，拦确认；
  - `unverifiable` 任一绑定库没有本地目录 / 索引建不起来 / 清单为空——**不判**。

为什么「核不到但没声明新增」才算假：模型写 `新增 PayNotifyClient.java` 时，那个文件本就不
该存在；把规划当作造假，等于逼模型把新建文件写成既有代码来骗过门禁——那就回到原问题。
所以判定前先做**免责遮罩**（`mask_exempt_lines`）：把「新增 / 待代码核对 / 待确认事项」
这些**诚实标注**的行遮掉。遮罩是判据的一部分，不是宽容：它保留的正是我们最想看到的行为。

为什么纯类名也判：实测杜撰最典型的形态不是假路径，而是「真路径 + 假类名/假方法」
（`.../OrderService.java` 真、`OrderService.freezeStock()` 假）。所以**类名一律判**：
`OrderService.freezeStock():88` 这种带行号的成员引用由 `verify_code_lines` 核验「该行附近
有没有这个符号」，判得动；只写类名不写行号的（`RiskGateService.freeze()`）只能判到**类**
这一层——仓库里没有这个类就是造假，与 `verify_evidence` 同一口径。类在、成员没核到，
记 `suspect` 不记 `fabricated`：**没有行号就没有可证伪的锚点**，硬判等于把「我没查到」
说成「你在编」，模型为了过门禁会给真类配一个假行号——那比现在更糟。`concept` 粒度
（plan 常写概念）连类名都不判假，只校路径存在，避免把业务口径的比喻当造假。
"""

import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from ..ledger.evidence import (
    _index,
    _normalize,
    _resolve_with_root,
    _roots,
    locate_ref_lines,
    suggest_paths,
    verify_code_lines,
)
from .common import SOURCE_EXTS, extract_new_decls, extract_refs
from .store import live_facts

# 三态 + 不判（`unverifiable` 只用于 skipped 语义，不会进 fabricated 列表）
VERDICT_LISTED = "listed"
VERDICT_TRUE = "fresh_true"
VERDICT_FABRICATED = "fabricated"
VERDICT_UNVERIFIABLE = "unverifiable"

# 免责遮罩：命中这些词的行**不判**。它们都是模型主动承认「这不是既有代码」的写法——
# 判它们假等于惩罚诚实，模型下次会删掉标注而不是改掉引用。
_SELF_DECLARED_RE = re.compile(
    r"新增|新建|待创建|待新增|新写|待实现|待补充|计划|拟|建议(?:新增|新建|改造)"
    r"|待代码核对|需代码核对|代码待核对|待核对|待确认|待验证|尚未|还没有|不存在")
# 「待确认事项 / 已确认事项」整章不判：那里的条目本就是悬而未决的说法
_PENDING_HEADING_RE = re.compile(r"^#{1,6}\s*(?:[^\n]*?)?(?:待确认事项|未决事项|风险与待办|Open Questions)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+")


def mask_exempt_lines(text: str) -> Tuple[str, int]:
    """把「自我声明为新增/待核对」的行与待确认整章遮成等长空格。

    等长遮罩（而不是删除）是为了让 `extract_refs` 抽到的偏移量仍与原文一致——
    反馈块要按原行号回指「你正文第几行」。返回 `(遮罩后正文, 被遮行数)`。
    """
    lines = (text or "").split("\n")
    masked = 0
    in_pending = False
    pending_level = 0
    out: List[str] = []
    for ln in lines:
        m = _HEADING_RE.match(ln)
        if m:
            level = len(m.group(1))
            if in_pending and level <= pending_level:
                in_pending = False
            if _PENDING_HEADING_RE.match(ln):
                in_pending = True
                pending_level = level
        if _SELF_DECLARED_RE.search(ln) or in_pending:
            out.append(" " * len(ln))
            masked += 1
        else:
            out.append(ln)
    return "\n".join(out), masked


def _norm_rel(p: str) -> str:
    return _normalize(p or "").lower().rstrip(")）]】，,。;；")


def _fact_index(facts: List[Dict[str, Any]],
                codebase_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """清单 → {归一路径: {"lines": {行号…}, "symbols": {符号…}, "tiers": {层…}}}。"""
    idx: Dict[str, Dict[str, Any]] = {}
    for f in live_facts(facts):
        path = _norm_rel(f.get("path") or "")
        if not path:
            continue
        if codebase_id and str(f.get("system") or "") not in ("", str(codebase_id)):
            continue
        row = idx.setdefault(path, {"lines": set(), "symbols": set(), "tiers": set()})
        row["tiers"].add(str(f.get("tier") or ""))
        if f.get("line"):
            row["lines"].add(int(f["line"]))
        for sym in (f.get("symbol") or "").split("."):
            if sym.strip():
                row["symbols"].add(sym.strip().lower())
    return idx


def _split_symbol(sym: str) -> Tuple[str, str]:
    """把符号形态拆成（类名，成员）。都不是类名时返回 `("", "")`——那条不判。

    两处必须在此纠正，否则都会造出假阳性：
      - `PayClient.java` 被 `_MEMBER_RE` 切成「类 PayClient + 成员 java」。末段是源码
        扩展名时按**文件名**理解（口径与 `common.SOURCE_EXTS` 同源）；
      - `order.paid` 这类小写词是 topic / 配置键，不是类名（`verify_code_lines` 里为
        同一个坑写过注释）。类名段不是 Java 风格大写开头的，整条不判。
    """
    parts = [p for p in re.split(r"[./]", str(sym or "").strip().strip("`()（）:：，,")) if p]
    if parts and parts[-1].lower() in SOURCE_EXTS:
        parts = parts[:-1]
    if not parts or not parts[0][:1].isupper():
        return "", ""
    return parts[0].lower(), (parts[-1].lower() if len(parts) > 1 else "")


def _merge_symbol_refs(cands: List[Dict[str, Any]],
                       covered: Set[str]) -> List[Dict[str, Any]]:
    """同类名的多条抽取并成一条，并标出「该类已被本文某条路径引用覆盖」。

    两个方向都会出错，所以要同时处理：
      - 不合并 → `_SYMBOL_RE` 的 `RiskGateService` 与 `_MEMBER_RE` 的
        `RiskGateService.freeze(` 各计一次，一次臆造占掉两个 `max_flag` 名额；
      - 一律丢弃重复 → 「真路径 + 假方法」这条**最该抓的**形态被连坐删掉。
    所以合并时把成员与行号**继承**到同一条上（信息不丢），只在不提供任何新声明
    （既无成员又无行号）且路径引用已判过该类时，才真正丢弃这条。
    """
    out: List[Dict[str, Any]] = []
    at: Dict[str, int] = {}
    for c in cands:
        if c.get("path"):
            out.append(c)
            continue
        sym = str(c.get("symbol") or "").strip()
        cls, member = _split_symbol(sym)
        if not cls:
            continue
        tok = c.get("token") or sym
        if cls in at:
            e = out[at[cls]]
            if member and not _split_symbol(str(e.get("symbol") or ""))[1]:
                e["symbol"], e["token"] = sym, tok
            if c.get("line") and not e.get("line"):
                e["line"], e["token"] = c["line"], tok
            continue
        at[cls] = len(out)
        out.append({"token": tok, "path": "", "line": c.get("line"), "symbol": sym,
                    "covered": cls in covered})
    def _keep(e: Dict[str, Any]) -> bool:
        if e.get("path") or not e.get("covered"):
            return True
        return bool(e.get("line")) or bool(_split_symbol(str(e.get("symbol") or ""))[1])

    return [e for e in out if _keep(e)]


def _stems(roots: List[Any]) -> Set[str]:
    """仓库里的文件名词干（小写）——纯类名引用的存在性判据（与 `verify_evidence` 同源）。"""
    out: Set[str] = set()
    for root in roots:
        for rel in (_index(root) or set()):
            base = rel.rsplit("/", 1)[-1]
            out.add(base.rsplit(".", 1)[0] if "." in base else base)
    return out


def basename_counts(roots: List[Any]) -> Dict[str, int]:
    """{文件名（含扩展名，小写）: 仓库里的同名文件数}——只为把「省略号歧义」说清楚。

    键必须小写：`path_miss_reason` 把作者原写法小写化后查它。此前按磁盘原名记键，
    而 Java 文件名首字母大写，于是仓库里两份同名文件时这句歧义提示永远查不中、
    回落成「不存在」——措辞本身在误导作者去重跑，而不是改写路径。
    """
    out: Dict[str, int] = {}
    for root in roots:
        for rel in (_index(root) or set()):
            base = rel.rsplit("/", 1)[-1].lower()
            out[base] = out.get(base, 0) + 1
    return out


def path_miss_reason(as_written: str, bases: Dict[str, int]) -> str:
    """路径核不到时的判假措辞：省略号歧义要单独说，别一律写成「不存在」。

    `.../PayAuditHandler.java` 在仓库里有两份同名文件时，`_resolve_file` 会**刻意**拒绝
    挑一个（宁缺毋滥）。此时告诉作者「路径不存在」是错的——他会重跑、再写一遍同样的
    省略号；告诉他「写完整相对路径」才是可执行动作。

    只写文件名（`OrderService.java`）走的是同一套「同名唯一」口径，歧义措辞也同源：
    它确实是仓库里的类，只是这一句没法确定是哪一个。
    """
    segs = [p for p in str(as_written or "").lower().replace("\\", "/").split("/") if p]
    base = segs[-1] if segs else ""
    dup = bases.get(base, 0)
    if any(p in ("...", "…", "..") for p in segs) and dup > 1:
        return (f"省略号路径在仓库里命中 {bases[base]} 个同名文件，无法唯一定位"
                "——请改写完整相对路径")
    if len(segs) == 1 and dup > 1:
        return (f"仓库里有 {dup} 个同名文件，无法唯一定位——请改写完整相对路径")
    return "路径在绑定的代码库中不存在"


def verify_doc_references(text: str,
                          bindings: List[Dict[str, Any]],
                          facts: List[Dict[str, Any]],
                          granularity: str = "symbol",
                          codebase_id: str = None,
                          min_facts: int = 1,
                          max_flag: int = 12) -> Dict[str, Any]:
    """判定产出正文里的代码引用。返回结构化结论，**从不抛异常**（读不到仓库只是不判）。

    `{checked, verdict, skipped, counts, fabricated, fact_miss, suspect, coverage, total}`：
    - `checked=False` 时 `skipped` 说明原因（`no_text` / `no_repo` / `empty_facts`），
      调用方据此**不拦确认**——宁可不判，不可误杀；
    - `fabricated` 是判假明细（`{token, path, line, symbol, reason, suggest}`）；
    - `fact_miss` 是「仓库核到但清单没有」→ 清单漏收，喂扩源，不算造假；
    - `coverage = listed / (listed + fresh_true + fabricated)`：清单到底有没有在起作用。
    """
    counts = {VERDICT_LISTED: 0, VERDICT_TRUE: 0, VERDICT_FABRICATED: 0,
              "suspect": 0, "exempt": 0}
    res: Dict[str, Any] = {"checked": False, "verdict": VERDICT_UNVERIFIABLE,
                           "skipped": "", "counts": counts, "fabricated": [],
                           "fact_miss": [], "suspect": [], "coverage": None,
                           "total": 0, "masked_lines": 0}

    binds = [b for b in (bindings or []) if b]
    # 任一绑定库未 clone：无法排除「那条引用属于那个库」→ 整体不判（与 verify_evidence 同律）
    if not binds or any(not (b.get("local_path") or "") for b in binds):
        res["skipped"] = "no_repo"
        return res
    roots = _roots(binds)
    if not roots:
        res["skipped"] = "no_repo"
        return res
    indexes = [ix for ix in (_index(r) for r in roots) if ix is not None]
    if not indexes:
        res["skipped"] = "index_unavailable"
        return res
    live = [f for f in live_facts(facts) if f]
    if codebase_id:
        live = [f for f in live if str(f.get("system") or "") in ("", str(codebase_id))]
    if len(live) < max(0, int(min_facts or 0)):
        # 空清单不足以证明产出在编造（可能只是没跑过物化）→ 不判，交给「清单未物化」提示
        res["skipped"] = "empty_facts"
        return res
    body = text or ""
    if not body.strip():
        res["skipped"] = "no_text"
        return res

    masked, masked_lines = mask_exempt_lines(body)
    res["masked_lines"] = masked_lines
    by_path = _fact_index(live, codebase_id)
    stems = _stems(roots)
    bases = basename_counts(roots)      # 只为「省略号歧义」这句措辞，不参与判据
    # 清单里出现过的类名 = 清单文件的文件名干。纯类名引用靠它区分「抄自清单」与
    # 「自己 grep 到的真类」——前者不计任何异常，后者是清单漏收（`fact_miss`）。
    fact_classes = {p.rsplit("/", 1)[-1].rsplit(".", 1)[0] for p in by_path} - {""}
    fact_symbols: Set[str] = set()
    for row in by_path.values():
        fact_symbols |= row["symbols"]

    # ④ 层「上游声明为新增」的目标：本产出没有的声明也算（new_decls 由来源产出折来）
    # 从**未遮罩**的正文里抽：遮罩正好把「新增 X.java」这些行抹平，若拿遮罩后文本抽，
    # `exempt` 永远是 0——门禁虽然不判它，反馈里却报不出「这几条是你声明过新增的」。
    # `_NEW_DECL_RE` 要求声明与路径同现，所以抽到的每条本身就是正文里的引用，直接计数；
    # 正文别处再**不带声明地**引用同一个路径时走循环里的免责分支，不重复计。
    declared_new = {_norm_rel(p) for p in (extract_new_decls(body) or [])} - {""}
    counts["exempt"] = len(declared_new)

    cands = extract_refs(masked)
    res["total"] = len(cands)
    if not cands:
        res["checked"] = True
        res["verdict"] = "none"
        res["skipped"] = "no_refs"
        return res
    judged_cands = _merge_symbol_refs(cands, {
        _norm_rel(str(c.get("path") or "")).rsplit("/", 1)[-1].rsplit(".", 1)[0]
        for c in cands if c.get("path")})

    # 带行号的一律先批量核行号（路径引用与「光类名:行号」都支持，与台账同一判据）
    line_tokens = [c["token"] for c in judged_cands if c.get("line")]
    bad_lines = {x["token"]: x["reason"] for x in
                 (verify_code_lines(line_tokens, binds, require_lines=True).get("bad") or [])}

    exempted: Set[str] = set()
    for c in judged_cands:
        path = _norm_rel(c.get("path") or "")
        as_written = str(c.get("path") or "").strip() or path
        sym = str(c.get("symbol") or "").strip()
        line = c.get("line")
        if path and path in declared_new:
            continue        # 作者自己声明过新增，免责计数已在上面记过
        if path:
            row = by_path.get(path)
            if row is None:
                fp, root = _resolve_with_root(c.get("path") or "", roots)
                if fp is None:
                    _flag_fabricated(res, counts, c, as_written, sym, line,
                                     path_miss_reason(as_written, bases))
                    continue
                # 仓库有、清单没有：路径为真。行号再单独核一次
                real = _real_rel(fp, root)
                if line and bad_lines.get(c["token"]):
                    _flag_fabricated(res, counts, c, real, sym, line,
                                     bad_lines[c["token"]])
                    continue
                counts[VERDICT_TRUE] += 1
                res["fact_miss"].append({"token": c["token"], "path": real,
                                         "line": line, "symbol": sym,
                                         "reason": "仓库核到，但不在事实清单里（建议扩源）"})
                continue
            # 命中清单：行号必须是该文件清单里核过的行，否则仍要回仓重核
            if line and row["lines"] and line not in row["lines"]:
                if bad_lines.get(c["token"]):
                    _flag_fabricated(res, counts, c, as_written, sym, line,
                                     bad_lines[c["token"]],
                                     {"fact_lines": sorted(row["lines"])[:6]})
                    continue
                counts[VERDICT_TRUE] += 1
                res["fact_miss"].append({"token": c["token"], "path": path, "line": line,
                                         "symbol": sym,
                                         "reason": "文件在清单里，但该行号未被清单核验（算新增引用）"})
                continue
            counts[VERDICT_LISTED] += 1
            continue
        # 纯类名 / 方法引用（无路径）
        cls, member = _split_symbol(sym)
        if not cls:
            continue
        if line and bad_lines.get(c["token"]):
            # 光类名带行号（`AfterSaleNotifyReqDto:42`）：行号本身就是可证伪锚点，先按行号定罪
            _flag_fabricated(res, counts, c, "", sym, line, bad_lines[c["token"]])
            continue
        if c.get("covered"):
            # 该类名正文里已按**路径**判过一次，不再计一次类级结论；这里只补路径
            # 引用没声明的成员（`OrderService.java:5` 证明文件真，`freeze()` 仍须另核）
            if member and member not in fact_symbols and granularity == "symbol":
                counts["suspect"] += 1
                res["suspect"].append({"token": c["token"], "path": "", "line": line,
                                       "symbol": sym,
                                       "reason": "类已按路径核到，但该成员未在清单/行号上核验——"
                                                 "引用它时须自行给出真实行号"})
            continue
        in_facts = cls in fact_classes
        if not in_facts and cls not in stems:
            if granularity != "symbol":
                # concept 粒度只校路径存在性：规划阶段写概念名不该被按符号定罪
                counts["suspect"] += 1
                res["suspect"].append({"token": c["token"], "path": "", "symbol": sym,
                                       "reason": "无路径且清单/仓库都核不到（concept 粒度不判假）"})
                continue
            _flag_fabricated(res, counts, c, "", sym, line,
                             f"类名 {sym.split('.')[0]} 在绑定的代码库中不存在")
            continue
        if not in_facts:
            counts[VERDICT_TRUE] += 1
            res["fact_miss"].append({"token": c["token"], "path": "", "line": line,
                                     "symbol": sym,
                                     "reason": "仓库里能按文件名核到，但清单没收录该类"})
        else:
            counts[VERDICT_LISTED] += 1
        if member and member not in fact_symbols and granularity == "symbol":
            # 类真、成员没核到：无行号即无可证伪锚点，只提示不拦（见模块 docstring）
            counts["suspect"] += 1
            res["suspect"].append({"token": c["token"], "path": "", "line": line,
                                   "symbol": sym,
                                   "reason": "类核到了，但成员未在清单/行号上核验——引用它时须自行给出真实行号"})

    res["checked"] = True
    judged = counts[VERDICT_LISTED] + counts[VERDICT_TRUE] + counts[VERDICT_FABRICATED]
    res["coverage"] = (round(counts[VERDICT_LISTED] / judged, 4) if judged else None)
    res["verdict"] = (VERDICT_FABRICATED if res["fabricated"]
                      else VERDICT_TRUE if counts[VERDICT_TRUE]
                      else VERDICT_LISTED if counts[VERDICT_LISTED] else "none")
    # 明细只回指最近的若干条：反馈块本身不能撑爆提示词（判据不变，只是展示上限）
    if max_flag and len(res["fabricated"]) > max_flag:
        res["truncated"] = len(res["fabricated"]) - max_flag
        res["fabricated"] = res["fabricated"][:max_flag]
    else:
        res["truncated"] = 0
    if max_flag and len(res["fact_miss"]) > max_flag:
        res["fact_miss"] = res["fact_miss"][:max_flag]
    if max_flag and len(res["suspect"]) > max_flag:
        res["suspect"] = res["suspect"][:max_flag]
    return res


def _real_rel(fp, root) -> str:
    return os.path.relpath(str(fp), str(root)).replace("\\", "/")


def _flag_fabricated(res: Dict[str, Any], counts: Dict[str, int], cand: Dict[str, Any],
                     path: str, symbol: str, line: Optional[int], reason: str,
                     extra: Optional[Dict[str, Any]] = None) -> None:
    """登记一条臆造引用；真实替代由 `attach_suggestions` 在确实要报错时才补。"""
    counts[VERDICT_FABRICATED] += 1
    item = {"token": (cand or {}).get("token") or path or symbol,
            "path": path, "line": line, "symbol": symbol, "reason": reason}
    item.update(extra or {})
    res["fabricated"].append(item)


def attach_suggestions(res: Dict[str, Any], bindings: List[Dict[str, Any]],
                      limit: int = 2) -> Dict[str, Any]:
    """为判假条目补「真实替代」：相近路径（`suggest_paths`）+ 同名符号的真实行号。

    单独一步（而不是在判定里做）：这两件事都要再扫仓库，而门禁只在确实要报错时才需要
    它们——`fabricated` 为空时完全不必付这个代价。
    """
    items = res.get("fabricated") or []
    if not items:
        return res
    # 只给「路径本身核不到」的条目找相近路径：文件在、行号错的条目，给出同名路径
    # 是噪声（模型只会照抄一遍自己已经写对的路径），它们要的是 `fact_lines`。
    missing = [i["path"] for i in items if i.get("path") and not i.get("fact_lines")]
    hints = suggest_paths(missing, bindings, limit=limit) if missing else {}
    # `locate_ref_lines` 只认「「iface」→ paths」这一种句式（它是为台账驳回意见写的）。
    # 这里按同一句式喂，复用它的定位能力——另写一套「按类名找行号」就是第二条核验路径，
    # 两套口径迟早给出不同行号，而那正是本机制要消灭的东西。
    lines = []
    for i in items:
        iface = i.get("symbol") or (i.get("path") or "").rsplit("/", 1)[-1]
        if iface and i.get("path"):
            lines.append(f"「{iface}」→ {i['path']}")
    located = locate_ref_lines("\n".join(lines), bindings)
    by_file = {(str(l.get("file") or "").rsplit("/", 1)[-1]): l for l in located}
    for i in items:
        sug = [p for p in (hints.get(i.get("path") or "") or []) if p]
        if sug:
            i["suggest_path"] = sug
        base = (i.get("path") or "").rsplit("/", 1)[-1]
        hit = by_file.get(base)
        if hit and hit.get("refs"):
            r = hit["refs"][0]
            i["suggest_line"] = r.get("line")
            i["suggest_symbol"] = r.get("symbol")
    return res


__all__ = ["verify_doc_references", "attach_suggestions", "mask_exempt_lines",
           "basename_counts", "path_miss_reason",
           "VERDICT_LISTED", "VERDICT_TRUE", "VERDICT_FABRICATED", "VERDICT_UNVERIFIABLE"]
