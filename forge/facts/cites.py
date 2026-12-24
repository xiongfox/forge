"""代码引用的「形态完整性」与「代码块出处」判定（纯函数 + 只读文件）。

为什么要单列一层（2026-12-06）
------------------------------
`verify.py` 回答的是「这条引用是不是真的」，它允许「真而不精确」：

  - `Foo.java`（无行号）—— 文件真就计 `listed`，**行号不是必填**；
  - 只写类名 —— 没有可证伪锚点，最多记 `suspect`，不拦；
  - 代码围栏 —— 完全不看，贴一段「看着像」的代码也照样过。

于是产出可以通篇「真文件 + 没行号」，甚至贴一段并不出自该文件的代码而全绿。用户要求的是
**凡引用代码就必须能定位到 文件 / 路径 / 行号，贴出的代码必须真是那个文件那一段**。
本模块只判形态与出处，不重做存在性判定——文件存不存在、行号越不越界、该行有没有符号，
仍是 `verify.py`（`verify_code_lines`）的判据，避免出现第二套「真伪」标准。

三条判据（各自可停用，但判据只有一份）
------------------------------------
1. `no_path`    —— 引用语境里只给类名，没给路径：读者无法定位文件。
2. `no_line`    —— 给了路径没给行号：读者无法定位行。
3. `block_*`    —— 代码围栏缺少出处、出处的文件/行号不成立、或**贴出的首行与文件该行对不上**。

「引用语境」而不是「任何类名」：正文里的「订单服务（OrderService）由支付侧提供」是叙述，
不是引用；把它当引用会逼着每份文档变成代码清单（误杀率极高，且会诱导模型给真类配假行号）。
判定为引用的三种情形：**写出了源码路径**（既然指了文件，就必须给行号）、出现在「证据：」段、
或自带行号（`Foo.java:42` / `FooService:88`）。纯类名且不在证据段的，按提及放过。
"""

import difflib
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .common import SOURCE_EXTS, extract_refs, new_decl_sets
from .verify import _split_symbol, _stems, mask_decision_sections
from ..ledger.evidence import (
    _file_map,
    _find_decl_line,
    _resolve_with_root,
    is_external_symbol,
    repo_defined_names,
    symbol_on_line,
    verify_code_lines,
)

# 代码围栏的语言标记（归一后用于判断「这是不是代码块」）。
# 与 `SOURCE_EXTS` 分开维护但同源：围栏里写的是语言名（java / python / ts），
# 路径里写的是扩展名（.java / .py / .ts）。
_LANG_ALIASES = {
    "java": "java", "kotlin": "kotlin", "kt": "kotlin", "kts": "kotlin",
    "scala": "scala", "groovy": "groovy",
    "py": "python", "python": "python", "python3": "python",
    "ts": "typescript", "typescript": "typescript", "tsx": "typescript",
    "js": "javascript", "javascript": "javascript", "jsx": "javascript",
    "go": "go", "golang": "go", "rb": "ruby", "ruby": "ruby",
    "php": "php", "cs": "csharp", "csharp": "csharp", "c#": "csharp",
    "xml": "xml", "yaml": "yaml", "yml": "yaml", "sql": "sql",
    "properties": "properties", "json": "json",
    "sh": "shell", "bash": "shell", "shell": "shell", "zsh": "shell",
    "proto": "proto", "thrift": "thrift",
}

# 围栏行：``` 或 ~~~，可带语言；允许行尾空白
_FENCE_RE = re.compile(r"^\s{0,3}(?P<mark>`{3,}|~{3,})\s*(?P<lang>[A-Za-z0-9_+#.-]*)\s*$")
# 围栏内首行的「出处注释」形态：`// path:line`、`# path:line`、`<!-- path:line -->`、`* path:line`
_INNER_DECL_RE = re.compile(
    r"^\s*(?://+|#+|/\*+|\*+|<!--|--)\s*(?:出处\s*[:：]\s*)?"
    r"(?P<path>[\w./\\-]+\.(?:%s))(?:\s*[:：]\s*(?P<line>\d{1,6}))?"
    % "|".join(SOURCE_EXTS), re.I)
