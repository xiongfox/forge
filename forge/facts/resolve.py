"""候选引用 → 已核验事实：复用 `ledger/evidence.py` 的原语，不另造第二条核验路径。

**清单不是真值源，仓库才是**——所以这里只做「能证明的就钉下来，证明不了的不进清单」：
  - 路径核不到 → 丢弃（臆造候选由 P1 的门禁负责判，物化侧不背这个判断）；
  - 行号越界 / 该行无符号 → 降级为「仅证明文件存在」，并尝试用系统定位到一个真实行号；
  - 有歧义（同名文件多、符号定位不到）→ 宁可不给行号，也不给一个可能错的行号。

批量读文件：同一次解析里同一文件只读一遍（`_read` 缓存），并把单文件行数上限
交给调用方（`max_file_lines`）——超大文件只取前若干行足够定位声明行。
"""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..ledger.evidence import (
    _CODE_LINE_RE,
    _file_map,
    _find_decl_line,
    _index,
    _normalize,
    _resolve_with_root,
    _roots,
    symbol_on_line,
)
from .common import (
    SRC_LEDGER,
    SRC_RESEARCH,
    STATE_VERIFIED,
    TIER_CITABLE,
    TIER_EXISTS,
    fact_key,
    normalize_binding_id,
)

# 定位声明行时最多读多少行（够类/方法声明即可，避免为一个大文件读几兆）
_DECL_SCAN_LINES = 4000


def _system_of(root: Optional[Path], binds: List[Dict[str, Any]]) -> str:
    if root is None:
        return ""
    for b in binds:
        lp = (b or {}).get("local_path") or ""
        if lp and Path(lp) == root:
            return normalize_binding_id(b)
    return ""


class _FileReader:
    """(root, rel) → 行列表 的一次性缓存。"""

    def __init__(self, max_lines: int = _DECL_SCAN_LINES):
        self.max_lines = max_lines
        self._cache: Dict[Tuple[str, str], Optional[List[str]]] = {}
        self._totals: Dict[str, int] = {}

    def read(self, fp: Path) -> Optional[List[str]]:
        """返回该文件前 `max_lines` 行；读不到返回 None（不是空列表，便于区分）。"""
        key = str(fp)
        if key in self._cache:
            return self._cache[key]
        try:
            all_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            self._cache[key] = None
            self._totals[key] = 0
            return None
        self._totals[key] = len(all_lines)
        self._cache[key] = all_lines[: self.max_lines]
        return self._cache[key]

    def total(self, fp: Path) -> int:
        return self._totals.get(str(fp), 0)

    def in_range(self, fp: Path, line: int) -> bool:
        """行号是否落在**真实文件**内：截断扫描后仍要按全文件行数判越界。"""
        return 1 <= line <= self.total(fp)


def _stem_index(indexes: List[set], stems: Dict[str, List[str]]) -> None:
    """索引 → {文件名词干: [相对路径…]}（小写）。多命中即视为歧义。"""
    for idx in indexes:
        for rel in idx:
            base = rel.rsplit("/", 1)[-1]
            stem = base.rsplit(".", 1)[0] if "." in base else base
            if stem:
                stems.setdefault(stem, []).append(rel)


def _pick_symbol(path: str, cand_symbol: str, lines: List[str]) -> Tuple[str, str]:
    """返回 (符号, 类型)：`Class.method` 形态在接口/实现文件里优先用方法名，否则用类名。

    与 `locate_ref_lines` 同一取舍——门禁核的是「该行 ±2 行内有没有该符号」，符号选错
    会让模型照抄一个对不上号的行号。
    """
    stem = Path(path).stem
    raw = (cand_symbol or "").strip()
    # `OrderPayMapper.xml` 会被 `Class.method` 形态切成「成员 = xml」——那是扩展名。
    # 不挡掉就会拿 `<?xml` 那行当声明锚点，把只有存在的资源文件升成「可引用」。
    ext = Path(path).suffix.lstrip(".").lower()
    if raw and "." in raw:
        cls, _, meth = raw.rpartition(".")
        if meth and meth.lower() == ext:
            raw = cls
    if "." in raw:
        cls, _, meth = raw.rpartition(".")
        if cls and cls == stem and meth:
            if _find_decl_line(lines, meth):
                return meth, "method"
        if cls and _find_decl_line(lines, cls):
            return cls, "class"
    if raw and _find_decl_line(lines, raw):
        return raw, ("method" if raw[:1].islower() else "class")
    if stem:
        line_no = _find_decl_line(lines, stem)
        if line_no:
            return stem, "class"
    return "", ""


