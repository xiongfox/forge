#!/usr/bin/env python3
"""把真实需求台账导出成**脱敏**的准确性黄金集（离线，不连库、不调模型）。

用法
----
    # 1) 先从 API 取一份需求台账（或从库里导出成同结构 JSON）
    #    GET /api/requirements/{id}/interaction-ledger  → 至少含 entries / removed_history
    # 2) 脱敏导出
    python scripts/export_ledger_corpus.py --in ledger-a.json ledger-b.json \
        --out tests/accuracy/corpus/exported.json

输入格式（两者都接受）
----------------------
  - `{"entries": [...], "removed_history": [...], "requirement": {...}}`
  - 上面这种对象的列表

脱敏口径（进开源基线的前提，见项目红线「开源同步」）
--------------------------------------------------
  - 系统名 / 绑定 id → `S1`、`S2`…（同一份输入内一致）
  - 条目 id → `C-1`…（按原顺序重排，丢掉真实编号）
  - 证据里的相对路径 → `repo/<n>/<文件名>`（保留文件名，因为类名/文件名是判定特征）
  - 正文里的 `com.xxx` / `com/xxx` 包路径 → `pkg.<n>`
  - 需求名 / 需求 id / 操作人 / 分支名 / 绝对路径 全部丢弃
  - 只保留「判定需要的字段」：iface / detail / details / 方向 / status / 证据文件名

为什么保留文件名与接口名：黄金集要能复现判定（`same_iface` / 规则表 / 归并打分），
把类名也抹掉就只能测「两个空串是否相等」，毫无价值。文件名本身不含业务机密。
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# 源码文件名（可带 :行号）：脱敏时只留**文件名**——类名是判定特征，目录不是
_SRC_FILE_RE = re.compile(
    r"[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql|properties)"
    r"(?::\d+(?:[-–~至]\d+)?)?", re.I)
_PKG_RE = re.compile(r"\b(?:com|cn|net|org)(?:[./][A-Za-z0-9_]+){2,}\b")
_KEEP_FIELDS = ("iface", "detail", "details", "direction", "status", "version",
                "caller", "callee", "pair", "systems", "code_sides", "iface_verified")


class _Mapper:
    """系统名 / 路径段的稳定占位（同一输入内一致，跨输入也不同源）。"""

    def __init__(self) -> None:
        self.sys: Dict[str, str] = {}
        self.paths: Dict[str, str] = {}
        self.pkgs: Dict[str, str] = {}

    def system(self, raw: str) -> str:
        if not raw:
            return ""
        if raw not in self.sys:
            self.sys[raw] = f"S{len(self.sys) + 1}"
        return self.sys[raw]

    def path(self, raw: str) -> str:
        m = _SRC_FILE_RE.search(raw or "")
        name = (m.group(0) if m else (raw or "").strip()).split("/")[-1].split("\\")[-1]
        name = name.split(":")[0]
        if not name:
            return ""
        if name not in self.paths:
            self.paths[name] = f"repo/{len(self.paths) + 1}/{name}"
        return self.paths[name]

    def text(self, raw: str) -> str:
        """正文脱敏：系统名 → S<n>；源码路径 → repo/<n>/<文件名>；包路径 → pkg<n>。"""
        s = raw or ""
        for real, ph in sorted(self.sys.items(), key=lambda kv: -len(kv[0])):
            s = s.replace(real, ph)
        # 顺序：先整条源码路径（会被包路径正则切碎），再包路径
        s = _SRC_FILE_RE.sub(lambda m: self.path(m.group(0)), s)
        s = _PKG_RE.sub(lambda m: self._pkg(m.group(0)), s)
        return s

    def _pkg(self, raw: str) -> str:
        if raw not in self.pkgs:
            self.pkgs[raw] = f"pkg{len(self.pkgs) + 1}"
        return self.pkgs[raw]


def _clean_entry(e: Dict[str, Any], m: _Mapper, idx: int) -> Dict[str, Any]:
    # 先把这一条里出现的系统名全部登记（占位按首次出现顺序固定）：
    # 正文里的「订单系统 → 支付系统」也要被替换掉，否则系统名会从 detail 里漏出去。
    for side in (e.get("details") or {}):
        m.system(side)
    for key in ("caller", "callee"):
        m.system(e.get(key) or "")
    for x in (e.get("systems") or []) + (e.get("pair") or []):
        m.system(x or "")
    out: Dict[str, Any] = {"id": f"C-{idx}"}
    for k in _KEEP_FIELDS:
        v = e.get(k)
        if v in (None, "", [], {}):
            continue
        if k == "details" and isinstance(v, dict):
            out[k] = {m.system(side): m.text(txt) for side, txt in v.items() if txt}
        elif k == "systems" and isinstance(v, list):
            out[k] = [m.system(x) for x in v]
        elif k == "pair" and isinstance(v, list):
            out[k] = [m.system(x) for x in v]
        elif k in ("caller", "callee"):
            out[k] = m.system(v) if v else ""
        elif k == "code_sides" and isinstance(v, dict):
            out[k] = {m.system(sid): [m.path(p) for p in (paths or [])]
                      for sid, paths in v.items()}
        elif k in ("evidence",) and isinstance(v, list):
            out[k] = [m.path(p) for p in v]
        else:
            out[k] = m.text(v) if isinstance(v, str) else v
    # 证据只留文件名（路径已脱敏）：丢失目录不丢类名，判定特征仍在
    ev = e.get("evidence") or []
    if ev:
        out["evidence"] = [m.path(p) for p in ev]
    return out


def _labels(e: Dict[str, Any]) -> List[str]:
    """现成的人工标签（不另做标注工具）：confirmed / edited / removed / conflict。"""
    out: List[str] = []
    if (e.get("status") or "") == "confirmed":
        out.append("confirmed")
    if e.get("edited_by"):
        out.append("edited")
    if (e.get("status") or "") == "conflict":
        out.append("conflict")
    if e.get("verdict_history"):
        out.append("deny_corrected")
    return out


def export(payloads: List[Dict[str, Any]], limit: int = 200) -> Dict[str, Any]:
    """把若干份需求台账导出成一份脱敏黄金集（纯函数，便于测试）。"""
    m = _Mapper()
    cases: List[Dict[str, Any]] = []
    for payload in payloads:
        entries = payload.get("entries") or []
        removed = payload.get("removed_history") or []
        picked = [e for e in entries if e.get("iface") or e.get("detail")][:limit]
        if not picked and not removed:
            continue
        cases.append({
            "source": "exported",
            "entries": [_clean_entry(e, m, i + 1) for i, e in enumerate(picked)],
            "removed": [
                {"iface": m.text(r.get("iface") or ""),
                 "fingerprint": "fp" if r.get("fingerprint") else ""}
                for r in removed[:limit]
            ],
            "labels": {
                e.get("id") or f"C-{i + 1}": _labels(e)
                for i, e in enumerate(picked) if _labels(e)
            },
        })
    return {
        "version": 1,
        "note": "由 scripts/export_ledger_corpus.py 从真实需求台账导出并脱敏；"
                "只保留判定所需字段，系统名 / 路径 / 需求名均已占位化。",
        "system_count": len(m.sys),
        "cases": cases,
    }


def load_inputs(paths: List[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw in paths:
        data = json.loads(Path(raw).read_text(encoding="utf-8"))
        if isinstance(data, list):
            out.extend([x for x in data if isinstance(x, dict)])
        elif isinstance(data, dict):
            out.append(data)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="导出脱敏的台账准确性黄金集")
    ap.add_argument("--in", dest="inputs", nargs="+", required=True, help="API / 库导出的 JSON")
    ap.add_argument("--out", default="tests/accuracy/corpus/exported.json")
    ap.add_argument("--limit", type=int, default=200, help="每份需求最多导出多少条")
    args = ap.parse_args(argv)
    payloads = load_inputs(args.inputs)
    corpus = export(payloads, limit=args.limit)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(corpus, ensure_ascii=False, indent=2), encoding="utf-8")
    n = sum(len(c["entries"]) for c in corpus["cases"])
    print(f"已导出 {len(corpus['cases'])} 份需求 / {n} 条条目 → {out}")
    print(f"脱敏：{corpus['system_count']} 个系统名已占位化。**进基线前请人工扫一眼正文**。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
