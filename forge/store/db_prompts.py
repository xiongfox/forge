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

    # ------------------------------------------------------------------
    # 管理员阶段模板（仅对「新需求」生效；取代旧的全局即时覆盖 stage_prompts 表）
    # 模板只维护「内容字段」：prompts / acceptance / skills（roles 已下线，见 api/stage_templates.py）。
    # 结构字段（name / order / kind / enabled 等）由 sdlc.yaml 管控，管理员不可改。
    # ------------------------------------------------------------------
    @staticmethod
    def _stage_template_rid(stage_id: str) -> str:
        return f"stage_templates:{stage_id}"

    async def get_stage_template(self, stage_id: str) -> Optional[dict]:
        result = await self._q("SELECT * FROM $rid",
                               {"rid": self._rid_obj(self._stage_template_rid(stage_id))})
        return select_one(result)

    async def save_stage_template(self, stage_id: str, patch: Dict[str, Any]) -> dict:
        """合并保存阶段模板的内容字段（prompts / acceptance / skills）。

        不覆盖结构字段；管理员只能维护内容。prompts 按 key 合并（multi_doc 子阶段
        可只改其中一个）；acceptance / skills 为整体替换（传 None 清除）。
        """
        allowed = ("prompts", "acceptance", "skills")
        rid = self._stage_template_rid(stage_id)
        existing = await self.get_stage_template(stage_id) or {}
        merged = dict(existing)
        for k in allowed:
            if k not in patch:
                continue
            v = patch[k]
            if v is None:
                merged.pop(k, None)
            elif k == "prompts" and isinstance(v, dict) and isinstance(merged.get("prompts"), dict):
                merged["prompts"] = {**merged["prompts"], **v}
            else:
                merged[k] = v
        merged["stage_id"] = stage_id
        # UPSERT 幂等覆盖
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": merged})
        return merged

    async def delete_stage_template(self, stage_id: str) -> None:
        """删除模板：恢复为 sdlc.yaml 默认（已创建需求在创建时播种的快照不受影响）。"""
        await self._q("DELETE $rid", {"rid": self._rid_obj(self._stage_template_rid(stage_id))})

    async def list_stage_templates(self) -> list:
        res = await self._exec(lambda db: db.query("SELECT * FROM stage_templates", {}))
        return list(parse_records(res) or [])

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

    # ------------------------------------------------------------------
    # 需求级自定义阶段（管道定制 G3）
    # ------------------------------------------------------------------
    @staticmethod
    def _custom_stage_rid(requirement_id: str, stage_id: str) -> str:
        return f"requirement_custom_stages:{strip_mid(requirement_id)}_{stage_id}"

    async def get_custom_stage(self, requirement_id: str, stage_id: str) -> Optional[dict]:
        result = await self._q(
            "SELECT * FROM $rid",
            {"rid": self._rid_obj(self._custom_stage_rid(requirement_id, stage_id))},
        )
        return select_one(result)

    async def save_custom_stage(self, requirement_id: str, defn: Dict[str, Any]) -> dict:
        """UPSERT 一条自定义阶段定义（整条替换，含 requirement_id 便于按需求列举）。"""
        stage_id = defn["id"]
        data = dict(defn)
        data["requirement_id"] = norm_mid(requirement_id)
        data["stage_id"] = stage_id
        await self._q(
            "UPSERT $rid CONTENT $data",
            {"rid": self._rid_obj(self._custom_stage_rid(requirement_id, stage_id)),
             "data": data},
        )
        return data

    async def delete_custom_stage(self, requirement_id: str, stage_id: str) -> None:
        await self._q(
            "DELETE $rid",
            {"rid": self._rid_obj(self._custom_stage_rid(requirement_id, stage_id))},
        )

    async def list_custom_stages(self, requirement_id) -> list:
        """某需求下全部自定义阶段定义。"""
        mid = norm_mid(requirement_id)
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM requirement_custom_stages WHERE requirement_id = $mid",
            {"mid": mid},
        ))
        return list(parse_records(res) or [])

    async def list_all_custom_stages(self) -> list:
        """全表扫描（服务启动预热实例缓存；数据量小，仅启动一次）。"""
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM requirement_custom_stages", {}
        ))
        return list(parse_records(res) or [])