# 围栏前文里的出处标注：`出处：path:line` / `> 出处：path:line` / `文件：path:line`
_OUTER_DECL_RE = re.compile(
    r"(?:出处|来源|文件|代码来源)\s*[:：]\s*`?(?P<path>[\w./\\-]+\.(?:%s))"
    r"(?:\s*[:：]\s*(?P<line>\d{1,6}))?" % "|".join(SOURCE_EXTS), re.I)
# 裸路径:行号（围栏前文里直接写 `path:42` 也算标了出处）
_BARE_DECL_RE = re.compile(
    r"`?(?P<path>[\w./\\-]+\.(?:%s))\s*[:：]\s*(?P<line>\d{1,6})" % "|".join(SOURCE_EXTS), re.I)

# 出处标注允许出现在围栏上方几行内（中间可隔空行、列表符号、粗体标记）
_OUTER_LOOKBACK = 3

# 内容比对时跳过「没有信息量」的首行：纯括号 / 纯注解 / 空行 / 只有一个词
_TRIVIAL_LINE_RE = re.compile(r"^[\s{}()\[\];,<>/\\*+@#]*$")

# issue 类别 → 人话（前端与 409 反馈都用这张表，不各写一套）
CITE_KINDS: Dict[str, str] = {
    "no_path": "只写了类名 / 文件名，没给仓库内相对路径，无法定位文件",
    "no_line": "给了路径但没给行号，无法定位到具体行",
    "abs_path": "用了本机绝对路径（无法在他人检出中定位，也泄露本机目录）",
    "file_missing": "引用的文件在绑定代码库里不存在（不是「新增」就不能当既有代码引用）",
    "line_out_of_range": "行号超出文件行数",
    "symbol_not_found": "该行附近没有引用里写的类 / 方法（行号对不上这段代码）",
    "line_empty": "该行是空行（行号指向的位置没有代码）",
    "block_uncited": "代码块没有标注出处（围栏上一行或首行注释须写 `相对路径:行号`）",
    "block_file_missing": "代码块标注的文件在绑定代码库里不存在",
    "block_line_out_of_range": "代码块标注的行号超出文件行数",
    "block_mismatch": "代码块贴出的首行在文件该位置附近找不到（贴的不是这段代码）",
    "block_line_drift": "代码块的行号偏移了（贴出的代码在另一行）",
}

_ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/|~[\\/]|\\\\)")

# 清单式行：`- path`、`* path`、`1. path`、表格行 `| path | …`
_LIST_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)]|\|)")


def _explicit_symbol(text: str, token: str) -> str:
    """正文里紧跟在该引用后面的 `（符号）`（`Foo.java:42(create)` 里的 `create`）。

    只有**显式写过**才算锚点：`extract_refs` 在没写括号时会把文件名干填进 `symbol`，
    拿它当锚点会让 `Foo.java:1`（第 1 行当然没有类声明）被判「该行附近无符号」。
    """
    if not token:
        return ""
    m = re.search(re.escape(token) + r"\s*[（(]\s*([A-Za-z_][\w.]{0,60})\s*(?:\(\s*\))?\s*[）)]",
                  text or "")
    return m.group(1) if m else ""


_LINE_TAIL_RE = re.compile(r"\s*[:：]\s*\d{1,6}")
_FULL_PATH_LINE_RE = re.compile(
    r"(?P<path>[\w./\\-]+\.(?:%s))\s*[:：]\s*\d{1,6}" % "|".join(SOURCE_EXTS), re.I)


