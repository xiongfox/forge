"""`{code_facts}` 投影块：分层渲染 + 整块摘除。

投影是**读侧派生**：不入库、不是确认面。三条硬约束：

1. 某层没有条目时该层连标题都不输出——模板里只放占位符，残留标题会诱导模型
   编内容去填满它（这正是本改造要消灭的行为）。
2. ④ 层（声明新增）刻意不给 `[F-x]` 可引用编号：它不是事实，只是「应按此路径新建」
   的约定。给它 ID 等于允许产出写「证据：新增文件:1」来自证既有性。
3. 预算按层配额，但 **① 层优先吃满**：先按各自配额渲染，②③④ 没用完的额度
   回头补给 ①。② 层少几条只是少点提示，① 层被挤掉才会把模型推回自己编行号。
   有预算路径（P2-⑤）进一步把 ① 的初始配额从 60% 提到 75%、条数上限从 80 提到
   160，让需求相关的真实类尽量塞进可引用层；无预算（budget=None）路径保持原样。
"""

from typing import Any, Dict, List, Optional, Tuple

from .common import (
    FACTS_HEADING,
    FACTS_TAIL,
    FACTS_TAIL_ANCHOR,
    FACT_REF_RE,
    TIER_CITABLE,
    TIER_CONTRACT,
    TIER_EXISTS,
    TIER_NEW,
    _FACTS_HEADING_RE,
    binding_short_name,
    clip,
)
from .store import live_facts

# 各层字符配额（占本块总预算的比例；④ 的余量留给 ①）
# 无预算（budget=None）路径保持旧常量不变，保证向后兼容。
TIER_BUDGET_RATIO = {TIER_CITABLE: 0.60, TIER_EXISTS: 0.15,
                     TIER_CONTRACT: 0.10, TIER_NEW: 0.05}
# 有预算路径的 ① 层优先级（P2-⑤）：压缩 ②③④ 的初始配额给可引用层，同时放宽条数上限，
# 让需求相关的真实类尽量进 ① 层——① 层被挤掉会把模型推回自己编行号/编类名。
BUDGET_TIER_BUDGET_RATIO = {TIER_CITABLE: 0.75, TIER_EXISTS: 0.10,
                            TIER_CONTRACT: 0.10, TIER_NEW: 0.05}
BUDGET_CITABLE_ITEM_CAP = 160
# 无预算上限（窗口足够大）时各层条数上限：清单本身也要有界
TIER_ITEM_CAP = {TIER_CITABLE: 80, TIER_EXISTS: 40, TIER_CONTRACT: 30, TIER_NEW: 12}
TIER_HEAD = {
    TIER_CITABLE: "① 可直接引用（路径 + 行号 + 符号均已核验，写「证据：」只能从这里抄）",
    TIER_EXISTS: "② 仅证明文件存在（无行号锚点；要引用它先 grep 取行号，取不到就只写类名并标「待代码核对」）",
    TIER_CONTRACT: "③ 跨系统契约锚点（已确认的约定，不是既有代码；括号里的 C-x 指向契约台账）",
    TIER_NEW: "④ 上游已声明为新增的目标（仓库中本不存在，须按此路径新建，不得写成既有代码证据）",
}
# 渲染 / 配额顺序；① 排在最前（先吃配额），回填时也是它拿剩余额度
TIER_SEQUENCE = (TIER_CITABLE, TIER_EXISTS, TIER_CONTRACT, TIER_NEW)
_TRUNC_MARK = "…（本层已达上下文预算上限，其余略；清单里没有不代表文件不存在，请 grep 核对）"


