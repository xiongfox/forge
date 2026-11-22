"""台账状态重判：按「双方代码佐证」口径校准存量条目。

规则变更（单侧证据不再算闭环）后，历史条目里会留下一批「状态=已确认、正文却写着对端未
验证」的条目。它们不能靠下一次入账顺带修：入账只处理本次 research 里出现的条目，未出现
的条目会一直保持旧状态。本 mixin 提供一次性重判，口径与 `merge_entries` 完全一致
（同一函数 `ledger_entry_auto_closable`），避免「入账时一套、校准另一套」。
"""

import logging

from datetime import datetime
from pathlib import Path

from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID

from .common import (
    PHASE_FROZEN,
    PHASE_PROVISIONAL,
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
)
from .entries import (
    contract_code_complete,
    contract_missing,
    iface_check_required,
    iface_flag,
    ledger_entry_auto_closable,
    manually_decided,
    parse_code_evidence,
    sides_from_bilateral,
)
from .endpoints import verify_bilateral
from .evidence import evidence_by_system
from .render import all_in_scope_confirmed, render_ledger_doc
from .sanitize import sanitize_entry

logger = logging.getLogger(__name__)

class LedgerRepairMixin:
    """台账状态重判（存量校准）。"""

    async def rejudge_interaction_ledger(self, requirement_id: str,
                                         dry_run: bool = False,
                                         propagate: bool = True) -> Dict[str, Any]:
        """按当前口径重算全部条目状态与「按系统证据归属」。

        判定（逐条）：
          - 争议 → 保持争议；
          - 曾人工确认 / 裁决（有 `confirmation` / `resolved_by` / `edited_by`）→ 保持已确认，
            人工背书不被机器推翻；
          - 其余 → 能由双方代码佐证则已确认，否则回落待确认。

        同时重算 `evidence_sides` 与清洗正文（存量条目可能仍带「本次未调研」标注）。
        `dry_run=True` 只返回将要发生的变化，不写库（迁移前先看影响面）。

        **定稿前拒绝执行**：重判的语义是「按双侧代码事实做终局判定」，而台账未定稿时
        （还有绑定系统没跑完 research）根本没有双侧事实——此时跑一遍只会把所有条目
        压成待确认，制造「降级了却说不清为什么」的假象。返回 `skipped: provisional`，
        由 `finalize_ledger_if_frozen` 在末个系统确认时自动补跑。
        """
        if not self.ledger_enabled():
            return {"enabled": False, "changed": []}
        phase = await self.ledger_phase(requirement_id)
        if phase["phase"] == PHASE_PROVISIONAL:
            st = await self.get_ledger_state(requirement_id) or {}
            return {"enabled": True, "skipped": PHASE_PROVISIONAL,
                    "phase": phase["phase"],
                    "pending_systems": phase["pending_systems"],
                    "total": len(st.get("entries") or []), "changed": [],
                    "note": "台账尚未定稿（仍有绑定系统未完成"
                            + (phase.get("source_stage") or "research")
                            + "调研）：定稿后再重判，否则会把单侧条目一律压成待确认"}
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            entries = [sanitize_entry(e) for e in self.entries_with_status(state)]
            if not entries:
                return {"enabled": True, "total": 0, "changed": []}
            try:
                bindings = await self.ledger_bindings(requirement_id)
            except Exception:
                bindings = []

            changed: List[Dict[str, Any]] = []
            for e in entries:
                before = e.get("status") or STATUS_DRAFT
                evidence = parse_code_evidence(e.get("detail") or "")
                e["evidence"] = evidence
                e["evidence_sides"] = evidence_by_system(evidence, bindings)
                # 一次双侧准核喂齐三项代码事实（接口存在 / 两侧代码角色 / 代码方向）。
                # 重判的语义就是「按当前代码重算」——只补 `iface_verified`（旧行为）会让
                # 出向条目永远停在单侧：对端不申报，`evidence_sides` 里不会出现它的路径，
                # 而它的 Controller 明明就在代码里。
                # 但实现方不在绑定库内（外部平台 / 未绑定系统）时不做存在性核验：端点由
                # 对方提供，本侧核不到不算杜撰。顺带清掉旧口径留下的 False。
                if iface_check_required(e.get("callee_id") or "",
                                        {(b.get("id") or "") for b in bindings}):
                    bila = verify_bilateral(e.get("iface") or "", bindings)
                else:
                    bila = {}
                    e.pop("iface_verified", None)
                e["code_sides"] = sides_from_bilateral(bila)
                if bila.get("caller") and bila.get("callee"):
                    e["code_direction"] = {"caller": bila["caller"], "callee": bila["callee"]}
                else:
                    e.pop("code_direction", None)
                v = iface_flag(bila.get("verdict"))
                if v is not None:
                    e["iface_verified"] = v

                if before == STATUS_CONFLICT:
                    after = STATUS_CONFLICT
                elif before == STATUS_CONFIRMED and self._ledger_manually_decided(e):
                    after = STATUS_CONFIRMED
                else:
                    after = (STATUS_CONFIRMED
                             if ledger_entry_auto_closable(e) else STATUS_DRAFT)
                if after != before:
                    changed.append({
                        "id": e.get("id"), "iface": e.get("iface"),
                        "from": before, "to": after,
                        "confidence": ("both_sides_code"
                                       if contract_code_complete(e)
                                       else "single_side"),
                        "missing": _missing_brief(e),
                    })
                e["status"] = after

            summary: Dict[str, Any] = {
                "enabled": True, "total": len(entries), "dry_run": bool(dry_run),
                "changed": changed,
                "to_draft": sum(1 for c in changed if c["to"] == STATUS_DRAFT),
                "to_confirmed": sum(1 for c in changed if c["to"] == STATUS_CONFIRMED),
            }
            # 没有本地目录的绑定库 = 无法核实。此时「全降级」可能只是没 clone，不是真缺证据；
            # 不把这件事说出来，操作者会把「核实不了」当成「确认过没有」直接落库。
            unverifiable = _unverifiable_binding_names(bindings)
            if unverifiable:
                summary["cannot_verify"] = unverifiable
                summary["note"] = ("以下绑定库没有本地代码目录，无法核实证据，"
                                   "相关条目一律按「未闭环」处理：" + "、".join(unverifiable)
                                   + "；请先补齐代码库本地路径再重判。")
            if dry_run or not changed:
                return summary

            now = datetime.now().isoformat()
            req = None
            try:
                req = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                req = None
            doc = render_ledger_doc(entries, requirement_name=(req or {}).get("name") or "",
                                    revision=int(state.get("revision") or 0),
                                    chains=state.get("chains") or [])
            all_confirmed = all_in_scope_confirmed(entries)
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

            downgraded = [c["id"] for c in changed if c["to"] != STATUS_CONFIRMED]
            if propagate and downgraded:
                # 已确认 → 待确认：下游曾按这条契约施工，契约强度变了必须标脏重跑
                try:
                    await self._propagate_ledger_changes(requirement_id, entries, downgraded)
                except Exception as e:
                    logger.warning(f"[ledger] 重判后传导失败（非致命）: {e}")
            logger.info(f"[ledger] 状态重判（req={requirement_id}）：{len(changed)} 条变更，"
                        f"回落待确认 {summary['to_draft']} 条")
            return summary

    async def finalize_ledger_if_frozen(self, requirement_id: str) -> Dict[str, Any]:
        """台账定稿：**最后一个**绑定系统确认来源阶段后，做一次全量对账。

        为什么定稿要等这一刻（而不是每个系统各自入账就算了）：research 一次只注入一个系统
        的代码，先确认的那一侧只能"替对端编"——实测 C-1 `POST /pay/pos`、C-3
        `POST /notify/yeshang` 在支付系统里根本不存在。等到全部系统都调研过，双侧说法才
        第一次同时可得，这时才谈得上「对账 / 核验 / 拍板」。

        定稿动作（幂等，已定稿则跳过）：
          1. 全量重灌各系统 research（水位线未变的系统自动跳过）；
          2. 存量重判（补算 `evidence_sides` / `iface_verified`，按双方代码事实重算状态）；
          3. 落 `phase=frozen` + `frozen_at`，清掉 `pending_systems`。
        """
        if not self.ledger_enabled():
            return {"enabled": False, "skipped": "disabled"}
        phase = await self.ledger_phase(requirement_id)
        now = datetime.now().isoformat()
        if phase["phase"] != PHASE_FROZEN:
            return {"enabled": True, "skipped": PHASE_PROVISIONAL,
                    "phase": phase["phase"],
                    "pending_systems": phase["pending_systems"]}
        st = await self.get_ledger_state(requirement_id) or {}
        if st.get("phase") == PHASE_FROZEN and st.get("frozen_at"):
            return {"enabled": True, "skipped": "already_frozen",
                    "frozen_at": st.get("frozen_at")}
        try:
            ingest = await self.ingest_interaction_ledger(requirement_id)
        except Exception as e:
            logger.warning(f"[ledger] 定稿全量入账失败（非致命）: {e}")
            ingest = {"error": str(e)}
        judge = await self.rejudge_interaction_ledger(requirement_id, dry_run=False,
                                                     propagate=True)
        st = await self.get_ledger_state(requirement_id) or {}
        if not st:
            return {"enabled": True, "skipped": "empty_state", "ingest": ingest}
        st.update({
            "phase": PHASE_FROZEN,
            "frozen_at": now,
            "pending_systems": [],
            "bound_systems": phase.get("bound_systems") or st.get("bound_systems") or 0,
        })
        await self._save_ledger_state(requirement_id, st)
        logger.info(f"[ledger] 台账已定稿（req={requirement_id}, 绑定 "
                    f"{phase.get('bound_systems')} 个系统全部完成调研）："
                    f"重判 {judge.get('to_draft', 0)} 条回落待确认")
        return {"enabled": True, "frozen": True, "frozen_at": now,
                "ingest": {k: v for k, v in (ingest or {}).items() if k != "content"},
                "rejudge": {k: v for k, v in (judge or {}).items() if k != "changed"},
                "changed": (judge or {}).get("changed") or []}

    @staticmethod
    def _ledger_manually_decided(entry: Dict[str, Any]) -> bool:
        """该条目的已确认状态是否有人工背书（有则重判不推翻）。"""
        return manually_decided(entry)


def _unverifiable_binding_names(bindings: List[Dict[str, Any]]) -> List[str]:
    """没有本地代码目录（未 clone / 路径失效）的绑定系统名。"""
    out: List[str] = []
    for b in bindings or []:
        lp = (b or {}).get("local_path") or ""
        if lp and Path(lp).is_dir():
            continue
        name = (b or {}).get("name") or (b or {}).get("id") or ""
        if name and name not in out:
            out.append(name)
    return out


def _missing_brief(entry: Dict[str, Any]) -> List[str]:
    """重判摘要里的一句话缺口——直接复用 `contract_missing`。

    曾在这里另写一份（怕循环依赖），结果「外部系统」与「对侧缺代码」两种措辞在重判摘要和
    UI 徽标里对不上。`contract_missing` 在 `entries` 里（已 import，无循环），统一走它。
    """
    return contract_missing(entry)