def _only_on_list_lines(text: str, token: str) -> bool:
    """该 token 是否**只**出现在清单 / 表格行里（→ 是「涉及文件清单」，不是引用某段代码）。

    判定要看「这个候选自身的出现」：同一文件在正文里写成 `path:32(sym)` 时，
    路径子串后面紧跟 `:行号`——那是**另一条**带行号的候选，不能拿来否定清单行里的
    裸路径。旧实现只要 token 在正文任一处出现过就直接返回 False，于是「涉及文件」
    表格行里的路径会被反过来判成缺行号（实测设计稿每份表都被打回）。
    """
    if not token:
        return False
    hit = False
    start = 0
    body = text or ""
    while True:
        idx = body.find(token, start)
        if idx < 0:
            break
        end = idx + len(token)
        # 被更长的 `path:行号` 引用覆盖的出现，不属于这个「裸路径」候选
        if _LINE_TAIL_RE.match(body[end:end + 12]):
            start = end
            continue
        hit = True
        line_start = body.rfind("\n", 0, idx) + 1
        line_end = body.find("\n", idx)
        line = body[line_start: line_end if line_end >= 0 else len(body)]
        if not _LIST_LINE_RE.match(line):
            return False
        start = end
    return hit


def _covered_bare_mention(text: str, token: str) -> bool:
    """裸文件名出现是否只是「提及」：同行已有同名的完整 `相对路径:行号` 证据（或它在清单行）。

    典型形态：`配合 MerchantParamConfigDao.xml（证据：.../mapper/MerchantParamConfigDao.xml:3(...)）`。
    前半句是 prose 里的简称，紧跟的括号已经给出可定位的完整证据；再按「缺路径」拦一次
    只会让模型删掉正常叙述或反复补文件名（重跑永远差一处）。真正只有文件名、同行没有
    完整路径证据的写法（如 `PayClient.java:5`）仍会按 no_path 打回。
    """
    tok = str(token or "").strip()
    if not tok:
        return False
    base = tok.split(":")[0].strip("`'\" ")
    if not re.search(r"\.(?:%s)$" % "|".join(SOURCE_EXTS), base, re.I):
        return False
    base_name = base.replace("\\", "/").rsplit("/", 1)[-1].lower()
    body = text or ""
    start = 0
    hit = False
    while True:
        idx = body.find(tok, start)
        if idx < 0:
            break
        hit = True
        end = idx + len(tok)
        if _LINE_TAIL_RE.match(body[end:end + 12]):
            start = end
            continue
        ls = body.rfind("\n", 0, idx) + 1
        le = body.find("\n", idx)
        line = body[ls: le if le >= 0 else len(body)]
        if _LIST_LINE_RE.match(line):
            start = end
            continue
        covered = False
        for m in _FULL_PATH_LINE_RE.finditer(line):
            p = m.group("path").replace("\\", "/")
            if "/" in p and p.rsplit("/", 1)[-1].lower() == base_name:
                covered = True
                break
        if not covered:
            return False
        start = end
    return hit


def _read_lines(fp: Path) -> List[str]:
    try:
        return fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []


def _real_rel(fp: Path, root: Path) -> str:
    return os.path.relpath(str(fp), str(root)).replace("\\", "/")


def _unique_by_basename(roots: List[Path], base: str) -> Tuple[Optional[Path], Optional[Path]]:
    hits: List[Tuple[Path, Path]] = []
    for root in roots:
        for low, fp in _file_map(root).items():
            if low.rsplit("/", 1)[-1] == str(base or "").lower():
                hits.append((fp, root))
    return hits[0] if len(hits) == 1 else (None, None)


def _suggest_no_line(path: str, explicit_sym: str, fallback_sym: str,
                     roots: List[Path]) -> str:
    """给「给了路径没给行号」找该文件真实声明行 → `证据：path:line(sym)`。"""
    fp, root = _resolve_with_root(path, roots)
    if fp is None or root is None:
        return ""
    lines = _read_lines(fp)
    if not lines:
        return ""
    sym = (explicit_sym or fallback_sym or "").strip().strip("`")
    ext = Path(path).suffix.lstrip(".").lower()
    if sym.lower().endswith("." + ext):
        sym = Path(sym).stem
    if not sym:
        sym = Path(path).stem
    decl = _find_decl_line(lines, sym) or _find_decl_line(lines, Path(path).stem)
    if decl and not sym:
        sym = Path(path).stem
    if not decl:
        return ""
    real = _real_rel(fp, root)
    return f"证据：{real}:{decl}({sym})"


