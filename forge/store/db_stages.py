"""阶段状态原始读写（stage_states 表）。"""

import logging

from typing import (
    Optional,
    Dict,
    Any,
)

from .common import (
    norm_mid,
    parse_records,
    select_one,
)

logger = logging.getLogger(__name__)

class StagesRepoMixin:
    """阶段状态原始读写（stage_states 表）。"""

    async def upsert_stage_state(self, record_id: str, data: Dict[str, Any]):
        # P1-7：UPSERT 幂等覆盖，去掉原 DELETE+CREATE 两连发
        # 防御：去掉 data 中携带的旧 `id` 字段——CONTENT 子句若仍含 `id`，会与指定的
        # record id 冲突（SurrealDB 报 "Found ... for the `id` field, but a specific
        # record has been specified"），尤其「共享记录迁移到系统独立记录」首次落库时必现。
        data = {k: v for k, v in (data or {}).items() if k != "id"}
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(record_id), "data": data})

    async def get_stage_state(self, record_id: str) -> Optional[Dict[str, Any]]:
        result = await self._q("SELECT * FROM $rid", {"rid": self._rid_obj(record_id)})
        return select_one(result)

    async def list_stage_states(self, requirement_id) -> Dict[tuple, Dict[str, Any]]:
        # surrealdb SDK 可能传回 RecordID 对象，统一转字符串。
        # 多代码库下同一 stage_id 会有多条记录（每条对应一个系统），故以
        # (stage_id, codebase_id) 复合键返回，避免同 stage_id 互相覆盖。
        mid = norm_mid(requirement_id)
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM stage_states WHERE requirement_id = $mid",
            {"mid": mid},
        ))
        records = parse_records(res)
        out = {}
        for r in records:
            sid = r.get("stage_id")
            if sid:
                cb = r.get("codebase_id") or ""
                out[(sid, cb)] = r
        return out
