"""从 research 产出同步 / 入账。"""

import hashlib
import logging

from datetime import datetime
from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID

from .common import (
    STATUS_CONFIRMED,
    STATUS_DRAFT,
)
from .entries import parse_interaction_entries
from .merge import merge_entries
from .render import render_ledger_doc

logger = logging.getLogger(__name__)

class LedgerSyncMixin:
    """从 research 产出同步 / 入账。"""

    async def sync_ledger_from_research(self, requirement_id: str,
                                        codebase_id: str = None,
                                        force: bool = False) -> Dict[str, Any]:
        """把**某系统** research 产出中的交互章节同步进账本（入账的唯一实现）。

        - 仅当绑定 ≥ min_systems 个系统时启用——单系统不存在「跨系统契约」；
        - 以该系统的 research 内容签名为水位线，内容未变则跳过（force=True 强制重算）；
        - 归并见 merge_entries：新增 / 修订 / 冲突分别计数；
        - 修订与冲突会触发跨侧传导（对端系统自 plan 起标 stale + 评审范围签名失效）。
        """
        if not self.ledger_enabled():
            return {"enabled": False, "skipped": "disabled"}
        bindings = await self.ledger_bindings(requirement_id)
        if len(bindings) < max(2, self.ledger_min_systems()):
            return {"enabled": True, "skipped": "single_system", "systems": len(bindings)}
        if not codebase_id:
            # 未指定系统 → 退化为「全部系统各同步一次」
            return await self.ingest_interaction_ledger(requirement_id, force=force)
        src = next((b for b in bindings if (b.get("id") or "") == codebase_id), None)
        if src is None:
            logger.warning(f"[ledger] 系统 {codebase_id} 不在本需求绑定内，跳过入账"
                           f"（req={requirement_id}）")
            return {"enabled": True, "skipped": "unknown_system"}

        content = await self._research_content(requirement_id, codebase_id)
        if not content:
            return {"enabled": True, "skipped": "no_research"}
        # 解析在锁外（纯函数、无共享状态），只有「读账本 → 归并 → 落库」进临界区
        parsed = parse_interaction_entries(content, src, bindings)
        async with self._ledger_lock(requirement_id):
            return await self._sync_locked(requirement_id, codebase_id, parsed, bindings,
                                           content, force)

    async def _sync_locked(self, requirement_id: str, codebase_id: str,
                           parsed: List[Dict[str, Any]], bindings: List[Dict[str, Any]],
                           content: str, force: bool) -> Dict[str, Any]:
        """临界区：水位线判定 + 归并 + 落库 + 跨侧传导（调用方必须已持有 `_ledger_lock`）。"""
        state = await self.get_ledger_state(requirement_id) or {}
        watermark = dict(state.get("sources") or {})
        sig = hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
        if not force and (watermark.get(codebase_id) or {}).get("sig") == sig:
            return {"enabled": True, "skipped": "unchanged"}

        watermark[codebase_id] = {"sig": sig, "at": datetime.now().isoformat(),
                                  "stage": self.ledger_source_stage()}
        if not parsed:
            # 解析不出条目也要刷水位线，否则每次确认 / 每次 GET 都会重复解析同一份文档
            if state.get("entries"):
                state["sources"] = watermark
                await self._save_ledger_state(requirement_id, state)
            return {"enabled": True, "skipped": "no_entries",
                    "total": len(state.get("entries") or [])}

        prev_entries = self.entries_with_status(state)
        prev_status = {e.get("id"): e.get("status") for e in prev_entries}
        entries, changes, next_serial = merge_entries(
            prev_entries, prev_status, parsed, int(state.get("next_serial") or 1),
            removed=state.get("removed_history") or [])
        revision = int(state.get("revision") or 0) + 1
        req = None
        try:
            req = await self.forge_db.get_requirement(requirement_id)
        except Exception:
            req = None
        doc = render_ledger_doc(entries, requirement_name=(req or {}).get("name") or "",
                                revision=revision)
        all_confirmed = bool(entries) and all(
            (e.get("status") or "") == STATUS_CONFIRMED for e in entries)
        now = datetime.now().isoformat()
        state.update({
            "requirement_id": requirement_id,
            "stage_id": LEDGER_STAGE_ID,
            "codebase_id": "",
            "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
            "draft_content": doc,
            "confirmed_content": doc if all_confirmed else "",
            "entries": entries,
            "next_serial": next_serial,
            "sources": watermark,
            "revision": revision,
            "updated_at": now,
            "virtual": True,     # 需求级虚拟阶段（非管道阶段，前端按此区别渲染）
        })
        if all_confirmed:
            state["confirmed_at"] = now
        # 重新入过账 → 「已清空」语义结束（懒惰入账恢复可用），stale 标记也被新产物覆盖
        for k in ("stale", "stale_from", "stale_at", "cleared_at", "cleared_by"):
            state.pop(k, None)
        await self._save_ledger_state(requirement_id, state)

        if changes.get("suppressed"):
            logger.info(f"[ledger] 本次入账跳过 {len(changes['suppressed'])} 条曾被人工删除的契约"
                        f"（req={requirement_id}, codebase={codebase_id}）")
        touched = changes["revised"] + changes["conflict"]
        if touched:
            await self._propagate_ledger_changes(requirement_id, entries, touched,
                                                 exclude_system=codebase_id)
        logger.info(f"[ledger] 入账（req={requirement_id}, codebase={codebase_id}）："
                    f"新增 {len(changes['added'])} / 修订 {len(changes['revised'])} / "
                    f"冲突 {len(changes['conflict'])}，共 {len(entries)} 条")
        return {"enabled": True, "revision": revision, "total": len(entries),
                "added": len(changes["added"]), "revised": len(changes["revised"]),
                "conflict": len(changes["conflict"]),
                # 曾被人工删除且内容未变的条目：本次入账主动跳过（墓碑）
                "suppressed": len(changes.get("suppressed") or []),
                "content": doc}

    async def ingest_interaction_ledger(self, requirement_id: str,
                                        force: bool = False) -> Dict[str, Any]:
        """遍历所有绑定系统，逐个同步入账（汇总计数）。

        单系统串行即可（一般 2~5 个系统）；每个系统独立事务，某个解析失败不影响其余系统。
        """
        if not self.ledger_enabled():
            return {"enabled": False, "skipped": "disabled"}
        bindings = await self.ledger_bindings(requirement_id)
        if len(bindings) < max(2, self.ledger_min_systems()):
            return {"enabled": True, "skipped": "single_system", "systems": len(bindings)}
        total = {"added": 0, "revised": 0, "conflict": 0, "suppressed": 0}
        systems = 0
        content = ""
        revision = 0
        for b in bindings:
            try:
                res = await self.sync_ledger_from_research(
                    requirement_id, b.get("id") or "", force=force)
            except Exception as e:
                logger.warning(f"[ledger] 系统 {b.get('id')} 入账失败（非致命）: {e}")
                continue
            if res.get("skipped"):
                continue
            systems += 1
            for k in total:
                total[k] += int(res.get(k) or 0)
            content = res.get("content") or content
            revision = res.get("revision") or revision
        st = await self.get_ledger_state(requirement_id) or {}
        return {"enabled": True, "systems_synced": systems, "revision": revision,
                "total": len(st.get("entries") or []), **total,
                "content": content or (st.get("draft_content") or "")}
