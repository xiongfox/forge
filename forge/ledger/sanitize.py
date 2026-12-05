"""契约正文清洗：调研范围元信息不进契约。

为什么需要：契约要点是 research 表格单元格原样抄入的，于是「本次未调研该系统的代码」
这类**调研过程元信息**混进了契约正文。后果不是措辞难看，而是语义破产——一条状态为
「已确认」的跨系统契约，正文却写着「支付系统侧 ⚠️未验证」，下游会把它当双方共识施工
（真实事故：C-3 / C-4 / C-5）。

口径：**契约正文只承载系统之间的事实**（字段 / 方向 / 时机 / 幂等 / 补偿 / 证据）。
  - 纯范围标注（「支付系统侧⚠️未验证（本次未调研该系统的代码）」）→ 整句删除，
    「哪一侧没有代码」由结构化的 `evidence_sides` / `missing` 表达，不用文字兜；
  - 字段级不确定（「幂等：orderNo 唯一键（订单侧去重键待对端确认）」）→ 保留已知部分，
    把维度（幂等）记入 `unverified`，由门禁把该条留在「待确认」。

本模块是纯函数，**检测与修复共用同一判据**——上一轮「待确认 → 已确认」事故的教训就是
同一语义两套正则，迟早漂移。
"""

import re
from typing import Any, Dict, List, Tuple

from .contract import DIM_ALIASES

# 调研范围标注。刻意只认「明确指向本次调研范围」的措辞：
# 「未注入对应 Handler」这类是在描述接口事实（该 Handler 不参与该链路），不是范围标注，
# 清洗掉会丢信息，故不在列。
_SCOPE_MARKER_RES = [
    # 整段括号里含范围措辞 → 连同括号一起删（先做这一条，避免只删词留下半个括号）
    re.compile(r"[（(][^（）()]{0,40}?(?:待对端调研确认|待对端确认|本次未调研|本次未注入|未验证)"
               r"[^（）()]{0,40}?[）)]"),
    re.compile(r"[（(]\s*本次未调研[^）)]*[）)]"),
    re.compile(r"[（(]\s*本次未注入[^）)]*[）)]"),
    re.compile(r"本次未调研该系统的代码"),
    re.compile(r"⚠️?\s*未验证(?:[（(][^）)]*[）)])?"),
    re.compile(r"待对端调研确认"),
]

# 契约维度前缀（「维度：值」形式），用于把「哪个维度不确定」记成结构化字段。
# 维度别名与归一名取自 `contract.DIM_ALIASES`——结构化与清洗必须认同一组词，
# 否则「入参待对端确认」清洗时不记维度、结构化时又认得，两处说法不一致。
_DIM_ALT = "|".join(sorted((re.escape(k) for k in DIM_ALIASES), key=len, reverse=True))
_DIM_RE = re.compile(rf"^\s*({_DIM_ALT})\s*[:：]", re.I)

# 剥掉标注后只剩「某某侧」的残句：本身就是范围标注的语法骨架，无信息量。
_RESIDUE_RE = re.compile(r"^[\s（）()]*[\w\u4e00-\u9fa5]{0,12}?(?:系统)?侧[\s（）()。，,]*$")

_TRAILING_JUNK_RE = re.compile(r"^[\s，,、。；;：:]+|[\s，,、。；;：:]+$")


def _balance_parens(text: str) -> str:
    """去掉不成对的括号（删标注后常留下半个括号）。只处理中英文圆括号。"""
    out: list = []
    for ch in text or "":
        if ch in "（(":
            out.append(ch)
        elif ch in "）)":
            # 有可配对的未闭合括号才保留，否则丢弃这个孤立右括号
            if any(c in "（(" for c in out):
                out.append(ch)
        else:
            out.append(ch)
    s = "".join(out)
    # 仍未闭合的左括号 → 从末尾起逐个删除
    while s.count("（") + s.count("(") > s.count("）") + s.count(")"):
        idx = max(s.rfind("（"), s.rfind("("))
        if idx < 0:
            break
        s = s[:idx] + s[idx + 1:]
    return s