def _suggest_symbol_fix(path: str, line: int, explicit_sym: str,
                        roots: List[Path]) -> str:
    """给「行号在但该行附近无此符号」找可照抄的真实证据。

    优先保留原行号、改写为该行**真正声明的符号**（`TripleMchParamConfig.java:30`
    那行是 `private String tripleMchId;` → `:30(tripleMchId)`）；该行识别不出声明就
    回落到所写符号在文件里的声明行（`MerchantInfoManager` → 类声明行 45）。
    """
    fp, root = _resolve_with_root(path, roots)
    if fp is None or root is None:
        return ""
    lines = _read_lines(fp)
    if not lines or line < 1 or line > len(lines):
        return ""
    real = _real_rel(fp, root)
    own = symbol_on_line(lines[line - 1])
    if own and own != explicit_sym:
        return f"证据：{real}:{line}({own})"
    sym = explicit_sym or Path(path).stem
    decl = _find_decl_line(lines, sym)
    if decl:
        return f"证据：{real}:{decl}({sym})"
    return ""



def is_code_lang(lang: str) -> bool:
    return (lang or "").strip().lower() in _LANG_ALIASES


def _norm_lang(lang: str) -> str:
    return _LANG_ALIASES.get((lang or "").strip().lower(), "")


def _norm_line(s: str) -> str:
    """内容比对用的归一：压空白、去行尾标点差异（`;` / `,` 在跨语言粘贴里常被丢）。"""
    t = re.sub(r"\s+", " ", (s or "").strip())
    return t.rstrip(";,，；")


def scan_fences(text: str) -> List[Dict[str, Any]]:
    """扫描代码围栏，返回 `{lang, start, end, first, decl_path, decl_line, decl_where}`。

    `start` / `end` 是围栏标记所在行号（1 起算，与文档行号一致），`first` 是围栏内
    第一条有信息量的代码行（跳过纯括号 / 空行）。`decl_where`：
      - `"outer"` 出处写在围栏上方（含 `出处：` / 裸 `path:line`）
      - `"inner"` 出处写围栏内首行的注释
      - `""`      没有出处
    """
    lines = (text or "").splitlines()
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(lines):
        m = _FENCE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        mark = m.group("mark")[0]
        lang = _norm_lang(m.group("lang"))
        start = i + 1
        j = i + 1
        while j < len(lines):
            closing = re.match(r"^\s{0,3}(?P<mark>`{3,}|~{3,})\s*$", lines[j])
            if closing and closing.group("mark")[0] == mark:
                break
            j += 1
        body = lines[i + 1:j]
        end = j + 1 if j < len(lines) else len(lines)
        first = next((x.strip() for x in body if not _TRIVIAL_LINE_RE.match(x.strip() or "")), "")
        decl_path, decl_line, where = "", None, ""
        if body:
            im = _INNER_DECL_RE.match(body[0])
            if im:
                decl_path = im.group("path")
                decl_line = int(im.group("line")) if im.group("line") else None
                where = "inner"
                # 出处行本身不算「贴出的代码首行」，否则内容比对永远在比这一行注释
                first = next((x.strip() for x in body[1:] if not _TRIVIAL_LINE_RE.match(x.strip() or "")), "")
        if not where:
            lo = max(0, i - _OUTER_LOOKBACK)
            for k in range(i - 1, lo - 1, -1):
                ctx = lines[k]
                om = _OUTER_DECL_RE.search(ctx)
                if not om:
                    bm = _BARE_DECL_RE.search(ctx)
                    om = bm if bm and bm.group("line") else None
                if om:
                    decl_path = om.group("path")
                    decl_line = int(om.group("line")) if om.group("line") else None
                    where = "outer"
                    break
        out.append({"lang": lang, "start": start, "end": end, "first": first,
                    "decl_path": decl_path, "decl_line": decl_line, "decl_where": where})
        i = j + 1
    return out


