"""台账变更：重置 / 删除 / 归并 / 重建。"""

import logging

from datetime import datetime
from typing import (
    Any,
    Dict,
)
from ..stage_config import LEDGER_STAGE_ID

from .common import (
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    normalize_entry_id,
)
from .direction import direction_complete
from .render import (
    _ledger_downstream_stages,
    purge_ledger_from_document,
    render_ledger_doc,
)
from .rows import archive_ledger_content

logger = logging.getLogger(__name__)

class LedgerMutationMixin:
    """台账变更：重置 / 删除 / 归并 / 重建。"""

    async def reset_interaction_ledger(self, requirement_id: str,
                                       operator: str = "human") -> Dict[str, Any]:
        """清空台账并进入「已重置」状态（**不**自动重新入账）。

        与 `rebuild_interaction_ledger` 的分工：
          - 重建 = 清空 + 立刻按现有 research 重灌（research 已经是对的，只是条目脏）；
          - 清空 = 只清空，条目从零开始（弃用旧契约 / 想手工维护 / research 要整个重来）。

        三个必须做的事（缺一条就会留下隐患）：
          1. 旧文档归档（`archived_content` + `archived_history`），否则清空后无从追溯；
          2. 落 `cleared_at` → `ledger_auto_ingest_allowed` 返回 False，避免下次读取时
             懒入账把刚清掉的条目又填回来；
          3. 全部绑定系统自 plan 起标 stale —— 清空后门禁查不到「未闭环条目」会直接放行，
             若不标 stale，下游会拿着已经作废的契约静默通关。
        """
        st = await self.get_ledger_state(requirement_id) or {}
        now = datetime.now().isoformat()
        archived = ""
        async with self._ledger_lock(requirement_id):
            # 锁内重读：并发确认 / 入账可能刚写过，归档必须以最新文档为准
            st = await self.get_ledger_state(requirement_id) or {}
            archived = archive_ledger_content(st, kind="reset", now=now)
            entries_before = len(self.entries_with_status(st))
            base = {
                "requirement_id": requirement_id,
                "stage_id": LEDGER_STAGE_ID,
                "codebase_id": "",
                "status": STATUS_DRAFT,
                "entries": [],
                "next_serial": 1,          # 重置语义：ID 从 C-1 重新发号
                "sources": {},             # 清水位线：下次入账按全量重算
                "draft_content": "",
                "confirmed_content": "",
                "revision": int(st.get("revision") or 0) + 1,
                "cleared_at": now,
                "cleared_by": operator,
                "virtual": True,
                "updated_at": now,
            }
            for k in ("archived_content", "archived_at", "archived_history"):
                if st.get(k):
                    base[k] = st[k]
            await self._save_ledger_state(requirement_id, base)
        logger.info(f"[ledger] 台账已清空（req={requirement_id}，原 {entries_before} 条，"
                    f"归档 {len(archived)} 字符）")
        await self._stale_all_systems(requirement_id)
        # 联动：各绑定系统下游文档里已渲染的台账投影块 / `[C-xx]` 待确认项一并摘除
        purged_docs = await self._purge_ledger_in_system_docs(requirement_id)
        return {"cleared": True, "entries_before": entries_before,
                "archived_len": len(archived), "cleared_at": now,
                "cleared_by": operator, "total": 0, "status": STATUS_DRAFT,
                "purged_docs": purged_docs}

    async def remove_interaction_entry(self, requirement_id: str, entry_id: str,
                                       codebase_id: str = None,
                                       allow_confirmed: bool = False) -> Dict[str, Any]:
        """删除单条台账条目（脏数据 / 重复条目 / 误入账时的最小粒度清理）。

        - **不复用 ID**：`next_serial` 保持高水位，被删的 `C-x` 永不再发给新条目
          （下游文档 / 评审记录里引用的 `C-x` 不会突然指向另一条契约）；
        - 删掉已确认条目 = 契约消失，须显式 `allow_confirmed` 才放行，并让全部系统
          自 plan 起 stale（下游不能继续按已删除的契约施工）；
        - 删空后状态回落 draft，同时落 `cleared_at`，避免懒入账把条目又拉回来。
        """
        eid = normalize_entry_id(entry_id)
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            entries = self.entries_with_status(state) if state else []
            if not entries:
                raise ValueError("跨系统交互契约台账为空，无可删除条目")
            target = next((e for e in entries if (e.get("id") or "").upper() == eid), None)
            if target is None:
                raise ValueError(f"台账中不存在条目：{entry_id}")
            was_confirmed = (target.get("status") or "") == STATUS_CONFIRMED
            if was_confirmed and not allow_confirmed:
                raise ValueError(
                    f"条目 {eid} 已确认，删除它等于单方面废弃一条已对齐的契约："
                    "请确认后重试（前端传 allow_confirmed=true），删除后全部系统自 plan 起标为待重跑")

            remaining = [e for e in entries if (e.get("id") or "").upper() != eid]
            now = datetime.now().isoformat()
            removed = list(state.get("removed_history") or [])
            removed.append({"id": eid, "iface": target.get("iface") or "",
                            "version": target.get("version"),
                            "was_confirmed": was_confirmed,
                            "detail": (target.get("detail") or "")[:500],
                            "at": now, "by": codebase_id or "human"})
            state["removed_history"] = removed[-20:]

            req = None
            try:
                req = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                req = None
            doc = render_ledger_doc(remaining, requirement_name=(req or {}).get("name") or "",
                                    revision=int(state.get("revision") or 0))
            all_confirmed = bool(remaining) and all(
                (e.get("status") or "") == STATUS_CONFIRMED for e in remaining)
            state.update({
                "requirement_id": requirement_id,
                "stage_id": LEDGER_STAGE_ID,
                "codebase_id": "",
                "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
                "draft_content": doc,
                "confirmed_content": doc if all_confirmed else "",
                "entries": remaining,
                "updated_at": now,
                "virtual": True,
            })
            if all_confirmed:
                state["confirmed_at"] = state.get("confirmed_at") or now
            else:
                state.pop("confirmed_at", None)
            if not remaining:
                # 删空 = 事实上的清空：不落标记的话，下一次读取会懒入账把条目全拉回来
                state["cleared_at"] = now
                state["sources"] = {}
            await self._save_ledger_state(requirement_id, state)

        if was_confirmed:
            await self._stale_all_systems(requirement_id)
            # 删的是已确认契约：下游文档里的投影块 / `[C-xx]` 行随契约消失而摘除
            purged_docs = await self._purge_ledger_in_system_docs(requirement_id)
        else:
            purged_docs = 0
        logger.info(f"[ledger] 条目 {eid} 已删除（req={requirement_id}，"
                    f"剩余 {len(remaining)} 条，已确认={was_confirmed}）")
        return {"removed": eid, "was_confirmed": was_confirmed,
                "total": len(remaining),
                "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
                "purged_docs": purged_docs}

    async def merge_interaction_entries(self, requirement_id: str, primary_id: str,
                                       duplicate_id: str, codebase_id: str = None) -> Dict[str, Any]:
        """把两条「其实是同一个接口」的契约合并为一条（保留主条目，删除重复条目）。

        适用场景：同一逻辑接口因 research 里写法不同（如 `PosPayController.singlePay()` 代码符号
        与 `pos/pay` URL 路径）被解析成两条独立契约——三级归并（字面/归一化/相似度≥0.82）对这两种
        文本差异极大的形式无能为力，只能靠人工点「合并」显式归并，避免误并两条不同接口。

        合并规则（主条目 = primary，被删 = duplicate）：
          - 主条目 iface 保留（如需改规范名，合并后用「修订契约」改）；
          - 来源 / 代码依据 / 系统 / 拓扑对（pair）取并集；
          - 契约要点按「来源系统」维度合并（duplicate 独有来源的描述并入主条目）；
          - 主条目缺方向而 duplicate 有 → 补全方向；
          - 任一参与条目曾确认 → 合并后主条目回落 draft 待重确认，且全部系统自 plan 起标 stale
            （契约已变，下游不能继续按被删那条施工）；被删的 C-x 编号不再复用。
        """
        pid = normalize_entry_id(primary_id)
        did = normalize_entry_id(duplicate_id)
        if pid == did:
            raise ValueError("主条目与重复条目不能相同")
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            entries = self.entries_with_status(state) if state else []
            if not entries:
                raise ValueError("跨系统交互契约台账为空，无可合并条目")
            primary = next((e for e in entries if (e.get("id") or "").upper() == pid), None)
            duplicate = next((e for e in entries if (e.get("id") or "").upper() == did), None)
            if primary is None:
                raise ValueError(f"台账中不存在主条目：{primary_id}")
            if duplicate is None:
                raise ValueError(f"台账中不存在重复条目：{duplicate_id}")

            now = datetime.now().isoformat()
            # 合并：来源 / 依据 / 系统 / 拓扑对 取并集
            primary_sources = list(primary.get("sources") or [])
            for s in (duplicate.get("sources") or []):
                if s not in primary_sources:
                    primary_sources.append(s)
            primary["sources"] = primary_sources

            primary_ev = list(primary.get("evidence") or [])
            for ev in (duplicate.get("evidence") or []):
                if ev not in primary_ev:
                    primary_ev.append(ev)
            if primary_ev:
                primary["evidence"] = primary_ev

            primary_systems = set(primary.get("systems") or [])
            primary_systems |= set(duplicate.get("systems") or [])
            primary["systems"] = sorted(primary_systems)
            primary_pair = set(primary.get("pair") or [])
            primary_pair |= set(duplicate.get("pair") or [])
            primary["pair"] = sorted(primary_pair)

            # 契约要点：按来源维度并入 duplicate 独有来源的描述
            details = dict(primary.get("details") or {})
            if not details and primary.get("detail"):
                details[primary.get("source") or "?"] = primary.get("detail")
            dup_details = dict(duplicate.get("details") or {})
            if not dup_details and duplicate.get("detail"):
                dup_details[duplicate.get("source") or "?"] = duplicate.get("detail")
            for k, v in dup_details.items():
                if k not in details:
                    details[k] = v
            primary["details"] = details
            # 主描述：保留主条目原描述（若为空才用 duplicate 的）；合并后附一行来源说明
            if not (primary.get("detail") or "").strip() and (duplicate.get("detail") or "").strip():
                primary["detail"] = duplicate.get("detail")
            merged_note = (f"（已合并原 {duplicate.get('id')}「{duplicate.get('iface') or ''}」"
                          f"的契约要点 / 代码依据 / 来源）")
            primary["detail"] = (primary.get("detail") or "").rstrip("；;。 ") + merged_note
            primary.pop("note", None)

            # 主条目缺方向而 duplicate 有 → 补全
            if not direction_complete(primary) and direction_complete(duplicate):
                for k in ("caller", "caller_id", "callee", "callee_id", "direction",
                          "peer", "peer_id"):
                    if duplicate.get(k) is not None:
                        primary[k] = duplicate[k]

            was_confirmed = ((primary.get("status") or "") == STATUS_CONFIRMED
                             or (duplicate.get("status") or "") == STATUS_CONFIRMED)
            # 合并后主条目回落 draft 待重确认（契约已变，须重新核对）
            primary["status"] = STATUS_DRAFT
            primary["version"] = max(int(primary.get("version") or 1),
                                    int(duplicate.get("version") or 1)) + 1
            primary["updated_at"] = now

            remaining = [e for e in entries if (e.get("id") or "").upper() != did]
            removed = list(state.get("removed_history") or [])
            removed.append({
                "id": did, "iface": duplicate.get("iface") or "",
                "version": duplicate.get("version"),
                "merged_into": pid,
                "was_confirmed": (duplicate.get("status") or "") == STATUS_CONFIRMED,
                "detail": (duplicate.get("detail") or "")[:500],
                "at": now, "by": codebase_id or "human",
            })
            state["removed_history"] = removed[-20:]

            req = None
            try:
                req = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                req = None
            doc = render_ledger_doc(remaining, requirement_name=(req or {}).get("name") or "",
                                    revision=int(state.get("revision") or 0))
            all_confirmed = bool(remaining) and all(
                (e.get("status") or "") == STATUS_CONFIRMED for e in remaining)
            state.update({
                "requirement_id": requirement_id,
                "stage_id": LEDGER_STAGE_ID,
                "codebase_id": "",
                "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
                "draft_content": doc,
                "confirmed_content": doc if all_confirmed else "",
                "entries": remaining,
                "updated_at": now,
                "virtual": True,
            })
            await self._save_ledger_state(requirement_id, state)

        if was_confirmed:
            await self._stale_all_systems(requirement_id)
            purged_docs = await self._purge_ledger_in_system_docs(requirement_id)
        else:
            purged_docs = 0
        logger.info(f"[ledger] 条目 {did} 已合并进 {pid}（req={requirement_id}，剩余 {len(remaining)} 条）")
        return {"merged": did, "into": pid, "was_confirmed": was_confirmed,
                "total": len(remaining),
                "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
                "purged_docs": purged_docs}

    async def _stale_all_systems(self, requirement_id: str) -> None:
        """把全部绑定系统自 plan 起标 stale（清空 / 删除已确认条目后调用）。

        台账为空时 `check_ledger_gate` 查不到未闭环条目 → 会直接放行；标 stale 是让
        「契约已经变了」这件事以阶段状态呈现出来，而不是静默通过。
        """
        if not self._propagate_enabled():
            return
        try:
            bindings = await self.ledger_bindings(requirement_id)
            targets = sorted({(b.get("id") or "") for b in bindings if b.get("id")})
            if not targets:
                return
            await self.mark_systems_stale(requirement_id, targets, source="interaction")
            logger.info(f"[ledger] 台账重置 → 系统 {targets} 自 plan 起标记 stale"
                        f"（req={requirement_id}）")
        except Exception as e:
            logger.warning(f"[ledger] 台账重置标记 stale 失败（req={requirement_id}）: {e}")

    async def _purge_ledger_in_system_docs(self, requirement_id: str) -> int:
        """清空 / 删除已确认条目后：把各绑定系统下游阶段文档里已渲染的台账投影块和
        `[C-xx]` 待确认项一并摘除，保持文档与台账联动（否则 stale 文档里仍残留已作废契约）。

        遍历 plan / design / build / review / test 各 (阶段, 系统) 记录，对 draft_content 与
        confirmed_content 各跑一次 `purge_ledger_from_document`；只有内容真的变化才回写。
        返回被修改的 (阶段, 系统) 记录数。
        """
        try:
            bindings = await self.ledger_bindings(requirement_id)
        except Exception:
            bindings = []
        if not bindings:
            return 0
        downstream = _ledger_downstream_stages(self)
        if not downstream:
            return 0
        try:
            states = await self.state.list_states(requirement_id)
        except Exception as e:
            logger.warning(f"[ledger] 读取阶段状态失败（跳过文档联动清理, req={requirement_id}）: {e}")
            return 0
        changed = 0
        for (sid, key_cb), rec in (states or {}).items():
            if sid not in downstream:
                continue
            new = dict(rec)
            dirty = False
            for field in ("draft_content", "confirmed_content"):
                content = new.get(field) or ""
                purged = purge_ledger_from_document(content)
                if purged != content:
                    new[field] = purged
                    dirty = True
            if not dirty:
                continue
            try:
                await self.state._persist(requirement_id, sid, new, key_cb or None)
                changed += 1
            except Exception as e:
                logger.warning(f"[ledger] 清理系统文档投影失败（req={requirement_id}, "
                               f"stage={sid}, cb={key_cb}）: {e}")
        if changed:
            logger.info(f"[ledger] 台账变更 → 已联动清理 {changed} 份系统文档的投影"
                        f"（req={requirement_id}）")
        return changed

    async def rebuild_interaction_ledger(self, requirement_id: str) -> Dict[str, Any]:
        """按当前各系统 research 重建台账（清空既有条目，ID 从 C-1 重排）。

        适用场景：历史条目由旧提示词 / 旧解析规则生成（没有方向、iface 解析错、
        契约里没有代码依据），继续在其上归并只会留下「永远无法确认」的僵尸条目。
        旧文档归档到 `archived_content`（保留可追溯），随后重新遍历各系统 research 入账。
        注意：已确认条目也会被清空——这是「重建」而非「归并」，前端须二次确认。
        """
        st = await self.get_ledger_state(requirement_id) or {}
        now = datetime.now().isoformat()
        async with self._ledger_lock(requirement_id):
            base = {
                "requirement_id": requirement_id,
                "stage_id": LEDGER_STAGE_ID,
                "codebase_id": "",
                "status": STATUS_DRAFT,
                "entries": [],
                "next_serial": 1,
                "sources": {},
                "draft_content": "",
                "confirmed_content": "",
                "revision": 0,
                "virtual": True,
                "updated_at": now,
            }
            archived = archive_ledger_content(st, kind="rebuild", now=now)
            for k in ("archived_content", "archived_at", "archived_history"):
                if st.get(k):
                    base[k] = st[k]
            await self._save_ledger_state(requirement_id, base)
        logger.info(f"[ledger] 台账已重置，准备按各系统 research 重建（req={requirement_id}, "
                    f"归档 {len(archived)} 字符）")
        res = await self.ingest_interaction_ledger(requirement_id)
        # ID 从 C-1 重排后，下游文档里旧的 [C-x] 编号指向的是别的契约 → 必须重跑
        await self._stale_all_systems(requirement_id)
        return {"archived_len": len(archived), **res}

    async def reset_requirement_outputs(self, requirement_id: str,
                                        operator: str = "human",
                                        clear_ledger: bool = True) -> Dict[str, Any]:
        """一键清空需求全部产出，回到「待运行」干净态（系统打磨阶段推倒重来用）。

        清空范围：
          - 六阶段产出文档（research / plan / design / build / review / test，按各绑定代码库独立记录）：
            直接删记录，删除后 list_stages 派生 status=pending、胶囊进度 waiting，与「从未运行」一致；
          - 阶段文档内的待确认事项 / 已确认事项：二者本是文档章节，文档被删即随之清空；
          - 跨系统交互契约台账：复用 `reset_interaction_ledger`（归档旧条目 + 落 cleared_at +
            全部系统 stale + 下游投影联动清理），ledger_enabled 关闭时不处理；
          - 评审范围待确认事项（review 阶段的待确认项之一）：随 review 阶段产出一并清空。

        不清空（保留配置）：代码库绑定 / 阶段提示词覆盖 / 需求原文 / 全局提示词。
        """
        summary: Dict[str, Any] = {"requirement_id": requirement_id}
        # 1) 台账先重置（此时还能清掉各阶段文档里的台账投影块，再删文档不浪费）
        ledger_summary = None
        if clear_ledger and self.ledger_enabled():
            ledger_summary = await self.reset_interaction_ledger(requirement_id, operator=operator)
        summary["ledger"] = ledger_summary
        # 2) 清空六阶段产出文档（跳过虚拟台账阶段，它已被上面单独处理）
        stages_cleared = await self.state.clear_stage_docs(
            requirement_id, except_stage_ids=[LEDGER_STAGE_ID])
        summary["stages_cleared"] = stages_cleared
        # 3) 清空评审范围待确认事项（review 阶段的待确认项之一）
        try:
            binds = await self.forge_db.list_codebase_bindings(requirement_id)
            cbs = {b.get("id") or "" for b in (binds or [])} | {""}
            scope_cleared = 0
            for cb in cbs:
                try:
                    await self.forge_db.delete_review_scope_state(requirement_id, cb or None)
                    scope_cleared += 1
                except Exception:
                    pass
            summary["review_scope_cleared"] = scope_cleared
        except Exception as e:
            logger.warning(f"[outputs] 清空评审范围待确认事项失败（req={requirement_id}）: {e}")
            summary["review_scope_cleared"] = 0
        logger.info(
            f"[outputs] 需求产出已全清（req={requirement_id}，阶段 {stages_cleared} 份"
            + (f"，台账 {ledger_summary.get('entries_before') if ledger_summary else 0} 条归档"
               if ledger_summary else "")
            + f"，评审范围 {summary.get('review_scope_cleared', 0)} 份）")
        return summary
