"""产出正文的「代码引用完整性」判定（三态 + 无法判定，纯函数、可独立测试）。

**要消灭的行为**：plan / design 正文把仓库里不存在的类、方法、行号写成既有代码。
P0 已经把「可抄的真引用」放进提示词，本模块负责事后核对：产出里每一条像代码引用的东西
要么来自清单、要么当场能在仓库核到，否则就是臆造。

三态判据（与 `ledger/evidence.py` 同一口径，不另造存在性判定）：

  - `listed`       引用命中已核验清单（路径 + 行号都对得上）——最可信，不计入任何异常；
  - `fresh_true`   清单里没有，但**当场在仓库核到**——判真。它暴露的是清单漏收
                   （`fact_miss`），不是产出造假，所以不拦确认，只喂 P2 的扩源指标；
  - `fabricated`   清单没有 + 仓库核不到 + 也没声明「新增」——判假，拦确认；
  - `external`     清单与仓库都没有定义，但属于外部依赖类（JDK / 第三方库 / 仓库 import
                   过的内部框架 jar，判据唯一入口 `ledger.evidence.is_external_symbol`）——
                   本地本就核不到，不判假、不进覆盖率分母；
  - `unverifiable` 任一绑定库没有本地目录 / 索引建不起来 / 清单为空——**不判**。

为什么「核不到但没声明新增」才算假：模型写 `新增 PayNotifyClient.java` 时，那个文件本就不
该存在；把规划当作造假，等于逼模型把新建文件写成既有代码来骗过门禁——那就回到原问题。
所以判定前先做**免责遮罩**（`mask_exempt_lines`）：把「新增 / 待代码核对 / 待确认事项」
这些**诚实标注**的行遮掉。遮罩是判据的一部分，不是宽容：它保留的正是我们最想看到的行为。

为什么纯类名也判：实测杜撰最典型的形态不是假路径，而是「真路径 + 假类名/假方法」
（`.../OrderService.java` 真、`OrderService.freezeStock()` 假）。所以**类名一律判**：
`OrderService.freezeStock():88` 这种带行号的成员引用由 `verify_code_lines` 核验「该行附近
有没有这个符号」，判得动；只写类名不写行号的（`RiskGateService.freeze()`）只能判到**类**
这一层——仓库里没有这个类就是造假，与 `verify_evidence` 同一口径。类在、成员没核到且
没行号时（P1-④）：非通用成员名回仓库 grep，搜不到判 `fabricated`，搜得到放行；通用方法名
（get/set/handle 等）搜不到仍记 `suspect`，避免把框架/代理生成的方法误杀。`concept` 粒度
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
    is_external_symbol,
    is_generic_member,
    locate_ref_lines,
    member_declared_in_repo,
    member_owner_open,
    repo_defined_names,
    suggest_paths,
    verify_code_lines,
)
from .common import SOURCE_EXTS, extract_refs, new_decl_sets
from .store import live_facts
from ..stage_constants import heading_core, is_checklist_heading

# 三态 + 不判（`unverifiable` 只用于 skipped 语义，不会进 fabricated 列表）
VERDICT_LISTED = "listed"
VERDICT_TRUE = "fresh_true"
VERDICT_FABRICATED = "fabricated"
VERDICT_UNVERIFIABLE = "unverifiable"

# 免责遮罩：命中这些词的行**不判**。它们都是模型主动承认「这不是既有代码」的写法——
# 判它们假等于惩罚诚实，模型下次会删掉标注而不是改掉引用。
_SELF_DECLARED_RE = re.compile(
    r"新增|新建|待创建|待新增|新写|待实现|待补充|计划|拟|建议(?:新增|新建)"
    r"|待代码核对|需代码核对|代码待核对|待核对|待确认|待验证|尚未|还没有|不存在")
# 注：「建议改造」不再算免责词——改造意味着目标本就存在，写一个仓库里没有的类名
# 不能靠「建议改造」洗白（P0-① 的用例即「建议改造 XxxGhost …」须判假）。
# 真正声明为新增 / 诚实标待核对的，仍只遮紧跟其后的那一个标识符 token。
# 免责词后**紧跟**的具体标识符（路径 / 类名 / 类.成员）：只遮这一个 token。
# 旧实现命中免责词就整行遮空格——同行里没声明的真/假引用连坐免检，
# 模型只要在臆造类旁边写「建议改造」就能把整行洗白（P0-① 逃逸通道）。
_DECL_GAP_RE = re.compile(r"[\s:：`'\"「『（(\[]*")
_DECL_TOKEN_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./\\-]+\.(?:" + "|".join(SOURCE_EXTS) + r")"
    r"(?:\s*[:：]\s*\d{1,6}(?:\s*[-–~至]\s*\d{1,6})?)?"
    r"(?:\s*[（(][A-Za-z_][\w.]{0,60}(?:\(\s*\))?[）)])?)"
    r"|(?P<sym>[A-Z][A-Za-z0-9_]+(?:\.[a-z_][A-Za-z0-9_]*)?(?:\(\s*\))?)",
    re.I)
# 同一句声明里逗号 / 顿号 / 「和与及」并列的后续标识符也算已声明
_DECL_NEXT_RE = re.compile(r"[\s、,，/和与及]*")
# 「风险与待办 / Open Questions」整章不判：那里的条目本就是悬而未决的说法。
# 「待确认事项 / 已确认事项」的判定**必须**走 stage_constants 的唯一判据
# （is_checklist_heading，同 pending / ledger / 待确认章判定同一口径）——2026-12-20 实测：
# 此处曾自写正则且漏了「已确认事项」，用户确认过的旧待确认项（原文引用了当初模型臆造的
# `src/main/java/com/pay/AlipayPayCallbackHandler.java:42`）被归并进「## 已确认事项」后
# 仍被引用门禁判假，**每次带反馈重跑都无法消除**（已确认项由 reconcile 原样回填），
# 确认被永久卡死。决策留痕章不是本阶段对既有代码的断言，一律不判。
_OTHER_EXEMPT_TITLE_RE = re.compile(r"风险与待办|Open Questions", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def _mask_declared_tokens(line: str) -> Tuple[str, int, List[str]]:
    """把一行里「免责词后紧跟的标识符 token」遮成等长空格，其余原样保留。

    返回 `(处理后行, 遮掉的 token 数, token 列表)`。等长遮罩保证 `extract_refs`
    抽到的偏移仍指向原文行号；只遮 token 而不是整行，才能让同行**未声明**的引用
    继续进入判定（P0-①）。
    """
    if not line or not _SELF_DECLARED_RE.search(line):
        return line, 0, []
    chars = list(line)
    tokens: List[str] = []
    n = len(line)
    for m in _SELF_DECLARED_RE.finditer(line):
        pos = m.end()
        while pos < n:
            gap = _DECL_GAP_RE.match(line, pos)
            pos = gap.end() if gap else pos
            tok = _DECL_TOKEN_RE.match(line, pos)
            if not tok:
                break
            start, end = tok.span()
            if not line[start:end].strip():
                break
            for i in range(start, end):
                chars[i] = " "
            tokens.append(line[start:end].strip())
            pos = end
            sep = _DECL_NEXT_RE.match(line, pos)
            if not sep or sep.end() == pos:
                break
            pos = sep.end()
    if not tokens:
        return line, 0, []
    return "".join(chars), len(tokens), tokens


def _mask_sections_detailed(text: str,
                            line_re: Optional[re.Pattern] = None
                            ) -> Tuple[str, int, List[str]]:
    lines = (text or "").split("\n")
    masked = 0
    in_pending = False
    pending_level = 0
    out: List[str] = []
    tokens: List[str] = []
    for ln in lines:
        m = _HEADING_RE.match(ln)
        if m:
            level = len(m.group(1))
            title = m.group(2).strip()
            if in_pending and level <= pending_level:
                in_pending = False
            if is_checklist_heading(title) or _OTHER_EXEMPT_TITLE_RE.search(heading_core(title)):
                in_pending = True
                pending_level = level
        if in_pending:
            out.append(" " * len(ln))
            masked += 1
        elif line_re is not None and line_re.search(ln):
            new_ln, cnt, toks = _mask_declared_tokens(ln)
            if cnt:
                out.append(new_ln)
                masked += 1
                tokens.extend(toks)
            else:
                out.append(ln)
        else:
            out.append(ln)
    return "\n".join(out), masked, tokens


def _mask_sections(text: str, line_re: Optional[re.Pattern] = None) -> Tuple[str, int]:
    """把整章豁免区（待确认 / 已确认 / 风险与待办）遮成等长空格；`line_re` 命中行
    只遮免责词后紧跟的标识符 token（不是整行）。

    等长遮罩（而不是删除）是为了让 `extract_refs` 抽到的偏移量仍与原文一致——
    反馈块要按原行号回指「你正文第几行」。返回 `(遮罩后正文, 被处理行数)`。
    """
    masked, n, _ = _mask_sections_detailed(text, line_re)
    return masked, n


def mask_decision_sections(text: str) -> str:
    """只遮决策留痕章（待确认 / 已确认 / 风险与待办），供形态层（cites.py）共用。

    形态层与真伪层必须同一豁免边界：否则同一段「已确认事项」在真伪层被放过、在形态层
    仍被当正文引用报 `file_missing` / `no_line`，确认照样被卡死。
    """
    return _mask_sections(text)[0]


def _decision_section_text(text: str) -> str:
    """只保留决策留痕章（待确认 / 已确认 / 风险与待办）的行，其余置空。

    主判定仍对整章做遮罩（红线 1：已确认项由 reconcile 原样回填，不能让旧引用阻塞确认）；
    但遮罩不等于静默忽略——本函数把章内原文抽出来，专门做「历史引用」的存在性提示
    （只记 suspect / fact_miss，不进 fabricated，见 `_collect_decision_notes`）。
    """
    lines = (text or "").split("\n")
    in_pending = False
    pending_level = 0
    out: List[str] = []
    for ln in lines:
        m = _HEADING_RE.match(ln)
        if m:
            level = len(m.group(1))
            title = m.group(2).strip()
            if in_pending and level <= pending_level:
                in_pending = False
            if is_checklist_heading(title) or _OTHER_EXEMPT_TITLE_RE.search(heading_core(title)):
                in_pending = True
                pending_level = level
        out.append(ln if in_pending else "")
    return "\n".join(out)


def mask_exempt_lines(text: str) -> Tuple[str, int]:
    """遮掉「自我声明为新增/待核对」的行与整章决策留痕区，返回 `(遮罩后正文, 被遮行数)`。"""
    return _mask_sections(text, _SELF_DECLARED_RE)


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
    # 类名转小写（与 fact_classes / fact_symbols 的归一口径一致）；成员保留原大小写，
    # 供仓库 grep / 通用名判定用（`saveAfterSaleLack` 与 `saveaftersalelack` 不同）。
    return parts[0].lower(), (parts[-1] if len(parts) > 1 else "")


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


def _member_verdict(member: str, cls: str, roots: List[Any],
                    fact_symbols: Set[str], granularity: str) -> Tuple[str, str]:
    """类已核到、成员没核到时的细分（P1-④）。返回 `(status, detail)`。

    - `ok`：成员已在清单核到 / 回仓库 grep 到了 —— 正常放行；
    - `generic`：通用方法名（get/set/handle 等）未搜到 —— 只记 suspect，防误杀；
    - `open`：非通用名没搜到，但 owner 用 Lombok 等注解处理器或声明了继承 ——
      成员可能由编译期生成 / 藏在依赖 jar 里，源码查不到不等于臆造，降级 suspect；
    - `missing`：非通用名、owner 封闭且绑定仓库源码里搜不到 —— 判 fabricated。
    """
    if granularity != "symbol" or not member or member.lower() in fact_symbols:
        return "ok", ""
    if is_generic_member(member):
        return "generic", ""
    if member_declared_in_repo(member, roots, owner=cls):
        return "ok", ""
    opened = member_owner_open(cls, roots)
    if opened:
        return "open", opened
    return "missing", ""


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


def _collect_decision_notes(res: Dict[str, Any], counts: Dict[str, int],
                            body: str, roots: List[Any], local_names: Set[str],
                            by_path: Dict[str, Dict[str, Any]],
                            fact_classes: Set[str], fact_symbols: Set[str],
                            declared_new: Set[str], declared_new_cls: Set[str]) -> None:
    """P0-②：决策留痕章里的代码引用不做**阻断**判定，但不能静默忽略。

    已确认项会由 reconcile 原样回填，判定若照常拦（fabricated / cites）会让确认永久
    卡死（红线 1）；可若整章彻底不看，模型把臆造类塞进 `- [ ]` 待确认项就能绕过门禁。
    折中口径：章内引用走「历史引用」提示通道——仓库核不到的只记 `suspect`
    （带 `historical: True`），可行但不在事实清单里的记 `fact_miss`，**绝不进 fabricated**。
    """
    text = _decision_section_text(body)
    if not text.strip():
        return
    seen: Set[Any] = set()
    for c in extract_refs(text):
        path = _norm_rel(c.get("path") or "")
        sym = str(c.get("symbol") or "").strip()
        line = c.get("line")
        if path:
            if path in declared_new or (
                    path.rsplit("/", 1)[-1].rsplit(".", 1)[0] in declared_new_cls):
                continue
            base = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            if by_path.get(path) is not None:
                if base:
                    seen.add(("cls", base.lower()))
                continue
            fp, _root = _resolve_with_root(path, roots)
            if fp is not None:
                if base:
                    seen.add(("cls", base.lower()))
                continue
            key = ("path", path.lower())
            if key in seen:
                continue
            seen.add(key)
            if base:
                seen.add(("cls", base.lower()))
            counts["suspect"] += 1
            res["suspect"].append({
                "token": c.get("token") or path, "path": path, "line": line,
                "symbol": sym, "historical": True,
                "reason": "历史引用（决策留痕章）：路径在绑定的代码库中不存在，"
                          "仅提示不拦确认"})
            continue
        cls, member = _split_symbol(sym)
        if not cls or cls in declared_new_cls:
            continue
        if is_external_symbol(sym, roots):
            continue        # 外部依赖（任意语言 stdlib / 第三方包）：本地无定义，不报「不存在」
        if ("cls", cls) in seen:
            continue
        if cls in fact_classes or cls in local_names:
            seen.add(("cls", cls))
            if member and member.lower() not in fact_symbols:
                counts["suspect"] += 1
                res["suspect"].append({
                    "token": c.get("token") or sym, "path": "", "line": line,
                    "symbol": sym, "historical": True,
                    "reason": "历史引用（决策留痕章）：类在仓库中存在，但成员未核到，"
                              "仅提示不拦确认"})
            continue
        seen.add(("cls", cls))
        counts["suspect"] += 1
        res["suspect"].append({
            "token": c.get("token") or sym, "path": "", "line": line,
            "symbol": sym, "historical": True,
            "reason": f"历史引用（决策留痕章）：类名 {sym.split('.')[0]} "
                      "在绑定的代码库中不存在，仅提示不拦确认"})


def verify_doc_references(text: str,
                          bindings: List[Dict[str, Any]],
                          facts: List[Dict[str, Any]],
                          granularity: str = "symbol",
                          codebase_id: str = None,
                          min_facts: int = 1,
                          max_flag: int = 12) -> Dict[str, Any]:
    """判定产出正文里的代码引用。返回结构化结论，**从不抛异常**（读不到仓库只是不判）。

    `{checked, verdict, skipped, counts, fabricated, fact_miss, suspect, external, coverage, total}`：
    - `checked=False` 时 `skipped` 说明原因（`no_text` / `no_repo` / `empty_facts`），
      调用方据此**不拦确认**——宁可不判，不可误杀；
    - `fabricated` 是判假明细（`{token, path, line, symbol, reason, suggest}`）；
    - `fact_miss` 是「仓库核到但清单没有」→ 清单漏收，喂扩源，不算造假；
    - `external` 是「清单与仓库都没有定义，但属于外部依赖类（JDK / 第三方 / 内部框架 jar）」
      → 本地本就核不到，不判假、不进覆盖率分母；
    - `coverage = listed / (listed + fresh_true + fabricated)`：清单到底有没有在起作用。
    """
    counts = {VERDICT_LISTED: 0, VERDICT_TRUE: 0, VERDICT_FABRICATED: 0,
              "suspect": 0, "exempt": 0, "external": 0}
    res: Dict[str, Any] = {"checked": False, "verdict": VERDICT_UNVERIFIABLE,
                           "skipped": "", "counts": counts, "fabricated": [],
                           "fact_miss": [], "suspect": [], "external": [], "coverage": None,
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

    masked, masked_lines, exempt_tokens = _mask_sections_detailed(body, _SELF_DECLARED_RE)
    res["masked_lines"] = masked_lines
    by_path = _fact_index(live, codebase_id)
    stems = _stems(roots)
    # 本地符号存在性的完整口径：文件名词干 + 源码里真实定义的类型/函数名。后者补的是
    # 「类名不等于文件名」的语言（Python `pay_service.py` 里的 `PayService`、TS 一个
    # 文件多个 export、Go 同包多文件）——只按词干判会把真类误杀成臆造。
    local_names = stems | repo_defined_names(roots)
    bases = basename_counts(roots)      # 「省略号歧义」措辞 + 同名类歧义判据
    # 按文件名词干统计同名源码文件数（小写）：>1 说明光写类名无法唯一定位（P1-③）
    stem_counts: Dict[str, int] = {}
    for _name, _cnt in bases.items():
        _stem, _dot, _ext = _name.rpartition(".")
        if _dot and _ext.lower() in SOURCE_EXTS:
            stem_counts[_stem] = stem_counts.get(_stem, 0) + _cnt
    # 清单里出现过的类名 = 清单文件的文件名干。纯类名引用靠它区分「抄自清单」与
    # 「自己 grep 到的真类」——前者不计任何异常，后者是清单漏收（`fact_miss`）。
    # 清单里出现过的类名 = 清单文件的文件名干。纯类名引用靠它区分「抄自清单」与
    # 「自己 grep 到的真类」——前者不计任何异常，后者是清单漏收（`fact_miss`）。
    # 同时记录同名类在清单里出现几次：仓库跨包同名（>1）时，若清单里恰好只有一条
    # 同名条目，清单本身已把类唯一定位，沿用旧口径放行（防多模块仓库纯类名全降 suspect）。
    fact_stem_counts: Dict[str, int] = {}
    for _p in by_path:
        _stem = _p.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if _stem:
            fact_stem_counts[_stem] = fact_stem_counts.get(_stem, 0) + 1
    fact_classes = set(fact_stem_counts)
    fact_symbols: Set[str] = set()
    for row in by_path.values():
        fact_symbols |= row["symbols"]

    # ④ 层「上游声明为新增」的目标：本产出声明的新增文件 / 类也算（new_decls 由来源产出折来）。
    # 从**未遮罩**的正文里抽：遮罩正好把「新增 X.java」这些行抹平，若拿遮罩后文本抽，
    # `exempt` 永远是 0——门禁虽然不判它，反馈里却报不出「这几条是你声明过新增的」。
    # 抽取口径与形态层（cites.py）共用 `common.new_decl_sets`：设计稿把新增文件写成
    # `**新增响应 VO**：path（新增）` / `path —— 新增…（新增）` / `改动：[新建独立文件]`，
    # 旧 `extract_new_decls` 只认「新增+紧邻路径」，这些规范写法全漏（2026-12-20 实测：
    # 设计稿 `TripleMchParamPageVO.java` 被真伪层判路径不存在、形态层判缺行号）。
    declared_new, declared_new_cls = new_decl_sets(body)
    counts["exempt"] = max(len(declared_new), len(exempt_tokens))

    cands = extract_refs(masked)
    res["total"] = len(cands)
    _collect_decision_notes(res, counts, body, roots, local_names, by_path,
                            fact_classes, fact_symbols, declared_new,
                            declared_new_cls)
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

    # 同一类名可能在正文里先以路径形态、再以 `Class.member()` 形态出现：路径那条已判假时
    # 不要再为成员重复记一次（`_merge_symbol_refs` 只合并无路径候选，不跨路径）
    fake_classes: Set[str] = set()
    for c in judged_cands:
        path = _norm_rel(c.get("path") or "")
        as_written = str(c.get("path") or "").strip() or path
        sym = str(c.get("symbol") or "").strip()
        line = c.get("line")
        if path and (path in declared_new or
                     path.rsplit("/", 1)[-1].rsplit(".", 1)[0] in declared_new_cls):
            continue        # 作者自己声明过新增（按路径或按类名），免责计数已在上面记过
        if path:
            row = by_path.get(path)
            if row is None:
                fp, root = _resolve_with_root(c.get("path") or "", roots)
                if fp is None:
                    _flag_fabricated(res, counts, c, as_written, sym, line,
                                     path_miss_reason(as_written, bases))
                    fake_classes.add(path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
                    continue
                # 仓库有、清单没有：路径为真。行号再单独核一次
                real = _real_rel(fp, root)
                if line and bad_lines.get(c["token"]):
                    _flag_fabricated(res, counts, c, real, sym, line,
                                     bad_lines[c["token"]])
                    fake_classes.add(path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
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
                    fake_classes.add(path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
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
        if cls in declared_new_cls:
            continue        # 本文已声明为新增的类，按纯类名提及不判假
        if cls not in fact_classes and cls not in local_names and is_external_symbol(sym, roots):
            # 外部依赖（任意语言的 stdlib / 第三方包 / 内部框架 jar）：本地仓库本就没有定义
            # （清单和仓库都核不到），也没有可核的源码行号/成员；不计 fabricated，也不进
            # 覆盖率分母。必须先确认「本地确实没有」：仓库里真有同名类/定义时照常按既有判定走。
            counts["external"] += 1
            res["external"].append({
                "token": c.get("token") or sym, "path": "", "line": line, "symbol": sym,
                "reason": "外部依赖（stdlib / 第三方包 / 内部框架）：本地仓库无定义，不判臆造"})
            continue
        if line and bad_lines.get(c["token"]):
            # 光类名带行号（`AfterSaleNotifyReqDto:42`）：行号本身就是可证伪锚点，先按行号定罪
            _flag_fabricated(res, counts, c, "", sym, line, bad_lines[c["token"]])
            continue
        if c.get("covered"):
            # 该类名正文里已按**路径**判过一次，不再计一次类级结论；这里只补路径
            # 引用没声明的成员（`OrderService.java:5` 证明文件真，`freeze()` 仍须另核）
            if cls in fake_classes:
                continue
            _mv, _mv_detail = _member_verdict(member, cls, roots, fact_symbols, granularity)
            if _mv == "missing":
                _flag_fabricated(res, counts, c, "", sym, line,
                                 f"类 {cls} 已核到，但成员 {member} 在绑定代码库中不存在")
                fake_classes.add(cls)
            elif _mv in ("generic", "open"):
                counts["suspect"] += 1
                res["suspect"].append({
                    "token": c["token"], "path": "", "line": line, "symbol": sym,
                    "reason": ("类已按路径核到，但该成员未在清单/行号上核验——"
                               "引用它时须自行给出真实行号")
                    if _mv == "generic" else
                    (f"类已按路径核到，但成员 {member} 源码未核到（{_mv_detail}），"
                     "无法证伪——仅提示，引用它时请补真实行号")})
            continue
        in_facts = cls in fact_classes
        if not in_facts and cls not in local_names:
            if granularity != "symbol":
                # concept 粒度只校路径存在性：规划阶段写概念名不该被按符号定罪
                counts["suspect"] += 1
                res["suspect"].append({"token": c["token"], "path": "", "symbol": sym,
                                       "reason": "无路径且清单/仓库都核不到（concept 粒度不判假）"})
                continue
            _flag_fabricated(
                res, counts, c, "", sym, line,
                f"类名 {sym.split('.')[0]} 在绑定的代码库中不存在"
                "（若为拟新建类，请写明「新增 Xxx类」；若为改造既有类，请改用仓库中真实存在的类名）")
            fake_classes.add(cls)
            continue
        # P1-③：仓库里存在同名文件，但同名文件 >1（跨包重名）——光写类名定位不到唯一实现，
        # 不能按 listed / fresh_true 放行；降级为 suspect 并提示补完整相对路径（路径+行号）。
        # 唯一同名维持原口径，避免误杀合法纯类名提及。
        _hits = stem_counts.get(cls, 0)
        # 清单里恰好只有一条同名条目时，引用的就是这个被清单核过的类——多模块仓库
        # 另有一个同名文件不构成歧义，不降级（否则多模块常见纯类名提及全变 suspect）。
        if _hits > 1 and fact_stem_counts.get(cls, 0) != 1:
            counts["suspect"] += 1
            res["suspect"].append({
                "token": c["token"], "path": "", "line": line, "symbol": sym,
                "reason": f"仓库有 {_hits} 个同名类 {sym.split('.')[0]}，无法唯一定位"
                          "——请改写为「完整相对路径:行号」"})
            continue
        _mv, _mv_detail = _member_verdict(member, cls, roots, fact_symbols, granularity)
        if _mv == "missing":
            # P1-④：真类 + 假方法且无行号 —— 旧实现只记 suspect 放行；回仓库 grep 不到
            # 非通用成员名即判假（行号存在时上面的 bad_lines 早已覆盖这一形态）。
            _flag_fabricated(res, counts, c, "", sym, line,
                             f"类 {cls} 在仓库中核到，但成员 {member} 在绑定代码库中不存在")
            fake_classes.add(cls)
            continue
        if not in_facts:
            counts[VERDICT_TRUE] += 1
            res["fact_miss"].append({"token": c["token"], "path": "", "line": line,
                                     "symbol": sym,
                                     "reason": "仓库里能按文件名核到，但清单没收录该类"})
        else:
            counts[VERDICT_LISTED] += 1
        if _mv in ("generic", "open"):
            # 通用方法名未搜到 / owner 归属开放（Lombok 生成、继承父类）：无行号即无
            # 可证伪锚点，只提示不拦（误杀保护，见模块 docstring）
            counts["suspect"] += 1
            res["suspect"].append({
                "token": c["token"], "path": "", "line": line, "symbol": sym,
                "reason": ("类核到了，但成员未在清单/行号上核验——引用它时须自行给出真实行号")
                if _mv == "generic" else
                (f"类 {cls} 核到了，但成员 {member} 源码未核到（{_mv_detail}），"
                 "无法证伪——仅提示，引用它时请补真实行号")})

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
    if max_flag and len(res["external"]) > max_flag:
        res["external"] = res["external"][:max_flag]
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
           "mask_decision_sections", "basename_counts", "path_miss_reason",
           "VERDICT_LISTED", "VERDICT_TRUE", "VERDICT_FABRICATED", "VERDICT_UNVERIFIABLE"]