def _find_line_near(lines: Sequence[str], want: str, around: int,
                    slack: int) -> Tuple[int, str]:
    """在 `around ± slack` 内找与 `want` 归一后最接近的一行 → `(行号, 归一内容)`；找不到返回 `(0, "")`。"""
    if not want:
        return 0, ""
    target = _norm_line(want)
    if not target:
        return 0, ""
    best = (0.0, 0)
    lo = max(1, around - max(0, slack))
    hi = min(len(lines), around + max(0, slack))
    for n in range(lo, hi + 1):
        cand = _norm_line(lines[n - 1])
        if not cand:
            continue
        if cand == target:
            return n, cand
        ratio = difflib.SequenceMatcher(None, target, cand).ratio()
        if ratio > best[0]:
            best = (ratio, n)
    if best[0] >= 0.8:
        return best[1], _norm_line(lines[best[1] - 1])
    return 0, ""


def _suggest_bare_path(token: str, cand: Dict[str, Any], masked: str,
                       roots: List[Path]) -> str:
    """裸文件名 / 裸类名引用：若绑定库里同名文件唯一，直接给出完整可抄证据。"""
    if not roots:
        return ""
    base = str(token or "").split(":")[0].strip().strip("`'\" ")
    if not base:
        return ""
    # 裸类名（不带扩展名）也按文件名词干找唯一同名文件（Foo → Foo.java）
    fp, root = _unique_by_basename(roots, base)
    if fp is None and "." not in base:
        fp, root = _unique_by_basename(roots, base + ".java")
    if fp is None or root is None:
        return ""
    real = _real_rel(fp, root)
    line = cand.get("line")
    explicit = _explicit_symbol(masked, token)
    if line:
        return _suggest_symbol_fix(real, int(line), explicit or str(cand.get("symbol") or ""), roots)
    return _suggest_no_line(real, explicit, str(cand.get("symbol") or ""), roots)


def _check_fence(f: Dict[str, Any], roots: List[Path], slack: int,
                 require_path: bool) -> Optional[Dict[str, Any]]:
    """单块判定；返回 issue 或 `None`（合格 / 不判定）。"""
    where = f.get("decl_where") or ""
    path = (f.get("decl_path") or "").strip().strip("`")
    line = f.get("decl_line")
    if not where or not path:
        return {"kind": "block_uncited", "token": f"围栏@{f['start']}", "path": path,
                "line": line, "block": f["start"]}
    if _ABS_PATH_RE.match(path):
        return {"kind": "abs_path", "token": path, "path": path, "line": line,
                "block": f["start"]}
    if line is None:
        if require_path:
            return {"kind": "no_line", "token": f"{path}（围栏@{f['start']}）",
                    "path": path, "line": None, "block": f["start"]}
    if not roots:
        return None                     # 仓库不可读：形态已合规，存在性无处可核 → 不判
    fp: Optional[Path] = None
    for root in roots:
        cand = root / path.replace("\\", "/")
        if cand.is_file():
            fp = cand
            break
    if fp is None:
        # 只写文件名时按 basename 兜底找一次，找到就报「路径不够详细」而不是「文件不存在」
        base = path.rsplit("/", 1)[-1]
        hits = [p for root in roots for p in root.rglob(base)]
        if len(hits) == 1:
            fp = hits[0]
        else:
            return {"kind": "block_file_missing", "token": path, "path": path,
                    "line": line, "block": f["start"]}
    try:
        flines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return None
    if line is not None:
        if line < 1 or line > len(flines):
            return {"kind": "block_line_out_of_range", "token": f"{path}:{line}",
                    "path": path, "line": line, "block": f["start"],
                    "detail": f"文件共 {len(flines)} 行"}
        hit, content = _find_line_near(flines, f.get("first") or "", line, slack)
        if hit and hit != line:
            return {"kind": "block_line_drift", "token": f"{path}:{line}",
                    "path": path, "line": line, "block": f["start"],
                    "suggest": f"{path}:{hit}", "detail": content}
        if hit == line:
            return None
        # 位置不对且附近也没有：只提示「贴的不是这段」，不额外报「文件不存在」
        if f.get("first"):
            return {"kind": "block_mismatch", "token": f"{path}:{line}",
                    "path": path, "line": line, "block": f["start"],
                    "detail": (f.get("first") or "")[:120]}
    return None