def resolve_refs(cands: List[Dict[str, Any]],
                 bindings: List[Dict[str, Any]],
                 max_facts: int = 120,
                 src: str = SRC_RESEARCH) -> List[Dict[str, Any]]:
    """把候选引用解析成事实条目（只保留核到的）。

    `cands` 来自 `common.extract_refs`；`bindings` 需带 `local_path`。
    任一绑定库没有本地目录 → 返回空列表（未 clone 时无法排除「那条路径属于那个库」，
    与 `verify_evidence` 的 `checked=False` 同一口径）。
    """
    binds = [b for b in (bindings or []) if b]
    if not binds or any(not (b.get("local_path") or "") for b in binds):
        return []
    roots = _roots(binds)
    if not roots:
        return []
    indexes = [ix for ix in (_index(r) for r in roots) if ix is not None]
    if not indexes:
        return []
    stems: Dict[str, List[str]] = {}
    _stem_index(indexes, stems)
    reader = _FileReader()
    out: Dict[str, Dict[str, Any]] = {}

    def _emit(system: str, real_rel: str, line: Optional[int], symbol: str,
              kind: str, snippet: str) -> None:
        tier = TIER_CITABLE if (line and symbol) else TIER_EXISTS
        key = fact_key(system, real_rel, line if tier == TIER_CITABLE else None,
                       symbol if tier == TIER_CITABLE else "")
        if key in out:
            if tier == TIER_CITABLE and out[key].get("tier") != TIER_CITABLE:
                out[key].update({"tier": tier, "line": line, "symbol": symbol,
                                 "kind": kind, "snippet": snippet})
            return
        out[key] = {"key": key, "system": system, "path": real_rel,
                    "line": line if tier == TIER_CITABLE else None,
                    "symbol": symbol if tier == TIER_CITABLE else "",
                    "kind": kind, "tier": tier, "src": src,
                    "state": STATE_VERIFIED, "snippet": snippet if tier == TIER_CITABLE else ""}

    def _from_file(system: str, fp: Path, root: Path, cand: Dict[str, Any]) -> None:
        real_rel = os.path.relpath(str(fp), str(root)).replace("\\", "/")
        lines = reader.read(fp)
        if lines is None:
            return
        symbol, kind = _pick_symbol(real_rel, cand.get("symbol") or "", lines)
        line = cand.get("line")
        if line:
            line = int(line)
            # 越界、或该行核不到候选符号 → 不能拿这个「行号 + 符号」当可引用事实
            if not reader.in_range(fp, line) or line > len(lines):
                line = None
            elif not _line_ok(lines, line, symbol or Path(real_rel).stem):
                # 优先保住行号：这一行自己声明了别的符号（字段 / 变量 / 方法），
                # 就按该行真实符号写证据，而不是把行号挪去类声明处。
                own = symbol_on_line(lines[line - 1])
                if own and _line_ok(lines, line, own):
                    symbol, kind = own, "class"
                else:
                    line = None
        if not line:
            anchor = symbol or Path(real_rel).stem
            line = _find_decl_line(lines, anchor) if anchor else None
            kind = kind or ("method" if anchor and anchor[:1].islower() else "class")
        snippet = ""
        if line and 1 <= line <= len(lines):
            snippet = lines[line - 1].strip()[:160]
        _emit(system, real_rel, line, symbol, kind or "", snippet)

    for cand in cands or []:
        if len(out) >= max_facts:
            break
        # 传给解析层的是**原样**路径（只做反斜杠与引号清理）：`_normalize` 的
        # `lstrip("./")` 会把 `.../PayAuditHandler.java` 削成 `PayAuditHandler.java`，
        # 于是「作者显式省略中间目录」这个信号在入口就丢了（实测：`_exists` 认、
        # `resolve_refs` 不认，省略号写法的真引用进不了清单）。`_resolve_file` 内部
        # 会自己归一化，并按省略号做唯一同名兜底。
        raw_path = (cand.get("path") or "").strip().strip("`'\" ").replace("\\", "/")
        path = _normalize(raw_path)
        symbol = cand.get("symbol") or ""
        if path:
            fp, root = _resolve_with_root(raw_path, roots)
            if fp is None or root is None:
                continue
            _from_file(_system_of(root, binds), fp, root, cand)
            continue
        if not symbol:
            continue
        # 纯类名：按文件名词干核。多命中（api 与 core 各有一个 OrderService）时
        # 路径无法唯一确定 → 不给 citable，只在**唯一命中**时收录。
        cands_paths: List[Tuple[str, Path, Path]] = []
        low = symbol.lower().rsplit(".", 1)[-1]
        for rel in stems.get(low) or []:
            for root in roots:
                # 索引里的路径是小写的（`_index` 折过大小写），必须换回真实路径：
                # 直接把小写串当相对路径注入，在大小写敏感的 Linux 上会让模型照抄一个
                # 打不开的路径，且门禁的 `_exists` 也核不过。
                fp = _file_map(root).get(rel) or (root / rel)
                if fp.is_file():
                    cands_paths.append((rel, fp, root))
        if len(cands_paths) != 1:
            continue
        rel, fp, root = cands_paths[0]
        _from_file(_system_of(root, binds), fp, root,
                   {"symbol": symbol, "line": None})
    # 稳定排序：可引用在前，其次按系统 + 路径 + 行号
    ordered = sorted(out.values(),
                     key=lambda f: (0 if f["tier"] == TIER_CITABLE else 1,
                                    f["system"], f["path"], f.get("line") or 0))
    return ordered[:max_facts]


