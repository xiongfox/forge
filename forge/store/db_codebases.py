"""需求 ↔ 代码库绑定。"""

import logging

from .common import (
    norm_mid,
    parse_records,
    record_id_to_str,
    safe_rid,
)

logger = logging.getLogger(__name__)

class CodebasesRepoMixin:
    """需求 ↔ 代码库绑定。"""

    async def list_codebase_bindings(self, requirement_id: str):
        mid = norm_mid(requirement_id)
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM requirement_codebases WHERE requirement_id = $mid ORDER BY created_at ASC",
            {"mid": mid},
        ))
        records = parse_records(res)
        # id 归一化为字符串：前端解绑按此 id 拼 DELETE URL，必须是可编码的字符串
        for rec in records:
            if isinstance(rec, dict):
                rec["id"] = record_id_to_str(rec.get("id"))
        return records

    async def add_codebase_binding(self, record_id: str, data: dict):
        # requirement_id 归一化（见 norm_mid）：保证新绑定与既有绑定（requirements:<id>）
        # 同口径存储，避免后续重跑又查不到。
        if isinstance(data, dict) and "requirement_id" in data:
            rid = norm_mid(data["requirement_id"])
            if rid != data["requirement_id"]:
                data = {**data, "requirement_id": rid}
        await self._q("CREATE $rid CONTENT $data",
                      {"rid": self._rid_obj(record_id), "data": data})

    async def delete_codebase_binding(self, record_id: str):
        rid = str(record_id).strip()
        # 防御：允许传裸 record id（无表前缀时自动补全），与 add 生成的全 id 两种形式都能删
        if rid and ":" not in rid:
            rid = f"requirement_codebases:{rid}"
        rid = safe_rid(rid, expect="requirement_codebases")
        # 先查存在性：SurrealDB 的 DELETE 对不存在的 record 静默无操作，
        # 不校验会把「删了个不存在」也报成功，用户侧表现为点了没反应还提示成功。
        existing = await self._q("SELECT * FROM $rid", {"rid": self._rid_obj(rid)})
        rows = []
        if isinstance(existing, list) and existing:
            first = existing[0]
            if isinstance(first, dict) and isinstance(first.get("result"), list):
                rows = first["result"]
            else:
                rows = existing
        if not rows:
            raise ValueError(f"代码库绑定不存在或已解绑: {record_id}")
        await self._q("DELETE $rid", {"rid": self._rid_obj(rid)})

    async def update_codebase_binding(self, record_id: str, data: dict):
        """更新已绑定代码库的可编辑字段（name / git_url / branch / local_path / owner /
        setup / verify / needs）。

        与 delete 同口径先校验存在性：SurrealDB 的 UPDATE 带 UPSERT 语义，对不存在的
        record 会静默新建一条，不校验会把「改了个不存在的绑定」也报成成功。
        只覆盖可编辑字段，id / requirement_id / created_at 保持原值。
        """
        rid = str(record_id).strip()
        # 与 delete 一致：允许传裸 record id（无表前缀时自动补全）
        if rid and ":" not in rid:
            rid = f"requirement_codebases:{rid}"
        rid = safe_rid(rid, expect="requirement_codebases")

        existing = await self._q("SELECT * FROM $rid", {"rid": self._rid_obj(rid)})
        rows = []
        if isinstance(existing, list) and existing:
            first = existing[0]
            if isinstance(first, dict) and isinstance(first.get("result"), list):
                rows = first["result"]
            else:
                rows = existing
        if not rows:
            raise ValueError(f"代码库绑定不存在或已解绑: {record_id}")

        patch = {
            k: v
            for k, v in (data or {}).items()
            if k in {"name", "git_url", "branch", "local_path", "owner",
                     "setup", "verify", "needs"}
        }
        if not patch:
            raise ValueError("没有可更新的字段")
        await self._q("UPDATE $rid MERGE $patch", {"rid": self._rid_obj(rid), "patch": patch})