def _ref_candidates(text: str) -> List[Dict[str, Any]]:
    """哪些抽取结果算「引用」——三条任一成立即可：

      - 带了路径（只要写出源码路径，就是在指文件，必须给行号）；
      - 出现在 `证据：` 段（模型自己声明的「我读过这段代码」）；
      - 自带行号（`PayClient:5`）。

    纯类名且不在证据段的是**叙述提及**，不判——否则每份文档都会被逼成代码清单，
    而且会诱导模型给真类配假行号。
    """
    out: List[Dict[str, Any]] = []
    for c in extract_refs(text):
        if c.get("path") or c.get("seg") or c.get("line"):
            out.append(c)
    return out


def _mask_fence_regions(text: str, fences: List[Dict[str, Any]]) -> str:
    """把每段围栏（含围栏上方找出处的那几行）替换成空行，**保留行号**。

    两个作用：① 围栏里的代码不是「正文引用」，里面的路径字符串不该被判缺行号；
    ② `出处：path` 那一行由围栏判据负责，行内判据不再重复报同一条。
    """
    lines = (text or "").splitlines()
    for f in fences:
        lo = max(0, int(f.get("start") or 1) - 1 - _OUTER_LOOKBACK)
        hi = min(len(lines), int(f.get("end") or f.get("start") or 1))
        for i in range(lo, hi):
            lines[i] = ""
    return "\n".join(lines)


