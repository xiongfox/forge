"""契约说法比对规则表（唯一判据源：`config/contract_rules.yaml`）。

为什么要有这个模块（2026-12-06 台账准确性方案 L2）
------------------------------------------------
原先两侧「契约要点」的分歧判定是**字面比较**（`contract._norm_value` 去标点 + 去填充词），
于是 `orderNo` vs `订单号`、`同步返回` vs `同步` 都被报成矛盾——实测一例 3 条分歧里
只有 1 条真问题。用户看到这种面板只会关掉它，这不是「判得严」，是「判得没说到点上」。

本模块把判定变成**可枚举的规则**而不是一个相似度分数：
  - 规则（severity / 文案 / 修法）在 YAML 里，人可读、可关、可扩；
  - 同义表也在 YAML 里，是「假分歧」的直接解药，且是人可审的（不是向量 / LLM 黑箱）；
  - 未命中任何具体规则的差异落 `unclassified`，**明确说「不知道」而不是猜**。

纪律
----
1. 纯函数：不改条目、不落库、不参与门禁结论（severity → 结论的唯一出口是
   `verdict.evaluate`，本模块只产 findings）；
2. 只在**两侧都有分侧正文**时比对；`structured=False`（散文没按「维度：值」写）时
   不产任何 finding——猜出来的维度会变成下游施工依据，比「没解析出来」危险得多；
3. 配置读失败 / 缺文件时退回内置默认（并记 warning），绝不因为配置文件不可读
   就把所有契约判成没问题。
"""

import logging
import re

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "contract_rules.yaml"

# 不参与说法比对的维度：
#   - 证据：两侧必然各引各的代码，不同是常态；
#   - 方向：方向相反由 `direction_complete` / 归并判争议，这里再报一次只会重复。
_SKIP_DIMS = frozenset({"证据", "方向"})

# 比对用的归一：去空白 / 标点 / 大小写，只留「说了什么」
_CMP_STRIP_RE = re.compile(r"[\s，,。；;：:、（）()【】\[\]\"'`“”‘’]")
# 值里常见的「同义连接」不参与比对（`以 X 去重` / `X 唯一键` 说的是同一件事）。
# 必须**长词优先**：正则交替按书写顺序匹配，`唯一` 排在 `唯一键` 前面时会先吃掉
# 「唯一」、把「键」留成有效字符，于是「X 唯一键」与「以 X 去重」被判成两种说法。
_FILLERS = ("唯一键", "唯一", "字段为", "字段", "采用", "使用", "基于", "通过",
            "保证", "确保", "进行", "以", "按", "去重")
_CMP_FILLER_RE = re.compile("(?:" + "|".join(sorted(_FILLERS, key=len, reverse=True)) + ")")

_FIELD_SPLIT_RE = re.compile(r"[,、，/|;；\s]+")

_SYNC_RE = re.compile(r"同步")
_ASYNC_RE = re.compile(r"异步|回调|通知")

# 内置兜底（配置文件缺失时用）：只保 id / 维度 / 严重度，文案取 YAML 里的同款。
# 不在这里维护第二套完整规则——权威版本永远是 YAML。
_BUILTIN: Dict[str, Any] = {
    "version": 0,
    "dimensions": ["字段", "时机", "幂等", "补偿"],
    "merge": {"auto": 14, "review": 8,
              "weights": {"same_key": 14, "pair_same": 3, "direction_same": 4,
                          "direction_reversed": -6, "body_ratio_scale": 3,
                          "dims_overlap": 2, "dims_overlap_min": 2}},
    "synonyms": {},
    "rules": [
        {"id": "REST_VERB_CONFLICT", "dim": "接口", "severity": "breaking", "enabled": True},
        {"id": "DIM_ABSENT_ONE_SIDE", "dim": "*", "severity": "warn", "enabled": True},
        {"id": "TIMING_SYNC_VS_ASYNC", "dim": "时机", "severity": "warn", "enabled": True},
        {"id": "IDEMPOTENCY_KEY_DIFFERS", "dim": "幂等", "severity": "warn", "enabled": True},
        {"id": "FIELD_SUBSET", "dim": "字段", "severity": "warn", "enabled": True},
        {"id": "DIM_VALUE_DIFFERS", "dim": "*", "severity": "unclassified", "enabled": True},
    ],
}

