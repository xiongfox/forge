"""阶段提示词自定义与阶段覆盖（override）。"""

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
    strip_mid,
)

logger = logging.getLogger(__name__)

class PromptsRepoMixin:
    """阶段提示词自定义与阶段覆盖（override）。"""

    async def get_stage_prompt(self, stage_id: str, key: str) -> Optional[dict]:
        rid = f"stage_prompts:{stage_id}_{key}"
        result = await self._q("SELECT * FROM $rid", {"rid": self._rid_obj(rid)})
        return select_one(result)

    async def save_stage_prompt(self, stage_id: str, key: str, prompt: str):
        rid = f"stage_prompts:{stage_id}_{key}"
        # P1-7：UPSERT 幂等覆盖
        await self._q("UPSERT $rid CONTENT $data", {
            "rid": self._rid_obj(rid),
            "data": {"stage_id": stage_id, "key": key, "prompt": prompt},
        })

    async def delete_stage_prompt(self, stage_id: str, key: str):
        rid = f"stage_prompts:{stage_id}_{key}"
        await self._q("DELETE $rid", {"rid": self._rid_obj(rid)})

    @staticmethod
    def _override_rid(requirement_id: str, stage_id: str) -> str:
        """覆盖记录 id：需求 id 去掉表名前缀，避免 id 内出现冒号。"""
        return f"requirement_stage_overrides:{strip_mid(requirement_id)}_{stage_id}"

    async def get_stage_override(self, requirement_id: str, stage_id: str) -> Optional[dict]:
        """读取某需求某阶段的覆盖记录（可能只含部分字段）。无则返回 None。"""
        result = await self._q("SELECT * FROM $rid",
                               {"rid": self._rid_obj(self._override_rid(requirement_id, stage_id))})
        return select_one(result)

    async def save_stage_override(self, requirement_id: str, stage_id: str,
                                  patch: Dict[str, Any]) -> dict:
        """合并保存覆盖层（仅更新 patch 中出现的字段；值为 None 表示清除该字段）。

        固定写入 requirement_id / stage_id 便于按需求列举。返回最新记录。

        注意：`prompts` 按 key **逐项合并**而非整体替换——multi_doc 阶段（design 3 项 /
        review 2 项 / test 2 项）只改一个子阶段提示词时，其余子阶段已存在的覆盖必须保留，
        否则会被静默打回默认，表现为「改了一个、另一个提示词不生效」。
        """
        rid = self._override_rid(requirement_id, stage_id)
        existing = await self.get_stage_override(requirement_id, stage_id) or {}
        merged = dict(existing)
        for k, v in patch.items():
            if v is None:
                merged.pop(k, None)
            elif k == "prompts" and isinstance(v, dict) and isinstance(merged.get("prompts"), dict):
                merged["prompts"] = {**merged["prompts"], **v}
            else:
                merged[k] = v
        merged["requirement_id"] = norm_mid(requirement_id)
        merged["stage_id"] = stage_id
        # P1-7：UPSERT 幂等覆盖
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": merged})
        return merged

    async def delete_stage_override(self, requirement_id: str, stage_id: str):
        rid = self._override_rid(requirement_id, stage_id)
        await self._q("DELETE $rid", {"rid": self._rid_obj(rid)})

    async def list_stage_overrides(self, requirement_id) -> Dict[str, Dict[str, Any]]:
        """某需求下所有阶段的覆盖记录，key = stage_id。"""
        # 归一化：见 norm_mid 注释——不归一化时 WHERE 匹配不到 → list_stages 静默
        # 展示 sdlc.yaml 默认值，而运行路径按记录 id 直查却能读到覆盖，两条读取口径
        # 不一致（表现为「UI 显示 A 供应商、实际跑 B 供应商」）。
        mid = norm_mid(requirement_id)
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM requirement_stage_overrides WHERE requirement_id = $mid",
            {"mid": mid},
        ))
        records = parse_records(res)
        out = {}
        for r in records:
            sid = r.get("stage_id")
            if sid:
                out[sid] = r
        return out
