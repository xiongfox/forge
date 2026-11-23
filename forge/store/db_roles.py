"""角色注册表（`roles`）与配置快照（`config_snapshots`）。

## 为什么要入库

`config/agents.yaml` 原本是角色人格的**唯一事实源**，而它是磁盘文件：服务端进程改的
是自己那份，执行节点读的是它那份——配置分叉且**不报错**（方案 §2.2-②）。入库后
`agents.yaml` 降级为「首启种子 + 导出产物」，运行时事实源只有一处：本表。

## 为什么存 `version`

人格改了但版本不变，就无法回答「这次产出用的是哪版人格」。`version` 单调递增，
`config_version` 指纹把它算进去（见 `agent_snapshot.compute_config_version`），
执行记录因此可回溯。

## 为什么 `config_snapshots` 按 version 去重

同一次执行可能要重取快照（断线重试 / Agent 重启）。若每次覆盖写这一行，历史版本
就被抹掉了；而「重放某次产出」恰恰需要当时那份配置。故本表**首次写入即固定**：
同 version 第二次写入不覆盖、不报错。
"""

import logging
import re
from typing import Any, Dict, List, Optional

from .common import parse_records, select_one

logger = logging.getLogger(__name__)

# 可变字段闭集：写入口只接受这些键，避免把 id / version 之类由服务端维护的字段写坏
ROLE_FIELDS = (
    "label", "system_prompt", "allowed_tools", "version", "builtin",
    "created_at", "updated_at", "updated_by",
)

# 角色 id 同时是提示词文件名片段（`<stage>.<role>.prompt.md`）与覆盖键，
# 只允许小写标识符——放宽白名单会让「角色 id」变成任意字符串，改名风险不降反升。
_ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_VERSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class RolesRepoMixin:
    """角色注册表与配置快照的持久化。"""

    # ------------------------------------------------------------------
    # 角色
    # ------------------------------------------------------------------
    @staticmethod
    def role_rid(role_id) -> str:
        """role_id → `roles:<id>`（先过白名单，拒绝一切 SurrealQL 元字符）。"""
        s = str(role_id or "").strip()
        if not _ROLE_ID_RE.match(s):
            raise ValueError(
                f"非法的角色 id: {role_id!r}（仅允许小写字母开头、字母数字下划线，≤64 字符）")
        return f"roles:{s}"

    async def list_roles(self) -> List[dict]:
        """全部角色（按 role_id 排序，保证管理端列表与导出稳定）。"""
        res = await self._q("SELECT * FROM roles ORDER BY role_id ASC")
        return parse_records(res)

    async def get_role(self, role_id) -> Optional[dict]:
        res = await self._q("SELECT * FROM $rid",
                            {"rid": self._rid_obj(self.role_rid(role_id))})
        return select_one(res)

    async def save_role(self, role_id, data: Dict[str, Any]) -> dict:
        """整体覆盖写一个角色（调用方负责算好 version / updated_at / updated_by）。

        用 UPSERT：新建与更新同一句话，避免「先查再决定 CREATE 还是 UPDATE」之间
        被另一个写者插进来。
        """
        rid = self.role_rid(role_id)
        patch = {k: v for k, v in (data or {}).items() if k in ROLE_FIELDS}
        patch["role_id"] = rid.split(":", 1)[1]
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": patch})
        return {**patch, "id": rid}

    async def delete_role(self, role_id) -> bool:
        """删除角色。引用拦截在 `role_service.delete_role`（需要读阶段配置），不在这里。"""
        rid = self.role_rid(role_id)
        existing = await self.get_role(role_id)
        if not existing:
            return False
        await self._q("DELETE $rid", {"rid": self._rid_obj(rid)})
        return True

    async def count_roles(self) -> int:
        """角色数量（用于判断「是否需要从种子文件播种」）。

        不用 `SELECT count() ... GROUP ALL`：全表就十几行，取回来数长度更省事，
        也避免依赖聚合语法（本工程别处一处都没用过，不为此开先例）。
        """
        return len(await self.list_roles())

    # ------------------------------------------------------------------
    # 配置快照（按 version 去重，供重放与审计）
    # ------------------------------------------------------------------
    @staticmethod
    def config_snapshot_rid(version) -> str:
        s = str(version or "").strip()
        if not _VERSION_RE.match(s):
            raise ValueError(f"非法的配置版本号: {version!r}")
        return f"config_snapshots:{s}"

    async def get_config_snapshot(self, version) -> Optional[dict]:
        if not version:
            return None
        res = await self._q("SELECT * FROM $rid",
                            {"rid": self._rid_obj(self.config_snapshot_rid(version))})
        return select_one(res)

    async def save_config_snapshot(self, version, data: Dict[str, Any]) -> bool:
        """首次写入某版本快照；已存在则**不覆盖**（返回 False）。

        为什么不用 UPSERT：同一 version 的配置理应是同一份内容，覆盖写只会在
        「哈希碰撞 / 计算口径被改」时静默改掉历史证据。已存在即视为已记录。
        """
        if not version:
            return False
        rid = self.config_snapshot_rid(version)
        if await self.get_config_snapshot(version):
            return False
        await self._q("CREATE $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": dict(data or {})})
        return True

    async def list_config_snapshots(self, limit: int = 20) -> List[dict]:
        """最近的配置快照（按写入时间倒序）。"""
        res = await self._q("SELECT * FROM config_snapshots ORDER BY created_at DESC")
        rows = parse_records(res)
        return rows[:max(1, int(limit or 20))]
