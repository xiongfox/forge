"""存储层公共工具：record id 安全、id 归一化、记录解析。"""

import re
import logging

from typing import List

logger = logging.getLogger(__name__)

__all__ = [
    "_RID_RE",
    "safe_rid",
    "_sys_suffix",
    "norm_mid",
    "strip_mid",
    "record_id_to_str",
    "parse_records",
    "select_one",
]

_RID_RE = re.compile(r"^[a-z_]+:[A-Za-z0-9_-]{1,64}$")

def safe_rid(rid, *, expect: str = None) -> str:
    """record id 白名单校验：仅允许 `表名:英文数字-_`（≤64 字符）。

    任何进入 SurrealQL 的 record id（内联或参数绑定两条路）都必须先过这里。
    expect：可选表名前缀校验（如 "users"），防止把 A 表的 id 传到 B 表操作。
    """
    s = str(rid).strip()
    if not _RID_RE.match(s):
        raise ValueError(f"非法的 record id: {rid!r}（仅允许 表名:英文数字-_，≤64 字符）")
    if expect is not None and not s.startswith(expect + ":"):
        raise ValueError(f"record id 表名不匹配：期望 {expect}:，实际 {s!r}")
    return s

def _sys_suffix(codebase_id) -> str:
    if not codebase_id:
        return ""
    s = str(codebase_id)
    if ":" in s:
        s = s.split(":", 1)[1]
    s = re.sub(r"[^A-Za-z0-9_-]", "_", s)
    return s[:32]

def norm_mid(requirement_id) -> str:
    """requirement_id 统一为 `requirements:<id>` 形式。

    前端 / 接口常传裸 id（如 `d5cb1c27`），而绑定记录实际以 `requirements:d5cb1c27`
    存储；不归一化会导致 list_codebase_bindings / get_requirement 等查不到既有数据。
    """
    s = str(requirement_id)
    return s if s.startswith("requirements:") else f"requirements:{s}"

def strip_mid(requirement_id) -> str:
    """去掉 `requirements:` 前缀，用于拼 stage_states / review_* 等子表 record id。"""
    s = str(requirement_id)
    return s[len("requirements:"):] if s.startswith("requirements:") else s

def record_id_to_str(v) -> str:
    """SurrealDB RecordID 归一化为 'table:id' 字符串。

    SDK 查询返回的 id 是 RecordID 对象（{table_name, id}），直接透传给前端会违反
    api.ts 的 `id: string` 契约——前端拿对象拼 DELETE URL 得到 "[object Object]"，
    解绑必然失败。
    """
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    tb = getattr(v, "table_name", None) or getattr(v, "tb", None)
    rid = getattr(v, "id", None)
    if tb is not None and rid is not None:
        return f"{tb}:{rid}"
    return str(v)

def parse_records(res) -> List[dict]:
    """兼容 surrealdb SDK 两种返回形态：扁平列表 / 旧式 [{result: [...]}]。"""
    records = []
    if isinstance(res, list):
        for item in res:
            if isinstance(item, dict) and isinstance(item.get("result"), list):
                records.extend(item["result"])
            elif isinstance(item, dict):
                records.append(item)
    return records

def select_one(result):
    """单个 record 的 select 结果归一化：SDK 可能返回 [dict] 或 dict，统一取首条。"""
    if isinstance(result, list) and result:
        return result[0]
    if isinstance(result, dict) and result:
        return result
    return None