def _line_ok(lines: List[str], line: int, symbol: str) -> bool:
    """与产出侧门禁（`verify_code_lines`）**同一条判据**：该行 ±2 行内必须出现符号。

    这里曾放宽为「符号不在窗口内，但该行像真实代码也算通过」。后果是清单里会产出
    「行号 + 符号」自相矛盾的 `citable` 事实（例如把 `TripleMchParamConfig.java:30`
    写成 `(TripleMchParamConfig)`，而第 30 行其实是字段 `tripleMchId`）：提示词要求
    模型「整行照抄清单」，模型照抄后门禁却按严格窗口判「行号对不上这段代码」→
    重跑永远修不完（按下葫芦浮起瓢）。清单只能给门禁会放行的行。
    没有符号的纯路径引用仍沿用「该行是真实代码行」的兜底（与门禁同名分支一致）。
    """
    if line < 1 or line > len(lines):
        return False
    window = lines[max(0, line - 3):line + 2]
    if symbol:
        return any(symbol in ln for ln in window)
    target = lines[line - 1]
    if not target.strip():
        return False
    return bool(_CODE_LINE_RE.search(target))


def facts_from_entries(entries: List[Dict[str, Any]],
                       bindings: List[Dict[str, Any]],
                       max_facts: int = 60) -> Tuple[List[Dict[str, Any]], List[str]]:
    """从契约台账条目里取已核到的一侧代码（③ 层原料）。

    台账条目自带 `evidence` / `entry["id"]`（C-x），但那些 token 可能只是类名。
    这里复用 `resolve_refs` 把类名钉成路径，再补上 `entry_id` / `iface` 供投影引用。
    返回 `(facts, entry_ids)`——`entry_ids` 是**没有**任何代码事实支撑、但本身已确认的
    契约（投影里单独列「只有约定、没有代码」，避免下游以为契约=既有实现）。
    """
    facts: List[Dict[str, Any]] = []
    bare: List[str] = []
    for e in entries or []:
        eid = (e or {}).get("id") or ""
        if not eid:
            continue
        cands = [{"token": t, "path": "", "line": None, "end": None,
                  "symbol": t, "seg": True} for t in (e.get("evidence") or [])[:6]]
        got = resolve_refs(cands, bindings, max_facts=max(1, max_facts - len(facts)),
                           src=SRC_LEDGER)
        if not got:
            bare.append(eid)
            continue
        for f in got:
            f["entry_id"] = eid
            f["iface"] = e.get("iface") or ""
            f["tier_contract"] = True
            facts.append(f)
        if len(facts) >= max_facts:
            break
    return facts, bare


__all__ = ["resolve_refs", "facts_from_entries", "_FileReader"]