def render_facts_projection(facts: List[Dict[str, Any]],
                            bindings: List[Dict[str, Any]] = None,
                            budget_chars: Optional[int] = None,
                            codebase_id: str = None,
                            new_decls: Optional[List[str]] = None,
                            contract_only: Optional[List[Dict[str, Any]]] = None) -> str:
    """渲染投影块；无事实且无新增声明 → 空串（该节在提示词里彻底消失）。

    `codebase_id` 给定时只投影该系统的条目（单系统运行的常态）；跨多个系统时按系统
    分组，避免模型把 A 库的路径写进 B 库的改造点。
    `contract_only` 是「台账里已确认、但代码侧钉不出事实」的契约（③ 层）：它们必须
    显式标成约定而非既有代码，否则下游会把「双方谈好了」读成「代码里已经有了」。
    """
    items = live_facts(facts or [])
    if codebase_id:
        items = [f for f in items if (f or {}).get("system") == codebase_id]
    news = [str(n) for n in (new_decls or []) if n]
    bare = [c for c in (contract_only or []) if (c or {}).get("id")]
    if not items and not news and not bare:
        return ""
    # 上游正文里声明的新增目标折成 ④ 层条目（无 ID、不参与门禁，只给路径规范）
    items = items + [{"id": "", "system": codebase_id or "", "path": n,
                      "tier": TIER_NEW, "state": "verified"} for n in news]

    names = {(b or {}).get("id") or "": (binding_short_name(b) or (b or {}).get("id") or "")
             for b in (bindings or []) if b}
    systems = sorted({(f.get("system") or "") for f in items})
    # 只有一个系统时不写「系统 X：」——那行纯属噪音，且单库需求是常态
    show_sys = len(systems) > 1

    budget = int(budget_chars) if budget_chars and budget_chars > 0 else None

    def _render(tier: str, cap: Optional[int], item_cap: int) -> Tuple[List[str], int]:
        return _tier_block(tier, items, systems, names if show_sys else {},
                           cap, item_cap)

    blocks: Dict[str, Tuple[List[str], int]] = {}
    item_caps = dict(TIER_ITEM_CAP)
    if budget is None:
        # 无预算路径：配额/上限与旧版完全一致（向后兼容）
        caps = {t: None for t in TIER_SEQUENCE}
    else:
        # 有预算路径：① 层拿更大初始配额与更高条数上限（P2-⑤），②③④ 相应让出配额
        caps = {t: int(budget * BUDGET_TIER_BUDGET_RATIO[t]) for t in TIER_SEQUENCE}
        item_caps[TIER_CITABLE] = BUDGET_CITABLE_ITEM_CAP
    spent = 0
    for tier in TIER_SEQUENCE:
        blocks[tier] = _render(tier, caps[tier], item_caps[tier])
        spent += blocks[tier][1]
    if budget is not None:
        # ① 层回填：把 ②③④ 没用完的额度（再留 10% 余量）交给可引用层
        extra = int((budget - spent) * 0.9)
        if extra > 0:
            blocks[TIER_CITABLE] = _render(
                TIER_CITABLE, caps[TIER_CITABLE] + extra, item_caps[TIER_CITABLE])

    lines = [FACTS_HEADING, ""]
    any_body = False
    for tier in TIER_SEQUENCE:
        body = blocks.get(tier, ([], 0))[0]
        if not body:
            continue
        lines += body
        any_body = True
    # ③ 的「只有约定、没有代码」部分单独成块：这类契约若不与代码事实并列标出，
    # 下游会把「双方谈好了」读成「代码里已经有了」，然后照着不存在的端点施工。
    if bare:
        cap = caps.get(TIER_CONTRACT)
        c_lines, _ = _contract_block(bare, cap)
        if c_lines:
            lines += c_lines
            any_body = True
    if not any_body:
        return ""
    lines.append(FACTS_TAIL)
    return "\n".join(lines) + "\n"


def _contract_block(bare: List[Dict[str, Any]],
                    char_cap: Optional[int]) -> Tuple[List[str], int]:
    head = f"## {TIER_HEAD[TIER_CONTRACT]}"
    out: List[str] = [head, ""]
    cost = len(head) + 2
    shown = 0
    for c in bare[: TIER_ITEM_CAP[TIER_CONTRACT]]:
        eid = str(c.get("id") or "")
        iface = clip(str(c.get("iface") or ""), 60)
        line = f"- [{eid}] {iface}" if iface else f"- [{eid}]"
        line += "（代码侧未核到实现：按约定施工，不得写成既有代码证据）"
        if char_cap is not None and shown and cost + len(line) + 1 > char_cap:
            out.append(f"- …（{len(bare) - shown} 条同类契约略）")
            return out, cost + 24
        out.append(line)
        cost += len(line) + 1
        shown += 1
    if not shown:
        return [], 0
    out.append("")
    return out, cost