def verify_cites(text: str,
                 bindings: Optional[List[Dict[str, Any]]] = None,
                 *,
                 require_path: bool = True,
                 require_line: bool = True,
                 fences: bool = True,
                 fence_slack: int = 20,
                 max_flag: int = 12) -> Dict[str, Any]:
    """判定引用形态与代码块出处。**从不抛异常**；仓库不可读时只判形态。

    返回 `{checked, skipped, issues, counts, total}`：
      - `checked=False` 表示没判（正文空 / 关掉了全部判据），调用方不得据此拦截；
      - `issues` 每条 `{kind, token, path, line, block?, suggest?, detail?}`，kind 见 `CITE_KINDS`。
    """
    res: Dict[str, Any] = {"checked": False, "skipped": "", "issues": [],
                           "counts": {k: 0 for k in CITE_KINDS}, "total": 0}
    body = text or ""
    if not body.strip():
        res["skipped"] = "no_text"
        return res
    if not (require_path or require_line or fences):
        res["skipped"] = "policy_off"
        return res
    # 新文件路径归一：判断「是否为正文/上游声明为新增的目标」用（与 verify.py 同一口径）
    raw_body = body
    new_paths, new_names = new_decl_sets(raw_body)

    def _is_declared_new(c: Dict[str, Any]) -> bool:
        """该候选是否指向声明为新增的文件 / 类——新建目标还没有行号，形态豁免。"""
        p = str(c.get("path") or "").strip().replace("\\", "/").lstrip("./").lower()
        if p:
            stem = p.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            return p in new_paths or stem in new_names
        sym = str(c.get("symbol") or c.get("token") or "").strip()
        cls = re.split(r"[./]", sym, 1)[0].lower()
        return bool(cls and cls in new_names)

    # 决策留痕区（待确认 / 已确认 / 风险与待办整章）不是本阶段对既有代码的断言，与真伪层
    # 同一豁免边界（`mask_decision_sections`，行数不变）：其中引用的旧条目原文照判会把
    # 已确认项永久卡死——每次重跑都由 reconcile 原样回填，改正文也消不掉。
    body = mask_decision_sections(body)

    roots = [Path(str(b.get("local_path"))) for b in (bindings or [])
             if (b or {}).get("local_path") and Path(str(b["local_path"])).is_dir()]
    local_names = (_stems(roots) | repo_defined_names(roots)) if roots else set()
    issues: List[Dict[str, Any]] = []
    fences_found = scan_fences(body) if fences else []

    # ① 行内引用的形态。先抠掉围栏区（含围栏上方几行出处）：否则「出处：path」这一行会
    # 同时被行内判据和围栏判据各报一次；而围栏里贴的代码常含路径字符串，那些是**代码**，
    # 不是正文引用，抽出来会变成一堆莫名其妙的「缺行号」。
    masked = _mask_fence_regions(body, fences_found) if fences_found else body
    for c in _ref_candidates(masked):
        if _is_declared_new(c):
            continue        # 规划新增的文件 / 类：仓库里本就不该有，不判缺行号 / 不存在
        path = str(c.get("path") or "").strip()
        line = c.get("line")
        token = str(c.get("token") or "").strip()
        if not path:
            if require_path:
                # 外部依赖（任意语言 stdlib / 第三方包 / 内部框架）本就没有仓库内路径：正常引用
                # `Collections.emptyList()` / `JSON.parseObject()` / `requests.post()` 不该被
                # 逼着补「相对路径」。本地已有同名定义时照常要求写路径。
                sym_text = str(c.get("symbol") or c.get("token") or "")
                cls, _m = _split_symbol(sym_text)
                if (not cls or cls not in local_names) and is_external_symbol(sym_text, roots):
                    continue
                if _covered_bare_mention(masked, token):
                    continue
                issue = {"kind": "no_path", "token": token, "path": "",
                         "line": line, "symbol": c.get("symbol") or ""}
                sug = _suggest_bare_path(token, c, masked, roots)
                if sug:
                    issue["suggest"] = sug
                issues.append(issue)
            continue
        if _ABS_PATH_RE.match(path):
            issues.append({"kind": "abs_path", "token": token, "path": path, "line": line})
            continue
        if require_path and "/" not in path.replace("\\", "/"):
            if _covered_bare_mention(masked, token):
                continue
            issue = {"kind": "no_path", "token": token, "path": path,
                     "line": line, "symbol": c.get("symbol") or "",
                     "detail": "只写了文件名，缺目录"}
            sug = _suggest_bare_path(token, c, masked, roots)
            if sug:
                issue["suggest"] = sug
            issues.append(issue)
            continue
        if line is None and require_line:
            # 「涉及文件 / 上下文文件」这类清单（`- path`、表格行）列的是范围，不是「这里有一段
            # 代码」——行号无从谈起。它仍要过存在性判定（`verify.py` 那条管线），只是不按
            # 「引用」要求行号。句子里写到路径却没行号，才是真缺定位。
            if _only_on_list_lines(masked, token):
                continue
            issue = {"kind": "no_line", "token": token, "path": path,
                     "line": None, "symbol": c.get("symbol") or ""}
            sug = _suggest_no_line(path, _explicit_symbol(masked, token),
                                   str(c.get("symbol") or ""), roots)
            if sug:
                issue["suggest"] = sug
            issues.append(issue)

    # ①-b 文件是否存在 / 行号是否成立：**不依赖清单是否物化**。
    # 上面那条「真伪」管线在清单为空时整体不判（怕把「清单没料」当造假），于是刚建需求
    # 或清单未跑时，`path:999` 这种一眼可证伪的写法反而无人过问。存在性与行号是**仓库
    # 层面的事实**，只要仓库读得到就该核——用与台账完全相同的判据（`verify_code_lines`）。
    if roots:
        located = [c for c in _ref_candidates(masked)
                   if c.get("path") and c.get("line")
                   and not _ABS_PATH_RE.match(str(c.get("path") or ""))
                   and not _is_declared_new(c)]
        usable = []
        for c in located:
            path = str(c.get("path") or "").strip()
            token = str(c.get("token") or "").strip()
            # 带行号的引用必须实核符号/越界——不能因为写在 `- ` 列表行里就跳过
            # （旧代码只在这条存在性检查里跳过清单行，符号核验仍照常做；合并循环时
            #  不能把符号核验也一起跳掉，否则正文列表里的错行号会全被放行）。
            fp, _root = _resolve_with_root(path, roots)
            if fp is None:
                issues.append({"kind": "file_missing", "token": token, "path": path,
                               "line": c.get("line")})
                continue
            usable.append(c)
        tokens = []
        meta: Dict[str, Tuple[str, int, str]] = {}
        for c in usable:
            tok = str(c.get("token") or "")
            if not tok:
                continue
            # 只有正文里**显式**写了 `（符号）` 才把符号当锚点。`extract_refs` 在没有括号时
            # 会把文件名干填进 symbol，拿它当锚点会让 `Foo.java:1` 这种合法引用（第 1 行当然
            # 没有 `Foo` 声明）被判「该行无符号」——这是最典型的误杀。
            sym = _explicit_symbol(masked, tok)
            tokens.append(f"{tok}({sym})" if sym else tok)
            meta[tok] = (str(c.get("path") or "").strip(), int(c.get("line") or 0), sym)
        bad = (verify_code_lines(tokens, bindings, require_lines=True).get("bad") or [])
        for row in bad:
            reason = str(row.get("reason") or "")
            kind = ("line_out_of_range" if "越界" in reason
                    else "symbol_not_found" if "无引用符号" in reason
                    else "line_empty" if "空行" in reason
                    else "no_line")
            tok = str(row.get("token") or "")
            issue = {"kind": kind, "token": tok, "path": "", "line": None,
                     "detail": reason}
            if kind == "symbol_not_found" and tok in meta:
                mpath, mline, msym = meta[tok]
                sug = _suggest_symbol_fix(mpath, mline, msym, roots)
                if sug:
                    issue["suggest"] = sug
            issues.append(issue)

    # ② 代码围栏出处
    for f in fences_found:
        if not f.get("lang"):
            continue        # 未标语言的围栏按「示意 / 伪代码」处理：不算代码块（提示词已约定）
        fpath = str(f.get("decl_path") or "").strip().strip("`").replace("\\", "/").lstrip("./").lower()
        if fpath and (fpath in new_paths or
                      fpath.rsplit("/", 1)[-1].rsplit(".", 1)[0] in new_names):
            continue        # 规划新增文件的代码块：文件尚未创建，不判出处存在性
        issue = _check_fence(f, roots, fence_slack, require_line)
        if issue:
            issues.append(issue)

    # 同一 token + 同一 kind 只报一次（正文里同一引用常出现多次）
    seen: set = set()
    deduped: List[Dict[str, Any]] = []
    for it in issues:
        key = (it.get("kind"), it.get("token"), it.get("block"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(it)

    res["checked"] = True
    res["total"] = len(deduped)
    for it in deduped:
        k = str(it.get("kind") or "")
        # 人话文案在这里补齐（`CITE_KINDS` 是唯一来源）：门禁 / 409 / 前端都读 `reason`，
        # 不在各自那层再写一套「缺行号怎么说」。
        it["reason"] = CITE_KINDS.get(k, "")
        res["counts"][k] = int(res["counts"].get(k) or 0) + 1
    if max_flag and len(deduped) > max_flag:
        res["truncated"] = len(deduped) - max_flag
        deduped = deduped[:max_flag]
    res["issues"] = deduped
    if not deduped:
        res["skipped"] = "no_issue"
    return res


__all__ = ["CITE_KINDS", "is_code_lang", "scan_fences", "verify_cites"]
