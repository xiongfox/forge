"""条目级确认与向对端系统传导。"""

import logging

from datetime import datetime
from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID
from ..stage_constants import normalize_decision_text

from .common import (
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    contract_body_without_direction,
    normalize_entry_id,
)
from .direction import (
    direction_complete,
    parse_declared_direction,
)
from .entries import (
    has_code_evidence,
    parse_code_evidence,
)
from .flow import _derive_iface_code
from .render import render_ledger_doc
from .rows import parse_ledger_rows

logger = logging.getLogger(__name__)

class LedgerConfirmMixin:
    """条目级确认与向对端系统传导。"""

    async def confirm_interaction_entry(self, requirement_id: str, entry_id: str,
                                        resolution: str = None,
                                        codebase_id: str = None,
                                        iface: str = None) -> Dict[str, Any]:
        """确认单条台账条目（draft / conflict → confirmed），可选带入人工裁决契约。

        - 表格值优先：先用 `parse_ledger_rows` 把用户可能手工改过的表格读回来，再落库；
        - `resolution` 非空且与当前契约不同 → 用人工裁决值覆盖 detail（并标记 `*` 为共同基线），
          版本 +1 —— 这次修订会传导到对端系统；
        - 确认后重渲染台账文档（清单勾选状态与表格同步），不做「条目重新入账」。
        """
        # 与入账共用需求级写锁：确认与另一系统的入账并发时，不能互相覆盖（读-改-写）
        async with self._ledger_lock(requirement_id):
            return await self._confirm_entry_locked(
                requirement_id, entry_id, resolution, codebase_id, iface)

    async def _confirm_entry_locked(self, requirement_id: str, entry_id: str,
                                    resolution: str, codebase_id: str,
                                    iface: str = None) -> Dict[str, Any]:
        """临界区实现（调用方必须已持有 `_ledger_lock`）。"""
        state = await self.get_ledger_state(requirement_id)
        entries = self.entries_with_status(state) if state else []
        if not entries:
            raise ValueError("跨系统交互契约台账为空，无法确认条目")
        eid = normalize_entry_id(entry_id)
        target = next((e for e in entries if (e.get("id") or "").upper() == eid), None)
        if target is None:
            raise ValueError(f"台账中不存在条目：{entry_id}")

        # 表格优先：手工改过表格（UI 未开放，但数据修复场景存在）时以表格为准
        rows = parse_ledger_rows(state.get("draft_content") or state.get("confirmed_content") or "")
        row = rows.get(eid) or {}
        if row:
            if row.get("detail"):
                target["detail"] = row["detail"]
            if row.get("version"):
                target["version"] = row["version"]
            if row.get("status"):
                target["status"] = row["status"]

        prev_version = int(target.get("version") or 1)
        # 快照：表格优先覆盖后的「修订前」状态与契约原文。必须在下方
        # resolution 覆盖 target["detail"] 之前取值，供存量豁免判定使用。
        prior_status = target.get("status") or ""
        prior_detail = target.get("detail") or ""
        prior_has_evidence = has_code_evidence(prior_detail)
        resolution = (resolution or "").strip()
        # 裁决只改字段 / 时机时不必重复粘贴代码依据：沿用原契约的证据出处即可
        # （证据是「字段来自哪段代码」的锚点，改措辞不改变锚点）。
        if resolution and not has_code_evidence(resolution):
            inherited = parse_code_evidence(target.get("detail") or "")
            if inherited:
                resolution += "；证据：" + "、".join(inherited)
        now = datetime.now().isoformat()

        # 契约必须落在真实代码上：裁决里带了方向就同步过来，随后校验「方向 + 代码依据」两项。
        # 缺任一项不放行——否则下游会拿到一条既没方向、字段来源也不明的契约去施工。
        if resolution:
            bindings = await self.ledger_bindings(requirement_id)
            src = next((b for b in bindings if (b.get("id") or "") == (codebase_id or "")), None)
            probe = parse_declared_direction(resolution, src, bindings)
            if probe["caller_id"] and probe["callee_id"]:
                target.update({
                    "caller": probe["caller"], "caller_id": probe["caller_id"],
                    "callee": probe["callee"], "callee_id": probe["callee_id"],
                    "direction": ("outbound" if probe["caller_id"] == (target.get("source_id") or "")
                                  else "inbound"),
                })
                # 方向修订后同步对端派生字段：pair / systems / peer / peer_id
                # —— 否则传导仍指向旧对端、悬空判定也滞后于真实对端。
                _tgt_sys = target.get("source_id") or ""
                target["peer"] = probe["callee"]
                target["peer_id"] = probe["callee_id"]
                target["pair"] = sorted([_tgt_sys, probe["callee_id"]])
                target["systems"] = [_tgt_sys, probe["callee_id"]]
        final_detail = resolution or (target.get("detail") or "")
        if self.ledger_require_direction() and not direction_complete(target):
            raise ValueError(
                f"条目 {eid} 的调用方向未明确：请在裁决/确认输入中写明 `方向：<调用方系统> → <被调方系统>`"
                "（如 `方向：订单系统 → 支付系统`；当前产出系统可用「本系统」代指；"
                "MQ 以 producer 为调用方、consumer 为被调方），"
                "系统名可写已绑定代码库，也可直接写外部系统名（三方渠道 / 终端等，"
                "会按外部节点记录；该条目不参与门禁），系统不会按产出方推断方向")
        if self.ledger_require_evidence() and not has_code_evidence(final_detail):
            # 存量豁免：旧提示词时代入账的「已确认但无代码依据」条目（如一段业务流程
            # 描述），给它补调用方向时，证据门禁会把「维持契约正文不变的元数据修订」
            # 误当成「新增无依据契约」拦下——证据继承又从原契约继承不到东西，
            # 结果这条僵尸条目永远修不好（线上 C-13）。
            #
            # 证据铁律要拦的是「凭需求文档推测的字段被下游当既成事实施工」，
            # 而不是「给历史条目补方向」。四个条件同时成立才放行：
            #   ① 修订前已是 confirmed（新草案 / 待确认条目照常拦）
            #   ② 原契约本就无依据（防止「删掉原有证据」绕过铁律）
            #   ③ 本次确有裁决内容（不是空提交）
            #   ④ 剥离方向子句后契约正文与原文等价（改写字段 / 时机 / 幂等照常拦）
            # 换言之：只补方向 / 改接口名且不新增任何契约声明，才豁免。
            legacy_metadata_amend = (
                prior_status == STATUS_CONFIRMED
                and not prior_has_evidence
                and bool(resolution)
                and contract_body_without_direction(resolution)
                == contract_body_without_direction(prior_detail)
            )
            if not legacy_metadata_amend:
                raise ValueError(
                    f"条目 {eid} 的契约缺少代码依据：请在裁决/确认输入中补上 "
                    "`证据：<相对路径>:<类名/方法>`，字段须取自 DTO / 请求体定义或校验逻辑，"
                    "不接受凭需求文档推测的字段（仅补调用方向、不改动契约正文的历史已确认条目"
                    "不在此限）")
        # 接口/事件名称也可在修订时改写（如去掉「（待定）」标注、统一 URL 与方法名），
        # 避免方向已定却被残留的「待定」字样误导下游阶段。改动等同一次修订：版本 +1。
        new_iface = (iface or "").strip()
        iface_changed = False
        if new_iface and normalize_decision_text(new_iface) != normalize_decision_text(
                target.get("iface") or ""):
            target["iface"] = new_iface
            target["iface_code"] = _derive_iface_code(new_iface)
            iface_changed = True
        if resolution and normalize_decision_text(resolution) != normalize_decision_text(
                target.get("detail")):
            # 人工裁决：以裁决值作为共同基线（`*`），避免两侧下一轮入账又把它判成冲突
            target["detail"] = resolution
            target["details"] = {"*": resolution}
            target["version"] = prev_version + 1
            target["resolved_by"] = codebase_id or "human"
            target["resolved_at"] = now
            target["confirmation"] = resolution
            target.pop("note", None)
        elif iface_changed:
            # 仅改了接口名（契约要点未变）：同样计一次修订，使对端重新同步
            target["version"] = prev_version + 1
            target["resolved_by"] = codebase_id or "human"
            target["resolved_at"] = now
            target.pop("note", None)
        target["status"] = STATUS_CONFIRMED
        target["updated_at"] = now

        revision = int(state.get("revision") or 0)
        req = None
        try:
            req = await self.forge_db.get_requirement(requirement_id)
        except Exception:
            req = None
        doc = render_ledger_doc(entries, requirement_name=(req or {}).get("name") or "",
                                revision=revision)
        all_confirmed = all((e.get("status") or "") == STATUS_CONFIRMED for e in entries)
        state.update({
            "requirement_id": requirement_id,
            "stage_id": LEDGER_STAGE_ID,
            "codebase_id": "",
            "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
            "draft_content": doc,
            "confirmed_content": doc if all_confirmed else "",
            "entries": entries,
            "updated_at": now,
            "virtual": True,
        })
        if all_confirmed:
            state["confirmed_at"] = state.get("confirmed_at") or now
        else:
            state.pop("confirmed_at", None)
        await self._save_ledger_state(requirement_id, state)

        version_changed = int(target.get("version") or 1) > prev_version
        if version_changed:
            # 契约修订（含争议裁决）→ 对端系统自 plan 起标 stale + 评审范围签名失效
            await self._propagate_ledger_changes(requirement_id, entries, [eid],
                                                 exclude_system=codebase_id)
        logger.info(f"[ledger] 条目 {eid} 已确认（req={requirement_id}, "
                    f"version={target.get('version')}, 修订={version_changed}）")
        return {"entry_id": eid, "status": target.get("status"),
                "version": int(target.get("version") or 1),
                "version_changed": version_changed,
                "all_confirmed": all_confirmed,
                "content": doc}

    def _propagate_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("propagate_stale", True))

    async def _propagate_ledger_changes(self, requirement_id: str,
                                        entries: List[Dict[str, Any]],
                                        changed_ids: List[str],
                                        exclude_system: str = None) -> None:
        """条目修订 / 冲突 → 对端系统（pair 中除发起系统外）自 plan 起标记 stale。

        发起系统刚跑完 research / 刚拍板，产出是最新的，不能因为自己改了契约就把自己标脏。
        """
        if not self._propagate_enabled():
            return
        changed = {e.get("id"): e for e in entries if e.get("id") in set(changed_ids)}
        targets = set()
        for e in changed.values():
            for cb in e.get("systems") or []:
                if cb and cb != exclude_system:
                    targets.add(cb)
        if not targets:
            return
        try:
            await self.mark_systems_stale(requirement_id, sorted(targets), source="interaction")
            logger.info(f"[ledger] 契约变更（{sorted(changed)}）→ 系统 {sorted(targets)} 已标记 stale"
                        f"（req={requirement_id}）")
        except Exception as e:
            logger.warning(f"[ledger] 标记系统 stale 失败（req={requirement_id}）: {e}")