def _tier_block(tier: str, items: List[Dict[str, Any]], systems: List[str],
                names: Dict[str, str], char_cap: Optional[int],
                item_cap: int) -> Tuple[List[str], int]:
    rows = [f for f in items if (f or {}).get("tier") == tier]
    if not rows:
        return [], 0
    if tier == TIER_NEW:
        return _new_block([f.get("path") or f.get("symbol") or "" for f in rows], char_cap)
    head = f"## {TIER_HEAD[tier]}"
    out: List[str] = [head, ""]
    cost = len(head) + 2
    shown = 0
    indent = "  " if names else ""
    for sys_id in systems:
        sys_rows = [f for f in rows if (f.get("system") or "") == sys_id]
        if not sys_rows:
            continue
        if names:
            label = names.get(sys_id) or sys_id or "未标注系统"
            line = f"- 系统 {label}："
            out.append(line)
            cost += len(line) + 1
        for f in sys_rows:
            line = f"{indent}- {_line_of(f, tier)}"
            if f.get("entry_id"):
                line += f"（契约 {f['entry_id']}"
                if f.get("iface"):
                    line += f"：{clip(f['iface'], 40)}"
                line += "）"
            n = len(line) + 1
            if char_cap is not None and shown and cost + n > char_cap:
                out.append(f"{indent}- {_TRUNC_MARK}")
                return out, cost + len(_TRUNC_MARK) + 3
            out.append(line)
            cost += n
            shown += 1
            if shown >= item_cap:
                out.append(f"{indent}- …（本层已达 {item_cap} 条上限，其余略）")
                cost += 30
                break
    if not shown:
        return [], 0
    out.append("")
    return out, cost


def _line_of(f: Dict[str, Any], tier: str) -> str:
    path = f.get("path") or ""
    if tier != TIER_CITABLE:
        return f"[{f.get('id')}] {path}"
    base = f"[{f.get('id')}] 证据：{path}:{f.get('line')}({f.get('symbol')})"
    snippet = (f.get("snippet") or "").strip()
    # 附上该行原文：模型亲眼看到才敢整行照抄。只给行号时它常因「这段源码没出现在我的
    # 上下文里」而不敢写行号，或自己改包名——与 stage_repo 的 `L<n>:` 片段同一取证思路。
    return f"{base}  ← `{clip(snippet, 90)}`" if snippet else base


def _new_block(paths: List[str], char_cap: Optional[int]) -> Tuple[List[str], int]:
    decls = [p for p in paths if p]
    if not decls:
        return [], 0
    head = f"## {TIER_HEAD[TIER_NEW]}"
    out: List[str] = [head, ""]
    cost = len(head) + 2
    for n in decls[: TIER_ITEM_CAP[TIER_NEW]]:
        line = f"- 新建 {clip(n, 120)}"
        if char_cap is not None and cost + len(line) + 1 > char_cap:
            out.append("- …（其余新增声明略）")
            cost += 20
            break
        out.append(line)
        cost += len(line) + 1
    out.append("")
    return out, cost


def strip_facts_projection(text: str) -> Optional[str]:
    """整块摘除已抄进产出的投影（台账同法：事实变了不就地改写，摘掉重跑重新注入）。

    返回 `None` 表示正文里没有投影块——调用方据此知道「不必回写」，避免每次事实刷新
    都把一批阶段文档重写一遍（那会误触 stale 传导）。
    """
    if not text:
        return None
    if not any(_FACTS_HEADING_RE.match(ln) for ln in text.split("\n")):
        return None
    out: List[str] = []
    in_block = False
    for line in text.split("\n"):
        if in_block:
            if FACTS_TAIL_ANCHOR in line:
                in_block = False
            continue
        if _FACTS_HEADING_RE.match(line):
            in_block = True
            continue
        out.append(line)
    res = "\n".join(out)
    return res if res != text else None


def fact_ref_ids(text: str) -> List[str]:
    """正文引用了哪些事实编号（`[F-12]` / `F-12`），保序去重。"""
    out: List[str] = []
    for m in FACT_REF_RE.finditer(text or ""):
        fid = f"F-{m.group(1)}"
        if fid not in out:
            out.append(fid)
    return out


__all__ = ["render_facts_projection", "strip_facts_projection", "fact_ref_ids",
           "TIER_BUDGET_RATIO", "BUDGET_TIER_BUDGET_RATIO",
           "TIER_ITEM_CAP", "BUDGET_CITABLE_ITEM_CAP", "TIER_HEAD"]
