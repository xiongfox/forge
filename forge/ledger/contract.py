"""契约维度结构化：把自由文本「契约要点」拆成可比对的结构。

为什么需要（2026-11-30，P2）

台账条目的契约要点是 research 表格单元格原样抄入的一句话，`字段 / 时机 / 幂等 / 补偿`
全混在一句里。于是两件事做不了：

  1. 两侧写法不同但说的是同一件事（`orderNo 唯一` vs `以 orderNo 去重`）无法比对；
  2. 真正该报警的**维度级矛盾**（一侧异步、一侧同步；一侧 orderNo 幂等、一侧流水号幂等）
     被整体相似度糊住——相似度只回答「像不像同一件事」，不回答「说法是否一致」。

口径：只解析「维度：值」这种显式写法（阶段提示词本来就要求这样写契约要点），
**不猜**没有前缀的散文——猜出来的维度会变成下游施工依据，比「没解析出来」危险得多。
因此 `structured=False` 表示「这份正文没按维度写」，不是「缺所有维度」。

本模块是纯函数，不改条目、不参与门禁结论：
  - `parse_contract_detail`：一段正文 → `{维度: [值, ...]}`；
  - `entry_contract`：一条条目（含两侧正文）→ 合并视角 + 维度级分歧。

维度名归一（`入参/出参/响应` 都算 `字段`）与 `sanitize._DIM_RE` 共用 `DIM_ALIASES`，
避免「清洗时认幂等、结构化时不认」这类两套口径。
"""

import re
from typing import Any, Dict, List

# 维度别名 → 归一名。清洗（sanitize）与结构化共用这一份。
# `证据 / 接口` 不进「必备维度」（它们是载体，不是契约条款），但仍要被识别出来。
DIM_ALIASES: Dict[str, str] = {
    "字段": "字段", "入参": "字段", "出参": "字段", "请求参数": "字段",
    "响应": "字段", "参数": "字段",
    "方向": "方向", "调用方": "方向", "被调方": "方向",
    "时机": "时机", "触发": "时机", "触发时机": "时机", "时点": "时机",
    "幂等": "幂等", "幂等性": "幂等", "去重": "幂等",
    "补偿": "补偿", "重试": "补偿", "回滚": "补偿",
    "接口": "接口", "事件": "接口", "主题": "接口", "topic": "接口",
    "证据": "证据",
}

# 「一条契约说清了没有」看这四维（方向由 `direction_complete` 单独判，不在这里重复）。
# 只作**提示**，不进 blocking——老条目本来就没按维度写，拿它拦确认会误伤存量。
CORE_DIMS = ("字段", "时机", "幂等", "补偿")

_DIM_ALT = "|".join(sorted((re.escape(k) for k in DIM_ALIASES), key=len, reverse=True))
_DIM_CLAUSE_RE = re.compile(rf"^\s*({_DIM_ALT})\s*[:：]\s*(.+)$", re.I)

# 子句分隔：分号是主要写法；句号也切，避免「。幂等：…」整段并进上一条
_CLAUSE_SPLIT_RE = re.compile(r"[；;。\n]")

# 比对用的归一：去空白 / 标点 / 大小写，只留「说了什么」
_CMP_STRIP_RE = re.compile(r"[\s，,。；;：:、（）()【】\[\]\"'`“”‘’]")
# 值里常见的「同义连接」不参与比对（`以 X 去重` / `X 唯一键` 说的是同一件事）。
# 必须**长词优先**：正则交替按书写顺序匹配，`唯一` 排在 `唯一键` 前面时会先吃掉
# 「唯一」、把「键」留成有效字符，于是「X 唯一键」与「以 X 去重」被判成两种说法。
_FILLERS = ("唯一键", "唯一", "字段为", "字段", "采用", "使用", "基于", "通过",
            "保证", "确保", "进行", "以", "按", "去重")
_CMP_FILLER_RE = re.compile("(?:" + "|".join(sorted(_FILLERS, key=len, reverse=True)) + ")")


def _norm_value(value: str) -> str:
    s = _CMP_STRIP_RE.sub("", value or "")
    s = _CMP_FILLER_RE.sub("", s)
    return s.lower()


def split_clauses(detail: str) -> List[str]:
    """按分号 / 句号切子句（保留原文，仅去首尾空白与尾部标点）。"""
    out: List[str] = []
    for part in _CLAUSE_SPLIT_RE.split(detail or ""):
        s = part.strip().strip("，,、；;。")
        if s:
            out.append(s)
    return out


def parse_contract_detail(detail: str) -> Dict[str, List[str]]:
    """一段契约正文 → `{归一名: [值, ...]}`（同名维度多子句按出现顺序合并去重）。

    识别不到「维度：」前缀的子句直接丢弃（不用它兜底成任何维度）。
    """
    dims: Dict[str, List[str]] = {}
    for clause in split_clauses(detail):
        m = _DIM_CLAUSE_RE.match(clause)
        if not m:
            continue
        key = DIM_ALIASES.get(m.group(1).lower(), DIM_ALIASES.get(m.group(1)))
        if not key:
            continue
        value = m.group(2).strip()
        if not value:
            continue
        bucket = dims.setdefault(key, [])
        if value not in bucket:
            bucket.append(value)
    return dims


def _sides(entry: Dict[str, Any]) -> Dict[str, str]:
    """条目各侧的契约正文 `{系统名: 正文}`；没有分侧记录时退回单份 `detail`。"""
    details = {k: v for k, v in ((entry or {}).get("details") or {}).items()
               if isinstance(v, str) and v.strip()}
    if details:
        return details
    detail = (entry or {}).get("detail") or ""
    if not detail.strip():
        return {}
    return {(entry or {}).get("source") or "本侧": detail}


def entry_contract(entry: Dict[str, Any]) -> Dict[str, Any]:
    """条目级结构化视图（只读派生，不落库——正文被人工编辑后自动跟随）。

    返回：
      - `dims`：跨侧合并后的 `{维度: [值]}`（展示用）；
      - `sides`：`{系统名: {维度: [值]}}`（比对用）；
      - `divergent`：两侧同维度但归一化后不一致的项（**真问题**，如异步 vs 同步）；
      - `missing`：`structured=True` 时缺的必备维度（提示补写，不拦门禁）；
      - `structured`：正文里至少识别出一处「维度：」，否则无从判断缺什么。
    """
    sides = _sides(entry)
    parsed = {name: parse_contract_detail(text) for name, text in sides.items()}
    merged: Dict[str, List[str]] = {}
    for dims in parsed.values():
        for dim, values in dims.items():
            bucket = merged.setdefault(dim, [])
            for v in values:
                if v not in bucket:
                    bucket.append(v)
    structured = bool(merged)

    divergent: List[Dict[str, Any]] = []
    if len(parsed) >= 2:
        for dim in sorted(merged):
            # 每一侧在这一维度上的「不同说法」（同一侧写了多个值也算：那是本侧自相矛盾）
            variants: Dict[str, List[str]] = {}
            for side, dims in parsed.items():
                for v in dims.get(dim) or []:
                    variants.setdefault(_norm_value(v), []).append(f"{side}：{v}")
            if len(variants) > 1:
                divergent.append({
                    "dim": dim,
                    "values": [item for group in variants.values() for item in group],
                })

    missing = [d for d in CORE_DIMS if structured and d not in merged]
    return {
        "dims": merged,
        "sides": parsed,
        "divergent": divergent,
        "missing": missing,
        "structured": structured,
    }