def _strip_markers(text: str) -> str:
    out = text or ""
    for rx in _SCOPE_MARKER_RES:
        out = rx.sub("", out)
    # 标注常以括号成对出现，删完内容会留下空括号
    out = re.sub(r"[（(]\s*[）)]", "", out)
    out = _balance_parens(out)
    out = re.sub(r"\s{2,}", " ", out)
    return out.strip()


def _meaningful(text: str) -> bool:
    s = _TRAILING_JUNK_RE.sub("", text or "").strip()
    if len(s) < 2:
        return False
    if _RESIDUE_RE.match(s):
        return False
    return True


def sanitize_contract_detail(detail: str) -> Tuple[str, List[str]]:
    """清洗契约要点，返回 `(清洗后正文, 待对端确认的维度列表)`。

    按 `；` 拆子句逐句判定：整句是范围标注就删，字段级不确定就摘掉标注并记维度。
    空正文返回空串，由调用方决定兜底文案——本函数不猜业务。
    """
    unverified: List[str] = []
    kept: List[str] = []
    for part in re.split(r"[；;]", detail or ""):
        raw = part.strip()
        if not raw:
            continue
        clean = _TRAILING_JUNK_RE.sub("", _strip_markers(raw)).strip()
        if not _meaningful(clean):
            continue
        # 与原文比对用「去首尾标点」的同一形态，避免把「（PayDeductReq）」的右括号
        # 误判成标注残留
        if clean != _TRAILING_JUNK_RE.sub("", raw):
            m = _DIM_RE.match(clean)
            if m:
                # 别名归一（`入参 / 请求参数` → `字段`）：`unverified` 是给门禁读的结构化字段，
                # 同一维度两种写法会让「幂等待确认」与「幂等性待确认」各自成一项
                dim = DIM_ALIASES.get(m.group(1)) or m.group(1).lower()
                if dim not in unverified:
                    unverified.append(dim)
        kept.append(clean)
    return "；".join(kept), unverified


def has_scope_marker(text: str) -> bool:
    """原文里是否有调研范围标注（清洗会删掉它，故需要单独留一个布尔痕迹）。

    用途：research 门禁的「证据疑似臆造」判定要放过「本侧真实 + 对端待确认」的合规写法。
    该豁免原本靠 `'待对端调研确认' in detail`，但正文清洗后这句话已不存在，必须改成
    读这个结构化痕迹（否则合规写法会被误判成编造路径）。
    """
    return any(rx.search(text or "") for rx in _SCOPE_MARKER_RES)


def sanitize_iface(iface: str) -> str:
    """接口名清洗：去掉不成对的 Markdown 反引号（`TPosPayRequest`` → TPosPayRequest）。

    不成对的反引号会让表格单元格渲染成半截代码块，也影响整合同一接口的归并比对。
    """
    s = re.sub(r"\s+", " ", (iface or "")).strip()
    if not s:
        return ""
    if s.count("`") % 2:
        return s.replace("`", "").strip()
    s = re.sub(r"`{2,}", "`", s).strip("` ")
    return s


def sanitize_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """对一条台账条目做整体清洗（不改原对象）。

    幂等：重复清洗不会改变结果——读回、入库、编辑三处都会调用，必须幂等。
    """
    out = dict(entry or {})
    detail, dims = sanitize_contract_detail(out.get("detail") or "")
    if detail != (out.get("detail") or ""):
        out["detail"] = detail
    if "iface" in out:
        out["iface"] = sanitize_iface(out.get("iface") or "")
    merged = list(out.get("unverified") or [])
    for d in dims:
        if d not in merged:
            merged.append(d)
    if merged:
        out["unverified"] = merged
    else:
        out.pop("unverified", None)
    return out
