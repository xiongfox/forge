"""台账状态读写与访问器。"""

import asyncio
import logging

from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID

from .rows import parse_ledger_status

logger = logging.getLogger(__name__)

class LedgerStateMixin:
    """台账状态读写与访问器。"""

    async def get_ledger_state(self, requirement_id: str) -> Dict[str, Any]:
        try:
            st = await self.state.get_state(requirement_id, LEDGER_STAGE_ID, None)
        except Exception as e:
            logger.warning(f"[ledger] 读取交互契约台账失败（req={requirement_id}）: {e}")
            return {}
        return st or {}

    async def _save_ledger_state(self, requirement_id: str, state: Dict[str, Any]) -> None:
        # 直接走 _persist（不走 save_draft）：台账状态由条目闭环情况决定，不能被置为 draft；
        # codebase_id 固定 None → 落共享槽 stage_states:{mid}_interaction_ledger。
        await self.state._persist(requirement_id, LEDGER_STAGE_ID, state, None)

    async def ledger_bindings(self, requirement_id: str) -> List[Dict[str, Any]]:
        try:
            return await self.forge_db.list_codebase_bindings(requirement_id) or []
        except Exception as e:
            logger.warning(f"[ledger] 读取代码库绑定失败（台账入账跳过, req={requirement_id}）: {e}")
            return []

    async def is_multi_codebase(self, requirement_id: str) -> bool:
        """需求是否绑定了足够多的系统（≥ min_systems，默认 2）——单库需求全程零感知。"""
        bindings = await self.ledger_bindings(requirement_id)
        return len(bindings) >= max(2, self.ledger_min_systems())

    def entries_with_status(self, state: Dict[str, Any]) -> List[Dict[str, Any]]:
        """把文档里的实时状态叠加回 entries（文档是单一事实源）。"""
        entries = [dict(e) for e in (state or {}).get("entries") or []]
        status = parse_ledger_status((state or {}).get("draft_content")
                                     or (state or {}).get("confirmed_content") or "")
        for e in entries:
            live = status.get(e.get("id"))
            if live:
                e["status"] = live
        return entries

    async def get_ledger_entries(self, requirement_id: str) -> List[Dict[str, Any]]:
        entries = self.entries_with_status(await self.get_ledger_state(requirement_id))
        # 标注「悬空」：对端系统（peer_id）已不在绑定列表中——这类契约无法在 forge 内闭环，
        # 仍作为事实源展示给人工，但不会被投影进任何系统报告、也不会拦门禁（前端给出提醒）。
        try:
            bindings = await self.ledger_bindings(requirement_id)
        except Exception:
            bindings = []
        bound = {b.get("id") for b in bindings if b.get("id")}
        for e in entries:
            syms = e.get("systems") or []
            e["dangling"] = bool(syms) and any(s not in bound for s in syms)
        return entries

    async def _research_content(self, requirement_id: str, codebase_id: str) -> str:
        """取某系统 research 产出：draft 优先（最新工作副本），confirmed 兜底。

        draft 优先级与 confirm_pending_item / 看板口径一致：research 阶段用户逐条确认时
        内容仍在 draft 里，若只读 confirmed，单条确认触发的入账将永远拿到空内容。
        """
        st = await self.state.get_state(requirement_id, self.ledger_source_stage(),
                                        codebase_id) or {}
        return st.get("draft_content") or st.get("confirmed_content") or ""

    def _ledger_lock(self, requirement_id: str):
        """需求级写锁：A、B 两个系统的 research 可能同时确认（并行管道 / 并发请求）。

        台账是「读-改-写」共享产物，没有锁时两个系统会各自基于同一份旧账本归并，
        后写覆盖前写 → 丢条目。锁粒度取需求级（不是全局），不同需求互不阻塞。
        """
        locks = getattr(self, "_ledger_locks", None)
        if locks is None:
            locks = {}
            self._ledger_locks = locks
        key = str(requirement_id)
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock
