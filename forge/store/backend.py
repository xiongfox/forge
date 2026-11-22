"""存储后端接口抽象（G13）。

将「阶段状态」的原始读写从 `StageStateStore` 中剥离为可插拔后端，解决原
`stage_store.py` 里 SurrealDB 与本地文件分支**逐方法交错**的问题（G13：状态层双实现交错）。

- `StorageBackend`：抽象基类，定义阶段状态的四个原始读写原语。
- `FileStorageBackend`：本地 JSON 文件实现（无 DB 的演示 / 兜底模式）。
- `SurrealStorageBackend`：SurrealDB 实现（生产模式）。

`StageStateStore` 只依赖 `StorageBackend` 接口；运行模式（DB / 文件）由注入的后端决定。
fail-closed 语义（已配置 DB 时读写失败即上抛，绝不静默回落文件）由各后端的真实 I/O
自然保证，编排层不再需要 `if self.forge_db:` 分支。

契约要点（两后端必须一致）：
- 多代码库下阶段按 `(需求, 阶段, 系统)` 独立存储，互不覆盖；
- 读取带「历史无系统共享记录」回落（升级前的单记录旧数据仍可展示）；
- `list_stage_states` 返回复合主键 `(stage_id, codebase_id)` 字典。
"""

import json
import logging
import os
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Dict,
    Optional,
    Tuple,
)

from .common import (
    _sys_suffix,
    norm_mid,
)
from .forge_db import ForgeDB

logger = logging.getLogger(__name__)


def stage_state_rid(requirement_id, stage_id: str, codebase_id: str = None) -> str:
    """阶段状态 record id（**唯一生成点**）。

    codebase_id 非空 → `stage_states:{mid}_{stage}_{sys_suffix}`（系统维度独立记录）；
    为空 → `stage_states:{mid}_{stage}`（无系统共享记录，向后兼容旧数据）。

    抽成模块函数的原因：控制面构建执行快照时要用**同一个** rid 索引状态，
    若快照侧另写一套拼接逻辑，稍有出入就会出现「快照里有这条、Agent 按 rid 取不到」，
    表现为上游已确认却判成未确认——这类问题肉眼极难定位，故只留一处。
    """
    clean_mid = norm_mid(requirement_id).replace("requirements:", "")
    suf = _sys_suffix(codebase_id)
    rid = f"stage_states:{clean_mid}_{stage_id}"
    if suf:
        rid += f"_{suf}"
    return rid


class StorageBackend(ABC):
    """阶段状态原始读写的统一接口。"""

    @abstractmethod
    async def get_stage_state(
        self, requirement_id, stage_id: str, codebase_id: str = None
    ) -> Optional[Dict[str, Any]]:
        """读取阶段状态；含历史「无系统」共享记录回落；记录不存在返回 None。"""
        raise NotImplementedError

    @abstractmethod
    async def list_stage_states(
        self, requirement_id
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """列举某需求全量阶段状态，复合主键 key = (stage_id, codebase_id)。"""
        raise NotImplementedError

    @abstractmethod
    async def save_stage_state(
        self, requirement_id, stage_id: str,
        state: Dict[str, Any], codebase_id: str = None,
    ):
        """按 (需求, 阶段, 系统) 主键写入阶段状态（幂等覆盖）。"""
        raise NotImplementedError

    @abstractmethod
    async def delete_stage_states(
        self, requirement_id, except_stage_ids: Tuple[str, ...] = ()
    ) -> int:
        """删除某需求全部阶段产出文档（except_stage_ids 中的虚拟阶段除外），返回删除数。"""
        raise NotImplementedError

    @abstractmethod
    async def delete_stage_state_for_stage(self, requirement_id, stage_id: str) -> int:
        """只删某需求下指定阶段的所有 (阶段, 系统) 状态记录，返回删除数。

        用于删除自定义阶段时级联清理其遗留产出，避免 stage_states 成为永久孤儿
        （停用时保留产出，删除定义则不再有可挂载的阶段）。
        """
        raise NotImplementedError


class FileStorageBackend(StorageBackend):
    """本地 JSON 文件实现。

    文件名规则：`{mid}__{stage_id}[__{sys_suffix}].json`；读不到时回落历史无系统共享记录
    （文件名无后缀）。与历史 `StageStateStore` 文件兜底行为完全等价。
    """

    def __init__(self, state_dir: str = None):
        self.state_dir = Path(state_dir or (
            Path(os.environ.get("FORGE_STATE_DIR", ""))
            or Path.cwd() / "data" / "stage_states"))
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def _file_path(self, requirement_id, stage_id: str, codebase_id: str = None) -> Path:
        clean_mid = norm_mid(requirement_id).replace("requirements:", "")
        suf = _sys_suffix(codebase_id)
        return self.state_dir / f"{clean_mid}__{stage_id}{('__' + suf) if suf else ''}.json"

    def _file_list(self, requirement_id) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """列举某需求全部阶段状态文件，key 为 (stage_id, codebase_id) 元组。

        文件名规则：`{mid}__{stage_id}[__{sys_suffix}].json`；无后缀段即「无系统」共享记录
        （codebase_id 为空字符串）。按元组 key 返回，供 list_stage_states 聚合成复合主键视图。
        """
        clean_mid = norm_mid(requirement_id).replace("requirements:", "")
        out = {}
        for p in self.state_dir.glob(f"{clean_mid}__*.json"):
            stem = p.stem.split("__", 1)[1] if "__" in p.stem else p.stem
            # stem 形如 `{stage_id}` 或 `{stage_id}__{sys_suffix}`
            parts = stem.split("__", 1)
            sid = parts[0]
            # 文件名后缀只是「安全化」后的短后缀；key 必须用记录内保存的完整
            # codebase_id，才能与 SurrealDB 模式的复合键口径一致（否则聚焦系统
            # 视角 list_states_for_system 与胶囊进度会用两套 key 互相取不到）。
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            cb = (rec.get("codebase_id") if isinstance(rec, dict) else None) or (
                parts[1] if len(parts) > 1 else "")
            out[(sid, cb)] = rec
        return out

    async def get_stage_state(
        self, requirement_id, stage_id: str, codebase_id: str = None
    ) -> Optional[Dict[str, Any]]:
        p = self._file_path(requirement_id, stage_id, codebase_id)
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
        # 历史遗留无系统共享记录（文件名无后缀）回落
        if codebase_id:
            p0 = self._file_path(requirement_id, stage_id, None)
            if p0.exists():
                try:
                    return json.loads(p0.read_text(encoding="utf-8"))
                except Exception:
                    return None
        return None

    async def list_stage_states(
        self, requirement_id
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        return self._file_list(requirement_id)

    async def save_stage_state(
        self, requirement_id, stage_id: str,
        state: Dict[str, Any], codebase_id: str = None,
    ):
        p = self._file_path(requirement_id, stage_id, codebase_id)
        p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    async def delete_stage_states(
        self, requirement_id, except_stage_ids: Tuple[str, ...] = ()
    ) -> int:
        states = self._file_list(requirement_id)
        removed = 0
        for (sid, cb), _rec in states.items():
            if sid in (except_stage_ids or ()):
                continue
            try:
                p = self._file_path(requirement_id, sid, cb)
                if p.exists():
                    p.unlink()
                removed += 1
            except Exception as e:
                logger.warning(f"清空阶段产出文件失败（req={requirement_id}, stage={sid}）: {e}")
        return removed

    async def delete_stage_state_for_stage(self, requirement_id, stage_id: str) -> int:
        removed = 0
        for (sid, cb), _rec in self._file_list(requirement_id).items():
            if sid != stage_id:
                continue
            try:
                p = self._file_path(requirement_id, sid, cb)
                if p.exists():
                    p.unlink()
                    removed += 1
            except Exception as e:
                logger.warning(
                    f"删除自定义阶段产出失败（req={requirement_id}, stage={sid}）: {e}")
        return removed


class SurrealStorageBackend(StorageBackend):
    """SurrealDB 实现（生产模式）。

    fail-closed：DB 不可达 / 查询失败即上抛（不静默回落文件），与历史 `StageStateStore`
    「已配置 DB 时读取失败直接 raise」语义一致。
    """

    def __init__(self, forge_db: ForgeDB):
        self.forge_db = forge_db

    def _state_rid(self, requirement_id, stage_id: str, codebase_id: str = None) -> str:
        """阶段状态 record id（生成逻辑见模块级 `stage_state_rid`）。"""
        return stage_state_rid(requirement_id, stage_id, codebase_id)

    async def get_stage_state(
        self, requirement_id, stage_id: str, codebase_id: str = None
    ) -> Optional[Dict[str, Any]]:
        try:
            await self.forge_db.ensure_schema()
            # 优先取本系统的独立记录（多代码库各自一份产出）
            rec = await self.forge_db.get_stage_state(
                self._state_rid(requirement_id, stage_id, codebase_id))
            if rec is not None:
                return rec
            # 历史遗留：本需求仅有「无系统」共享记录（codebase_id 未入主键），
            # 多代码库升级后回落展示，首次按系统保存/确认即固化为该系统独立记录。
            if codebase_id:
                rec = await self.forge_db.get_stage_state(
                    self._state_rid(requirement_id, stage_id, None))
                if rec is not None:
                    return rec
            return None
        except Exception as e:
            # 已配置 SurrealDB 但读取失败时，【禁止】静默回落文件兜底
            raise RuntimeError(
                f"SurrealDB 读取阶段状态失败（requirement={requirement_id}, "
                f"stage={stage_id}, codebase={codebase_id}）: {e}") from e

    async def list_stage_states(
        self, requirement_id
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        try:
            await self.forge_db.ensure_schema()
            return await self.forge_db.list_stage_states(requirement_id)
        except Exception as e:
            raise RuntimeError(
                f"SurrealDB 列举阶段状态失败（requirement={requirement_id}）: {e}") from e

    async def save_stage_state(
        self, requirement_id, stage_id: str,
        state: Dict[str, Any], codebase_id: str = None,
    ):
        await self.forge_db.ensure_schema()
        # 按 (需求, 阶段, 系统) 主键落库
        rid = self._state_rid(requirement_id, stage_id, codebase_id)
        await self.forge_db.upsert_stage_state(rid, state)

    async def delete_stage_states(
        self, requirement_id, except_stage_ids: Tuple[str, ...] = ()
    ) -> int:
        await self.forge_db.ensure_schema()
        states = await self.forge_db.list_stage_states(requirement_id)
        # states 的键为复合元组 (stage_id, codebase_id)，需双层解包
        total = sum(1 for (sid, _cb), _rec in (states or {}).items()
                    if sid not in (except_stage_ids or ()))
        if total == 0:
            return 0
        params: Dict[str, Any] = {"mid": norm_mid(requirement_id)}
        placeholders = []
        for i, e in enumerate(except_stage_ids or ()):
            params[f"exc{i}"] = e
            placeholders.append(f"stage_id != $exc{i}")
        where_exc = (" AND " + " AND ".join(placeholders)) if placeholders else ""
        await self.forge_db._q(
            f"DELETE stage_states WHERE requirement_id = $mid{where_exc}", params)
        return total

    async def delete_stage_state_for_stage(self, requirement_id, stage_id: str) -> int:
        await self.forge_db.ensure_schema()
        states = await self.forge_db.list_stage_states(requirement_id)
        total = sum(1 for (sid, _cb) in (states or {}) if sid == stage_id)
        if total == 0:
            return 0
        await self.forge_db._q(
            "DELETE stage_states WHERE requirement_id = $mid AND stage_id = $sid",
            {"mid": norm_mid(requirement_id), "sid": stage_id})
        return total
