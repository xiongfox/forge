"""契约与需求的相关性：台账只该装「这次要做的」跨系统交互。

**判据是链路，不是关键词**（2026-11-17 第二次修正，用户原话「用系统交互台账来支撑跨系统契约」
「需求一般是新功能，在代码中不可能匹配到」）

第一版按需求标题特征词去匹配契约文本，方向就错了：需求多半是**新功能**，实现路径在存量
代码里压根不存在，标题词自然不会出现在一份写「订单系统 → 支付系统 /api/pay/sync」的契约里。
结果最核心的支付侧契约被判「说不清」，碰巧命中标题词的 POS 提单反而排最前。

所以主判据换成结构（见 `chain.py`）：research 声明的业务流 `flow X = A → B → C` 就是需求
的实现路径，落在链路上的交互即本需求范围内；两端都不在链路上的才是无关。

标题特征词退为**兜底**：research 一条 flow 都没声明时（老文档 / 单系统简版）才用它，
判据弱，所以只做到「明显不沾边」才折叠。

保守原则不变（宁可放过，不可误杀）：
  - 没有任何链路、也没有可用特征词 → `unknown`，全部照常显示；
  - 只命中通用词（支付 / 订单 / 查询 …）→ `unknown`，只提示不排除；
  - 判定为 `out` 才折叠到「与需求无关」（不拦门禁、不投影、不计入概览），人工可一键纳入。

`out` 不是删除：条目仍在库里、仍可「纳入范围」；人工改判落 `scope_locked`，重新归并不覆盖。
"""

import logging
import re

from typing import Any, Dict, Iterable, List, Optional

from .chain import entry_chain

logger = logging.getLogger(__name__)

SCOPE_IN = "in"
SCOPE_OUT = "out"
SCOPE_UNKNOWN = "unknown"

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")

# 标题里的通用词：命中它们说明不了「跟本需求有关」——任何需求都可能谈到支付 / 订单 / 查询。
# 只有特征词命中才算 in；通用词命中最多算 unknown（照常显示，不折叠）。
_GENERIC = frozenset({
    "支付", "订单", "系统", "接口", "平台", "查询", "退款", "功能", "支持", "需要",
    "增加", "完成", "实现", "本次", "相关", "业务", "数据", "服务", "渠道", "改造",
    "优化", "调整", "修复", "问题", "处理", "管理", "配置", "流程", "对接", "新增",
})


def _bigrams(text: str) -> List[str]:
    """中文二元片段（无分词器时的稳定近似：比单字准，比整句宽）。"""
    out: List[str] = []
    for run in _CJK_RUN.findall(text or ""):
        if len(run) == 1:
            continue
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def requirement_terms(name: str, content: str = "") -> Dict[str, Any]:
    """需求的特征词（来自标题）+ 通用词（只用于判断「说不清」而不是「无关」）。

    先剥掉通用词再切片段，是这里唯一有技术含量的一步：直接对整句取二元片段会跨词拼出
    「单查」（订单|查询）这种根本不存在的词，它当然不会被命中——于是「订单查询优化」
    这种纯通用标题会把**所有**条目判成无关。剥完再看剩下什么，剩下的才是需求的特征。
    """
    name = (name or "").strip()
    rest = name
    for word in sorted(_GENERIC, key=len, reverse=True):
        rest = rest.replace(word, " ")
    core = set(_bigrams(rest))
    # 标题里没被通用词覆盖、但只有单字的残片（如「卡」）不作特征：单字命中率太高
    weak = {b for b in _bigrams(name) if b in _GENERIC}
    # 标题里的英文标识（YAS / POS / OMS 这类）是强特征，直接当特征词
    core |= {w.lower() for w in _ASCII_WORD.findall(name)}
    return {
        "name": name,
        "core": sorted(core),
        "weak": sorted(weak),
        "usable": bool(core),   # 没有特征词时不做任何排除
    }


def _entry_text(entry: Dict[str, Any]) -> str:
    parts: Iterable[Any] = (
        entry.get("iface"), entry.get("detail"), entry.get("direction"),
        entry.get("caller"), entry.get("callee"), entry.get("peer"),
        entry.get("contract"), entry.get("note"),
    )
    text = " ".join(str(p) for p in parts if p)
    text += " " + " ".join(str(x) for x in (entry.get("evidence") or []))
    return text.lower()


def entry_scope(entry: Dict[str, Any], terms: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """一条契约（或候选）与需求的相关性。

    返回 `{"scope": in|out|unknown, "reason": str, "matched": [...]}`。
    `terms` 为空 / 不可用（需求没有标题特征词）时一律 `unknown`——
    宁可让用户多看一眼，也不能把真实契约藏起来。
    """
    if not terms or not terms.get("usable"):
        return {"scope": SCOPE_UNKNOWN, "reason": "需求标题里没有可用的特征词，不做相关性过滤",
                "matched": []}
    text = _entry_text(entry or {})
    hit = [t for t in (terms.get("core") or []) if t in text]
    if hit:
        return {"scope": SCOPE_IN, "reason": f"命中需求特征词：{'、'.join(hit[:3])}", "matched": hit}
    weak = [t for t in (terms.get("weak") or []) if t in text]
    if weak:
        # 只命中「支付 / 订单」这类通用词：说不清，但不排除——这是误杀风险最高的一档
        return {"scope": SCOPE_UNKNOWN,
                "reason": f"只命中通用词（{'、'.join(weak[:3])}），无法判断是否属于本需求",
                "matched": weak}
    return {"scope": SCOPE_OUT,
            "reason": f"未命中需求「{terms.get('name') or ''}」的任何特征词"
                      f"（{'、'.join((terms.get('core') or [])[:4])}…），疑似与本需求无关",
            "matched": []}


def apply_scope(entry: Dict[str, Any], terms: Optional[Dict[str, Any]] = None,
                chains: Optional[List[Dict[str, Any]]] = None,
                bindings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """就地标注 `scope` / `scope_reason` / `scope_chain`（不改其它字段），返回入参。

    判定顺序是刻意的：
      1. `scope_locked`（人工改判过）→ 一律不动。人说过的算数，重新归并不能把它翻回来；
      2. 有链路 → 按链路拓扑判（主判据，见 chain.py）；
      3. 没有链路 → 退回标题特征词（弱判据，只判「明显不沾边」）。
    """
    if not isinstance(entry, dict):
        return entry
    if entry.get("scope_locked"):
        entry.setdefault("scope_reason", "人工改判过，按人工结论处理")
        return entry
    v = entry_chain(entry, chains or [], bindings or [])
    if v is None:
        v = entry_scope(entry, terms)
    entry["scope"] = v["scope"]
    entry["scope_reason"] = v["reason"]
    entry["scope_basis"] = "chain" if v.get("chain") else "title"
    if v.get("chain"):
        entry["scope_chain"] = {"name": v["chain"], "hop": v.get("hop") or "",
                                "nodes": v.get("nodes") or ""}
    else:
        entry.pop("scope_chain", None)
    entry["scope_matched"] = v.get("matched") or []
    return entry
