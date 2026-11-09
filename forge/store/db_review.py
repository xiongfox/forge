"""评审范围状态与静态发现。"""

import logging

from datetime import datetime
from typing import (
    Optional,
    Dict,
    Any,
    List,
)

from .common import (
    _sys_suffix,
    norm_mid,
    select_one,
    strip_mid,
)

logger = logging.getLogger(__name__)

class ReviewRepoMixin:
    """评审范围状态与静态发现。"""

    @staticmethod
    def _scope_rid(requirement_id: str, codebase_id: str = None) -> str:
        # 与阶段状态同款：按 (需求, 系统) 拆分，各代码库各自确认自己的评审范围
        # （分支 / 本地路径 / 时间范围 / 关键字本就因库而异）。
        base = f"review_scope_states:{strip_mid(requirement_id)}"
        suf = _sys_suffix(codebase_id)
        return f"{base}_{suf}" if suf else base

    async def get_review_scope_state(self, requirement_id: str,
                                     codebase_id: str = None) -> Optional[dict]:
        """读取**某系统**的评审范围确认状态。结构：
        {requirement_id, signature, items: {scope_key: {confirmation, confirmed_at}},
         confirmed_at} —— items 按「待确认事项」逐项记录用户确认（含自定义输入），
         signature 为确认时的范围签名（不一致即整体失效）。无则返回 None。

        codebase_id 为空时读写「无系统」共享记录（兼容升级前单代码库数据）。
        """
        result = await self._q("SELECT * FROM $rid",
                               {"rid": self._rid_obj(self._scope_rid(requirement_id, codebase_id))})
        return select_one(result)

    async def save_review_scope_state(self, requirement_id: str, data: dict,
                                      codebase_id: str = None) -> dict:
        """覆盖写入**某系统**的评审范围确认状态（signature / items / confirmed_at）。"""
        rid = self._scope_rid(requirement_id, codebase_id)
        data = dict(data)
        # 归一化：字段要能被「按需求清理悬空记录」按 requirements:<id> 同口径匹配
        data["requirement_id"] = norm_mid(requirement_id)
        if codebase_id:
            data["codebase_id"] = codebase_id
        # P1-7：UPSERT 幂等覆盖，去掉原 DELETE+CREATE 两连发
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": data})
        return data

    async def delete_review_scope_state(self, requirement_id: str,
                                        codebase_id: str = None) -> bool:
        """清除**某系统**的评审范围确认状态（如绑定被改需重新确认）。

        codebase_id 为空时清除「无系统」共享记录。
        """
        rid = self._scope_rid(requirement_id, codebase_id)
        await self._q("DELETE $rid", {"rid": self._rid_obj(rid)})
        return True

    @staticmethod
    def _findings_rid(requirement_id: str) -> str:
        return f"review_findings:{strip_mid(requirement_id)}"

    async def get_review_findings(self, requirement_id: str) -> Optional[dict]:
        """读取某需求的评审发现（含抽取字段与逐条修复状态）。无则返回 None。"""
        result = await self._q("SELECT * FROM $rid",
                               {"rid": self._rid_obj(self._findings_rid(requirement_id))})
        return select_one(result)

    async def save_review_findings(self, requirement_id: str, content_hash: str,
                                  findings: List[dict]) -> dict:
        """覆盖写入某需求的评审发现（按 content_hash 标记来源版本；评审报告变更即重抽）。"""
        rid = self._findings_rid(requirement_id)
        data = {
            "requirement_id": norm_mid(requirement_id),
            "content_hash": content_hash,
            "findings": findings,
            "updated_at": datetime.now().isoformat(),
        }
        # P1-7：UPSERT 幂等覆盖
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": data})
        return data

    async def patch_review_finding(self, requirement_id: str, finding_id: str,
                                  patch: Dict[str, Any]) -> Optional[dict]:
        """更新单条发现的修复状态（fix_status / fix_diff / fix_error / fix_at）。"""
        doc = await self.get_review_findings(requirement_id)
        if not doc:
            return None
        findings = doc.get("findings") or []
        changed = False
        for f in findings:
            if str(f.get("id")) == str(finding_id):
                f.update(patch)
                changed = True
                break
        if changed:
            await self.save_review_findings(requirement_id, doc.get("content_hash", ""), findings)
        return doc