# mtime → (config, 归一后的同义表)。规则表是「读多写少」的配置：
# 每次 entry_contract 都读 YAML 会让台账一页几十条变成几十次磁盘 IO。
_CACHE: Dict[str, Any] = {"key": None, "config": None, "synonyms": {}}


def config_path() -> Path:
    return _CONFIG_PATH


def load_config() -> Dict[str, Any]:
    """读规则表（按 mtime 缓存）；失败退回内置默认并记 warning。"""
    try:
        mtime = _CONFIG_PATH.stat().st_mtime
    except OSError:
        mtime = None
    key = ("missing",) if mtime is None else (str(_CONFIG_PATH), mtime)
    if _CACHE["key"] == key:
        return _CACHE["config"]
    cfg: Dict[str, Any] = dict(_BUILTIN)
    if mtime is None:
        logger.warning(f"[ledger] 契约规则表不存在（{_CONFIG_PATH}），使用内置默认规则")
    else:
        try:
            import yaml
            raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                cfg = {**_BUILTIN, **raw}
                if raw.get("rules"):
                    cfg["rules"] = raw["rules"]
                if raw.get("merge"):
                    cfg["merge"] = {**(_BUILTIN.get("merge") or {}), **raw["merge"]}
        except Exception as e:
            logger.warning(f"[ledger] 契约规则表读取失败（{_CONFIG_PATH}）：{e}；使用内置默认规则")
    _CACHE["key"] = key
    _CACHE["config"] = cfg
    _CACHE["synonyms"] = _prepare_synonyms(cfg.get("synonyms") or {})
    return cfg


def _prepare_synonyms(raw: Dict[str, Any]) -> Dict[str, List[Tuple[str, str]]]:
    """`{维度: {规范词: [别名]}}` → `{维度: [(别名, 规范词)]}`（长别名优先）。"""
    out: Dict[str, List[Tuple[str, str]]] = {}
    for dim, mapping in (raw or {}).items():
        pairs: List[Tuple[str, str]] = []
        if isinstance(mapping, dict):
            for canon, aliases in mapping.items():
                if isinstance(aliases, str):
                    aliases = [aliases]
                for alias in aliases or []:
                    if alias and canon and str(alias) != str(canon):
                        pairs.append((str(alias), str(canon)))
        pairs.sort(key=lambda p: len(p[0]), reverse=True)
        out[str(dim)] = pairs
    return out


def synonyms() -> Dict[str, List[Tuple[str, str]]]:
    load_config()
    return _CACHE["synonyms"] or {}


def rules(enabled_only: bool = True) -> List[Dict[str, Any]]:
    cfg = load_config()
    rows = [r for r in (cfg.get("rules") or []) if isinstance(r, dict) and r.get("id")]
    if enabled_only:
        rows = [r for r in rows if r.get("enabled", True)]
    return rows


def rule(id: str) -> Dict[str, Any]:   # noqa: A002 - 与配置文件字段同名，调用处更可读
    for r in rules(enabled_only=False):
        if r.get("id") == id:
            return r
    return {}


def merge_config() -> Dict[str, Any]:
    cfg = load_config()
    return {**(_BUILTIN.get("merge") or {}), **(cfg.get("merge") or {})}


def core_dims() -> Tuple[str, ...]:
    dims = load_config().get("dimensions")
    if isinstance(dims, list) and dims:
        return tuple(str(d) for d in dims)
    return tuple(_BUILTIN["dimensions"])


def normalize_value(dim: str, value: str) -> str:
    """比对用的归一：去标点 → 同义替换（按维度、长词优先）→ 去填充词 → 小写。"""
    s = _CMP_STRIP_RE.sub("", value or "")
    for alias, canon in synonyms().get(dim or "", []):
        s = re.sub(re.escape(alias), canon, s, flags=re.I)
    s = _CMP_FILLER_RE.sub("", s)
    return s.lower()


def field_tokens(value: str) -> Set[str]:
    """字段值 → 规范 token 集合（`orderNo、amount` → {orderno, amount}）。"""
    out: Set[str] = set()
    for tok in _FIELD_SPLIT_RE.split(value or ""):
        tok = tok.strip()
        if not tok:
            continue
        n = normalize_value("字段", tok)
        if n:
            out.add(n)
    return out


def _mk(rule_id: str, *, dim: str, values: List[str], message: str,
        side: str = "", missing: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """按规则表生成一条 finding（severity / fix 一律取自配置，不在这里硬编码）。"""
    r = rule(rule_id)
    out: Dict[str, Any] = {
        "rule_id": rule_id,
        "dim": dim,
        "severity": r.get("severity") or "unclassified",
        "message": message,
        "fix": r.get("fix") or "",
        "values": values,
    }
    if side:
        out["side"] = side
    if missing:
        out["missing"] = list(missing)
    return out


def _template(rule_id: str, fallback: str, **kw: Any) -> str:
    """规则文案模板（`%(a)s` 这类占位由 YAML 提供）；模板坏了退回 fallback。"""
    tpl = (rule(rule_id).get("message") or "").strip() or fallback
    try:
        return tpl % kw
    except (KeyError, TypeError, ValueError):
        return fallback


def _variants(parsed: Dict[str, Dict[str, List[str]]], dim: str
              ) -> Dict[str, List[str]]:
    """某一维度上**各侧的不同说法**：`{归一值: ["系统：原文", ...]}`。"""
    out: Dict[str, List[str]] = {}
    for side, dims in parsed.items():
        for v in dims.get(dim) or []:
            out.setdefault(normalize_value(dim, v), []).append(f"{side}：{v}")
    return out


def _verb_split(values: List[str]) -> Optional[Tuple[str, str, str, str]]:
    """从「接口」维度的多个值里找动词冲突：`(动词A, 动词B, 原文A, 原文B)`。"""
    from .flow import iface_key

    seen: List[Tuple[str, str]] = []
    for item in values:
        raw = item.split("：", 1)[-1]
        kind, _key, verb = iface_key(raw)
        # 只看 REST：MQ / RPC 没有动词这一维，`topic:` 前缀里的字不参与判定
        if kind == "rest" and verb:
            seen.append((verb, raw))
    for i in range(len(seen)):
        for j in range(i + 1, len(seen)):
            if seen[i][0] != seen[j][0]:
                a, b = seen[i], seen[j]
                return a[0], b[0], a[1], b[1]
    return None


def findings(sides: Dict[str, str],
             parsed: Dict[str, Dict[str, List[str]]]) -> List[Dict[str, Any]]:
    """两侧结构化契约的说法比对，返回 findings（不改入参、不落库）。

    `sides` 是 `{系统名: 原文}`，`parsed` 是 `{系统名: {维度: [值]}}`（`contract.parse_contract_detail`）。
    单侧条目（`len(parsed) < 2`）只做「缺维度」提示时没有意义——没有另一侧可比，
    因此返回空列表：那不是「两侧说法不一致」，只是「只调研了一侧」。
    """
    if len(parsed) < 2:
        return []
    out: List[Dict[str, Any]] = []
    dims = sorted({d for dd in parsed.values() for d in dd} - _SKIP_DIMS)
    structured_dims = [d for d in core_dims() if any(d in dd for dd in parsed.values())]

    # ---- 1) 单侧缺失核心维度（对端根本没考虑幂等，恰恰最该拦）----
    for dim in structured_dims:
        owners = [s for s, dd in parsed.items() if dd.get(dim)]
        if not owners or len(owners) == len(parsed):
            continue
        for s in parsed:
            if s in owners:
                continue
            out.append(_mk(
                "DIM_ABSENT_ONE_SIDE", dim=dim, side=s,
                values=[f"{s}：（未写）"] + [f"{o}：{'；'.join(parsed[o][dim])}" for o in owners],
                message=_template("DIM_ABSENT_ONE_SIDE", f"「{s}」未说明 {dim}", side=s, dim=dim),
            ))

    # ---- 2) 同维度值不同（具体规则优先，未命中的落 unclassified）----
    for dim in dims:
        variants = _variants(parsed, dim)
        if len(variants) <= 1:
            continue
        values = [item for group in variants.values() for item in group]

        if dim == "接口":
            split = _verb_split(values)
            if split:
                va, vb, ra, rb = split
                out.append(_mk(
                    "REST_VERB_CONFLICT", dim=dim, values=[ra, rb],
                    message=_template("REST_VERB_CONFLICT",
                                      f"一侧写 {va}、另一侧写 {vb}：HTTP 动词不同就是不同端点",
                                      a=va, b=vb),
                ))
                continue

        if dim == "时机":
            raws = [item.split("：", 1)[-1] for item in values]
            if any(_SYNC_RE.search(v) for v in raws) and any(_ASYNC_RE.search(v) for v in raws):
                out.append(_mk(
                    "TIMING_SYNC_VS_ASYNC", dim=dim, values=values,
                    message=_template("TIMING_SYNC_VS_ASYNC",
                                      "时机一侧为同步、另一侧为异步"),
                ))
                continue

        if dim == "字段":
            subset = _field_subset(parsed)
            if subset:
                side, missing, shown = subset
                out.append(_mk(
                    "FIELD_SUBSET", dim=dim, side=side, missing=missing, values=values,
                    message=_template("FIELD_SUBSET",
                                      f"「{side}」少写了字段：{'、'.join(sorted(missing))}",
                                      side=side, missing="、".join(sorted(missing))),
                ))
                continue

        if dim == "幂等":
            out.append(_mk(
                "IDEMPOTENCY_KEY_DIFFERS", dim=dim, values=values,
                message=_template("IDEMPOTENCY_KEY_DIFFERS",
                                  "两侧幂等键不同：" + " vs ".join(
                                      item.split("：", 1)[-1] for item in values[:2]),
                                  a=values[0].split("：", 1)[-1],
                                  b=(values[1].split("：", 1)[-1] if len(values) > 1 else "")),
            ))
            continue

        out.append(_mk(
            "DIM_VALUE_DIFFERS", dim=dim, values=values,
            message=_template("DIM_VALUE_DIFFERS",
                              f"{dim}两侧说法不同：" + " vs ".join(
                                  item.split("：", 1)[-1] for item in values[:2]),
                              a=values[0].split("：", 1)[-1] if values else "",
                              b=(values[1].split("：", 1)[-1] if len(values) > 1 else "")),
        ))
    return out


def _field_subset(parsed: Dict[str, Dict[str, List[str]]]
                  ) -> Optional[Tuple[str, Set[str], str]]:
    """一侧字段集合是另一侧的真子集 → `(少写的一侧, 缺的字段, 该侧原文)`。"""
    per_side: Dict[str, Set[str]] = {}
    for side, dd in parsed.items():
        toks: Set[str] = set()
        for v in dd.get("字段") or []:
            toks |= field_tokens(v)
        if toks:
            per_side[side] = toks
    if len(per_side) < 2:
        return None
    sides = list(per_side)
    for i in range(len(sides)):
        for j in range(i + 1, len(sides)):
            a, b = per_side[sides[i]], per_side[sides[j]]
            if a < b:
                return sides[i], b - a, "；".join(parsed[sides[i]].get("字段") or [])
            if b < a:
                return sides[j], a - b, "；".join(parsed[sides[j]].get("字段") or [])
    return None


def summarize(findings_: List[Dict[str, Any]]) -> Dict[str, int]:
    """按严重度计数（`unclassified_rate` 的分母就是三类之和）。"""
    out = {"breaking": 0, "warn": 0, "unclassified": 0}
    for f in findings_ or []:
        sev = f.get("severity") or "unclassified"
        out[sev] = out.get(sev, 0) + 1
    return out
