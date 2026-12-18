"""台账变更：重置 / 删除 / 归并 / 重建。"""

import logging

from datetime import datetime
from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID, RESEARCH_STAGE_ID
from ..stage_constants import normalize_decision_text

from .common import (
    ADMISSION_ACCEPTED,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    contract_body_without_direction,
    entry_fingerprint,
    normalize_entry_id,
    strip_direction_clause,
)
from .direction import direction_complete, parse_declared_direction
from .entries import (
    contract_code_complete,
    has_code_evidence,
    iface_check_required,
    iface_flag,
    parse_code_evidence,
    sides_from_bilateral,
)
from .endpoints import verify_bilateral
from .evidence import evidence_by_system
from .flow import _derive_iface_code
from .merge import merge_entries
from .render import (
    _ledger_downstream_stages,
    all_in_scope_confirmed,
    purge_ledger_entry_refs,
    purge_ledger_from_document,
    render_ledger_doc,
    strip_ledger_projection,
)
from .rows import archive_ledger_content
from .scope import SCOPE_OUT
from .sanitize import sanitize_contract_detail, sanitize_iface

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
                "candidates": [],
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

    async def discard_interaction_ledger(self, requirement_id: str,
                                         operator: str = "human") -> Dict[str, Any]:
        """**彻底删除**台账记录（需求重置专用）：不留归档、不留墓碑、不留清空标记。

        与「清空台账」（`reset_interaction_ledger`）的分工：
          - 清空 = 需求还在推进，只是契约作废：归档旧文档、落 `cleared_at` 阻止懒入账回填、
            全部系统自 plan 起标 stale，等 research 重跑后「重新归并」；
          - 彻底删除 = 需求整体推倒重来（重置需求）：阶段产出也一并删掉，台账回到「从未生成」，
            没有条目 / 候选 / 墓碑 / 归档 / `frozen_at` / `cleared_at` / `sources` 水位线。

        为什么必须删记录而不是清字段：只要记录还在，`cleared_at` 就让面板停在
        「已清空 · 待重建」、`archived_content` 让「旧文档已归档（N 字符）」继续可见、
        `phase` 仍按「待定稿」参与门禁——这三件事对一次「重置需求」都是误导，用户要的是
        回到未开始，不是待重建。删除后懒入账重新可用（`ledger_auto_ingest_allowed({})`），
        但 research 产出已被清空，不会凭空长出条目。

        历史遗留的 (台账, 某系统) 记录（早期三元组落库）按阶段整体删除，一并回收。
        """
        async with self._ledger_lock(requirement_id):
            st = await self.get_ledger_state(requirement_id) or {}
            entries = self.entries_with_status(st) if st else []
            now = datetime.now().isoformat()
            summary: Dict[str, Any] = {
                "requirement_id": requirement_id,
                "discarded": True,
                "entries_before": len(entries),
                "candidates_before": len(st.get("candidates") or []),
                "removed_before": len(st.get("removed_history") or []),
                "archived_len": len(st.get("archived_content") or ""),
                "frozen_at_before": st.get("frozen_at"),
                "cleared_at_before": st.get("cleared_at"),
                "records_deleted": 0,
                "discarded_at": now,
                "discarded_by": operator,
            }
            # 必须走「按阶段删除」而不是再写一条空记录：写记录会把 cleared_at / 归档 /
            # next_serial 高水位一起留下去，正是本次要消灭的中间态。
            try:
                summary["records_deleted"] = await self.state.delete_stage_state_for_stage(
                    requirement_id, LEDGER_STAGE_ID)
            except Exception as e:
                logger.warning(f"[ledger] 删除台账记录失败（req={requirement_id}）: {e}")
                raise
        logger.info(
            f"[ledger] 台账已彻底删除（req={requirement_id}，原 {summary['entries_before']} 条契约 / "
            f"{summary['candidates_before']} 条候选 / 归档 {summary['archived_len']} 字符，"
            f"删除 {summary['records_deleted']} 条记录，操作者 {operator}）")
        return summary

    async def remove_interaction_entry(self, requirement_id: str, entry_id: str,
                                       codebase_id: str = None,
                                       allow_confirmed: bool = False) -> Dict[str, Any]:
        """删除单条台账条目（脏数据 / 重复条目 / 误入账时的最小粒度清理）。

        - **不复用 ID**：`next_serial` 保持高水位，被删的 `C-x` 永不再发给新条目
          （下游文档 / 评审记录里引用的 `C-x` 不会突然指向另一条契约）；
        - 删掉已确认条目 = 契约消失，须显式 `allow_confirmed` 才放行，并让全部系统
          自 plan 起 stale（下游不能继续按已删除的契约施工）；
        - **未确认条目也要联动**：下游可能已写 `契约修订：[C-x] …` 的提议项，条目删了
          该提议就失去指向——不清掉会变成「门禁已放行、阶段却确认不掉」的僵尸项；
        - 落墓碑（`removed_history` + 内容指纹）：同 ID 同内容的条目在「重新归并」时
          不再原样回归，否则删除只是临时生效。research 修正过内容（指纹变化）或走
          「重建台账」时照常入账，留出恢复路径；
        - 删空后状态回落 draft，同时落 `cleared_at`，避免懒入账把条目拉回来。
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
            # 「已确认」只有在**范围内**才意味着下游看得见：被忽略过的条目从未投影出去，
            # 删它既不构成「废弃已对齐契约」，也不必让全部系统重跑。
            was_downstream = was_confirmed and (target.get("scope") or "") != SCOPE_OUT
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
                            "fingerprint": entry_fingerprint(target),
                            "detail": (target.get("detail") or "")[:500],
                            "at": now, "by": codebase_id or "human"})
            state["removed_history"] = removed[-20:]

            req = None
            try:
                req = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                req = None
            doc = render_ledger_doc(remaining, requirement_name=(req or {}).get("name") or "",
                                    revision=int(state.get("revision") or 0),
                                    chains=state.get("chains") or [])
            all_confirmed = all_in_scope_confirmed(remaining)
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

        if was_downstream:
            await self._stale_all_systems(requirement_id)
        # 无论是否已确认都要清下游引用：未确认条目也可能被下游写成「契约修订：[C-x]」提议项
        purged_docs = await self._purge_ledger_in_system_docs(
            requirement_id, entry_ids=[eid], drop_projection=was_downstream)
        logger.info(f"[ledger] 条目 {eid} 已删除（req={requirement_id}，"
                    f"剩余 {len(remaining)} 条，已确认={was_confirmed}）")
        return {"removed": eid, "was_confirmed": was_confirmed,
                "total": len(remaining),
                "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
                "purged_docs": purged_docs}

    async def update_interaction_entry(self, requirement_id: str, entry_id: str,
                                       iface: str = None, detail: str = None,
                                       direction: str = None,
                                       codebase_id: str = None) -> Dict[str, Any]:
        """编辑单条契约的内容（接口名 / 契约要点 / 调用方向），**不**顺带确认。

        与「补正 / 裁决」（`confirm_interaction_entry(resolution=…)`）的分工：
          - 补正 / 裁决 = 改内容 + 拍板，一步到 confirmed（补方向、补证据、裁争议用）；
          - 编辑 = 只改内容，状态按契约完整性重判（发现这条契约本身就写错了用）。
        契约是下游 Plan / Design / Build 的施工依据，所以内容一变就要让下游知道：
        版本 +1、对端 stale、旧投影与 `[C-x]` 引用摘除；而是否还需要人工确认，沿用
        既有「方向 + 代码依据齐全即自动闭环」口径——人工改的比模型产出更可信，
        改完仍完整就不必再点一次确认，缺项才回到「待补正」。

        动态联动（关键：改完不能让阶段确认环节还读着过期信息）：
          1. 版本 +1 —— 下游 / 评审据此识别契约已变；
          2. 原本已确认 → 对端系统（含被换掉的旧对端）自 plan 起 stale；
          3. 下游文档里该条目的 `[C-x]` 引用项与旧投影块一并摘除，避免拿着旧契约施工、
             或残留「契约修订：[C-x]」变成永远确认不掉的僵尸项；
          4. 台账文档重渲染，表格与两个清单章节随即对齐新内容。

        幂等：内容没有实质变化（归一化后等价）时返回 `changed=False`，不动版本与状态。
        """
        eid = normalize_entry_id(entry_id)
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            entries = self.entries_with_status(state) if state else []
            if not entries:
                raise ValueError("跨系统交互契约台账为空，无可编辑条目")
            target = next((e for e in entries if (e.get("id") or "").upper() == eid), None)
            if target is None:
                raise ValueError(f"台账中不存在条目：{entry_id}")

            prior_status = target.get("status") or STATUS_DRAFT
            prior_detail = target.get("detail") or ""
            prior_iface = target.get("iface") or ""
            # 「上次判否没判否」的留痕起点：接口存在性判否（False）后被修成核到（True），
            # 就是一次**判否误杀**。没有这一步，`iface_deny_false_rate` 永远没有分子分母。
            prior_iface_flag = iface_flag(target.get("iface_verified"))
            prior_systems = list(target.get("systems") or [])
            prior_version = int(target.get("version") or 1)
            was_confirmed = prior_status == STATUS_CONFIRMED

            # ---- 契约要点：只改措辞时沿用原证据锚点（改措辞不改变字段出处）----
            new_detail = prior_detail
            raw_detail = (detail or "").strip()
            if raw_detail:
                new_detail = raw_detail
                if not has_code_evidence(new_detail):
                    inherited = parse_code_evidence(prior_detail)
                    if inherited:
                        new_detail += "；证据：" + "、".join(inherited)
            # 人工录入同样过清洗：编辑框里可能粘贴了带「⚠️未验证（本次未调研…）」的段落。
            # 人工编辑是契约的唯一新事实源，故 unverified 以本次文本重算、不继承旧值。
            new_detail, _unv = sanitize_contract_detail(new_detail)
            if not new_detail:
                new_detail = prior_detail

            # ---- 调用方向：先算差异，方向没变就不动正文，避免无谓涨版本 ----
            dir_changed = False
            dir_txt = (direction or "").strip()
            if dir_txt:
                if not dir_txt.startswith("方向"):
                    dir_txt = "方向：" + dir_txt
                bindings = await self.ledger_bindings(requirement_id)
                src = next((b for b in bindings
                            if (b.get("id") or "") == (codebase_id or "")), None)
                probe = parse_declared_direction(dir_txt, src, bindings)
                if not (probe.get("caller_id") and probe.get("callee_id")):
                    raise ValueError(
                        f"方向无法解析为两个已识别系统：`{direction}`。"
                        "请写成 `调用方 → 被调方`（如 `订单系统 → 支付系统`；"
                        "当前产出系统可用「本系统」代指；MQ 以 producer 为调用方）")
                dir_changed = ((probe["caller_id"], probe["callee_id"])
                               != (target.get("caller_id"), target.get("callee_id")))
                if dir_changed:
                    target.update({
                        "caller": probe["caller"], "caller_id": probe["caller_id"],
                        "callee": probe["callee"], "callee_id": probe["callee_id"],
                    })
                    _src = target.get("source_id") or ""
                    target["direction"] = ("outbound" if probe["caller_id"] == _src
                                           else "inbound")
                    target["peer"] = probe["callee"]
                    target["peer_id"] = probe["callee_id"]
                    target["pair"] = sorted([_src, probe["callee_id"]])
                    target["systems"] = [_src, probe["callee_id"]]
                    body = strip_direction_clause(new_detail)
                    new_detail = f"{body}；{dir_txt}" if body else dir_txt

            # ---- 接口名 ----
            new_iface = sanitize_iface((iface or "").strip()) or prior_iface
            iface_changed = (normalize_decision_text(new_iface)
                             != normalize_decision_text(prior_iface))
            detail_changed = (normalize_decision_text(new_detail)
                              != normalize_decision_text(prior_detail))

            if not (iface_changed or detail_changed or dir_changed):
                return {"entry_id": eid, "changed": False, "was_confirmed": was_confirmed,
                        "status": prior_status, "version": prior_version,
                        "purged_docs": 0}

            # ---- 闸门：方向 + 代码依据（与确认同口径，改完即能确认，不留半成品）----
            if self.ledger_require_direction() and not direction_complete(target):
                raise ValueError(
                    f"条目 {eid} 的调用方向未明确：请在编辑里填写 `方向：<调用方> → <被调方>`"
                    "（如 `方向：订单系统 → 支付系统`；当前产出系统可用「本系统」代指；"
                    "MQ 以 producer 为调用方、consumer 为被调方）")
            if self.ledger_require_evidence() and not has_code_evidence(new_detail):
                # 存量豁免：历史已确认条目本就没有代码依据，只补方向 / 改接口名时
                # 不该被证据铁律锁死（与 confirm 的 legacy_metadata_amend 同口径）。
                legacy_metadata_amend = (
                    was_confirmed
                    and not has_code_evidence(prior_detail)
                    and contract_body_without_direction(new_detail)
                    == contract_body_without_direction(prior_detail)
                )
                if not legacy_metadata_amend:
                    raise ValueError(
                        f"条目 {eid} 的契约缺少代码依据：请补 `证据：<相对路径>:<类名/方法>`，"
                        "字段须取自 DTO / 请求体定义或校验逻辑（不接受凭需求文档推测的字段）")

            now = datetime.now().isoformat()
            if iface_changed:
                target["iface"] = new_iface
                target["iface_code"] = _derive_iface_code(new_iface)
            if detail_changed or dir_changed:
                target["details"] = {"*": new_detail}
            target["detail"] = new_detail
            # 正文变了 → 依据与「按系统归属」都要重算，不能沿用旧归属（否则改完仍显示旧侧）
            target["evidence"] = parse_code_evidence(new_detail)
            try:
                _binds = await self.ledger_bindings(requirement_id)
            except Exception:
                _binds = []
            target["evidence_sides"] = evidence_by_system(target["evidence"], _binds)
            # 正文 / 接口名改过 → 代码事实一并重算（接口存在性、两侧角色、代码方向）。
            # 不重算的话，改完接口仍带着改之前的 `code_sides`，`contract_code_complete`
            # 会拿旧接口的角色命中给新接口背书。
            # 实现方在绑定库之外（外部平台 / 未绑定系统）时不核存在性：端点由对方提供，
            # 本侧核不到不算杜撰；顺带清掉旧口径留下的 False。
            if iface_check_required(target.get("callee_id") or "",
                                    {(b.get("id") or "") for b in _binds}):
                _bila = verify_bilateral(target.get("iface") or "", _binds)
            else:
                _bila = {}
                target.pop("iface_verified", None)
            target["code_sides"] = sides_from_bilateral(_bila)
            if _bila.get("caller") and _bila.get("callee"):
                target["code_direction"] = {"caller": _bila["caller"], "callee": _bila["callee"]}
            else:
                target.pop("code_direction", None)
            _flag = iface_flag(_bila.get("verdict"))
            if _flag is not None:
                target["iface_verified"] = _flag
            # 判否 → 核到：记一次「原判否其实是对的」的反证（误杀）。只留最近 20 条，
            # 它是度量痕迹不是审计日志；不新增数据表（红线：不开新表）。
            if prior_iface_flag is False and _flag is True and iface_changed:
                hist = list(target.get("verdict_history") or [])
                hist.append({"from": "false", "to": "true", "at": now,
                             "iface_before": prior_iface, "iface_after": target.get("iface") or ""})
                target["verdict_history"] = hist[-20:]
            if _unv:
                target["unverified"] = _unv
            else:
                target.pop("unverified", None)
            target["version"] = prior_version + 1
            # 人工编辑 = 人工裁决：方向 + 依据齐全即确认（人工改的比模型产出更可信），
            # 但不等同于「双方代码佐证」——自动确认仍只认 evidence_sides 覆盖两侧。
            target["status"] = (STATUS_CONFIRMED
                                if (direction_complete(target)
                                    and has_code_evidence(new_detail))
                                else STATUS_DRAFT)
            if target["status"] == STATUS_CONFIRMED and not contract_code_complete(target):
                target["resolved_by"] = codebase_id or "human"
                target["resolved_at"] = now
            target["updated_at"] = now
            target["edited_by"] = codebase_id or "human"
            target["edited_at"] = now
            for k in ("note", "confirmation", "resolved_by", "resolved_at"):
                target.pop(k, None)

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

        stale_systems: set = set()
        was_downstream = was_confirmed and (target.get("scope") or "") != SCOPE_OUT
        if was_downstream:
            # 契约改过 → 按新归属标脏；方向被改（对端换了）时旧对端同样要重跑
            await self._propagate_ledger_changes(requirement_id, entries, [eid],
                                                 exclude_system=codebase_id)
            moved = {s for s in prior_systems
                     if s and s not in (target.get("systems") or [])}
            moved.discard(codebase_id or "")
            if moved:
                try:
                    await self.mark_systems_stale(requirement_id, sorted(moved),
                                                  source="interaction")
                    stale_systems |= moved
                except Exception as e:
                    logger.warning(f"[ledger] 旧对端标 stale 失败（req={requirement_id}）: {e}")
            stale_systems |= {s for s in (target.get("systems") or [])
                              if s and s != (codebase_id or "")}
        purged_docs = await self._purge_ledger_in_system_docs(
            requirement_id, entry_ids=[eid], drop_projection=was_downstream)
        logger.info(f"[ledger] 条目 {eid} 已编辑（req={requirement_id}，"
                    f"v{prior_version} → v{target.get('version')}，原状态={prior_status}，"
                    f"接口名改={iface_changed}，方向改={dir_changed}）")
        return {"entry_id": eid, "changed": True, "was_confirmed": was_confirmed,
                "status": target.get("status"), "version": int(target.get("version") or 1),
                "iface": target.get("iface"), "detail": target.get("detail"),
                "iface_changed": iface_changed, "direction_changed": dir_changed,
                "stale_systems": sorted(stale_systems),
                "purged_docs": purged_docs}

    async def promote_interaction_candidate(self, requirement_id: str, candidate_id: str,
                                            operator: str = "human") -> Dict[str, Any]:
        """候选 → 正式契约（人工转正）。

        候选池里放的是「证据不足以称为契约」的线索：只有一侧命中、有库未 clone、
        或两侧都查不到。代码补齐后会在下次入账时自动转正（`_promote_candidates`）；
        这里给人工一条显式通道——人看过对端文档 / 确认过接口约定，可以直接背书。
        转正后 admission=accepted（`manually_decided` 认它），仍不自动闭环，走正常确认。
        """
        cid = (candidate_id or "").strip()
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            cands = list(state.get("candidates") or [])
            cand = next((c for c in cands if (c.get("id") or "") == cid), None)
            if cand is None:
                raise ValueError(f"候选池中不存在条目：{candidate_id}")
            entries = self.entries_with_status(state)
            parsed = dict(cand)
            parsed.update({
                "admission": ADMISSION_ACCEPTED,
                "admission_reason": f"人工转正（{operator}）：从候选池移入契约表",
                "status": STATUS_DRAFT,
                "version": 1,
            })
            prev_status = {e.get("id"): e.get("status") for e in entries}
            merged, changes, next_serial = merge_entries(
                entries, prev_status, [parsed], int(state.get("next_serial") or 1),
                removed=state.get("removed_history") or [])
            now = datetime.now().isoformat()
            req = None
            try:
                req = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                req = None
            doc = render_ledger_doc(merged, requirement_name=(req or {}).get("name") or "",
                                    revision=int(state.get("revision") or 0),
                                    chains=state.get("chains") or [])
            state.update({
                "entries": merged,
                "candidates": [c for c in cands if (c.get("id") or "") != cid],
                "next_serial": next_serial,
                "draft_content": doc,
                "status": STATUS_DRAFT,
                "updated_at": now,
            })
            await self._save_ledger_state(requirement_id, state)
        logger.info(f"[ledger] 候选 {cid} 已由 {operator} 转正为契约（req={requirement_id}）")
        return {"promoted": cid, "entries": len(merged), "added": changes.get("added") or [],
                "candidates": len(state.get("candidates") or [])}

    async def dismiss_interaction_candidate(self, requirement_id: str,
                                            candidate_id: str) -> Dict[str, Any]:
        """忽略一条候选（不写墓碑：它本来就不是契约，重跑 research 再出现是合理的）。

        例外：`origin="deps"` 的候选每次入账都会**按当前代码重算**再生成，所以「忽略」必须
        落一条 `candidate_dismissed`（K 号是内容指纹派生，稳定），否则下一次入账原样复活。
        """
        cid = (candidate_id or "").strip()
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            cands = list(state.get("candidates") or [])
            gone = next((c for c in cands if (c.get("id") or "") == cid), None)
            kept = [c for c in cands if (c.get("id") or "") != cid]
            if len(kept) == len(cands):
                raise ValueError(f"候选池中不存在条目：{candidate_id}")
            state["candidates"] = kept
            if gone and (gone.get("origin") or "") == "deps":
                dismissed = list(state.get("candidate_dismissed") or [])
                if cid not in dismissed:
                    dismissed.append(cid)
                # 上限防无限增长：K 号按内容派生，超出的老记录丢掉只会让极旧的线索复活一次
                state["candidate_dismissed"] = dismissed[-200:]
            state["updated_at"] = datetime.now().isoformat()
            await self._save_ledger_state(requirement_id, state)
        return {"dismissed": cid, "candidates": len(kept)}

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
                                    revision=int(state.get("revision") or 0),
                                    chains=state.get("chains") or [])
            all_confirmed = all_in_scope_confirmed(remaining)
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

        # 台账本身已落库，后续传导失败不能再把整次合并判为失败——否则前端弹「合并失败」，
        # 用户重试却被告知「重复条目不存在」（其实上一次已经成功），是最坏的一种误导。
        purged_docs = 0
        if was_confirmed:
            try:
                await self._stale_all_systems(requirement_id)
                purged_docs = await self._purge_ledger_in_system_docs(requirement_id)
            except Exception as e:
                logger.warning(f"[ledger] 合并后传导失败（合并已生效, req={requirement_id}, "
                               f"{did}→{pid}）: {e}")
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

    async def _purge_ledger_in_system_docs(self, requirement_id: str,
                                           entry_ids: List[str] = None,
                                           drop_projection: bool = True) -> int:
        """台账变更后，把各绑定系统下游文档里与该条目相关的残留一并摘除。

        两种口径：
          - `entry_ids is None`（清空 / 重建 / 删空）→ 无差别摘投影块 + 所有 `[C-xx]` 项；
          - `entry_ids=[...]`（删 / 改单条）→ 只摘引用这些 ID 的清单项（含其子行），
            `drop_projection=False` 时不碰投影块——未确认条目从未进投影，块里不可能有它，
            动投影块只会误伤其它有效契约的投影。

        遍历各 (阶段, 系统) 记录的 draft_content 与 confirmed_content，只有内容真的变化
        才回写。返回被修改的记录数。
        """
        try:
            bindings = await self.ledger_bindings(requirement_id)
        except Exception:
            bindings = []
        if not bindings:
            return 0
        # 与管道定制一致：按该需求的有效管道列出消费台账的下游阶段，
        # 让自定义阶段也参与联动清理；解析失败时回落 catalog（原行为）。
        try:
            eff = await self.effective_pipeline(requirement_id)
            downstream = [sid for sid in eff["order"]
                          if sid not in (RESEARCH_STAGE_ID, LEDGER_STAGE_ID)]
        except Exception:
            downstream = _ledger_downstream_stages(self)
        if not downstream:
            return 0
        try:
            states = await self.state.list_states(requirement_id)
        except Exception as e:
            logger.warning(f"[ledger] 读取阶段状态失败（跳过文档联动清理, req={requirement_id}）: {e}")
            return 0
        targets = {normalize_entry_id(i) for i in (entry_ids or []) if i}
        changed = 0
        for (sid, key_cb), rec in (states or {}).items():
            if sid not in downstream:
                continue
            new = dict(rec)
            dirty = False
            for field in ("draft_content", "confirmed_content"):
                content = new.get(field) or ""
                if not content:
                    continue
                if entry_ids is None:
                    purged = purge_ledger_from_document(content)
                else:
                    purged = (strip_ledger_projection(content)
                              if drop_projection else content)
                    purged = purge_ledger_entry_refs(purged, targets)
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
            logger.info(f"[ledger] 台账变更 → 已联动清理 {changed} 份系统文档的残留引用"
                        f"（req={requirement_id}, 条目={sorted(targets) or '全部'}）")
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
                "candidates": [],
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
        # 全量重灌后立刻判一次定稿：重建是手工动作，若此刻各系统调研都已确认，就该
        # 直接进入 frozen（否则要等某个系统再确认一次才定稿，台账会一直停在「待定稿」）。
        try:
            fin = await self.finalize_ledger_if_frozen(requirement_id)
        except Exception as e:
            logger.warning(f"[ledger] 重建后定稿失败（非致命）: {e}")
            fin = {}
        # ID 从 C-1 重排后，下游文档里旧的 [C-x] 编号指向的是别的契约 → 必须重跑。
        # 同时把旧投影块与旧编号引用一并摘除：否则确认环节会拿旧编号去比对新台账，
        # 出现「引用的是同号不同契约」的错判。
        await self._stale_all_systems(requirement_id)
        purged = await self._purge_ledger_in_system_docs(requirement_id)
        return {"archived_len": len(archived), "purged_docs": purged, **res,
                "finalize": fin}

    async def reset_requirement_outputs(self, requirement_id: str,
                                        operator: str = "human",
                                        clear_ledger: bool = True) -> Dict[str, Any]:
        """一键清空需求全部产出，回到「待运行」干净态（系统打磨阶段推倒重来用）。

        清空范围：
          - 六阶段产出文档（research / plan / design / build / review / test，按各绑定代码库独立记录）：
            直接删记录，删除后 list_stages 派生 status=pending、胶囊进度 waiting，与「从未运行」一致；
          - 阶段文档内的待确认事项 / 已确认事项：二者本是文档章节，文档被删即随之清空；
          - 跨系统交互契约台账：**整条记录删除**（`discard_interaction_ledger`），条目 / 候选 /
            墓碑 / 归档 / `frozen_at` / `cleared_at` / 水位线一并清空，不留「已清空 · 待重建」中间态；
            ledger_enabled 关闭时不处理；
          - 评审范围待确认事项（review 阶段的待确认项之一）：随 review 阶段产出一并清空。

        与「清空台账」的区别：清空台账保留需求进度、只作废契约（归档 + `cleared_at` + 系统 stale），
        重置需求是把整个需求推倒重来——契约相关的一切都必须消失，否则面板会顶着
        「待重建 / 待定稿」继续拦下游。

        不清空（保留配置）：代码库绑定 / 阶段提示词覆盖 / 需求原文 / 全局提示词。
        """
        summary: Dict[str, Any] = {"requirement_id": requirement_id}
        # 1) 台账先彻底删除（在删阶段文档之前取计数，顺带回收历史遗留的 (台账, 系统) 记录）
        ledger_summary = None
        if clear_ledger and self.ledger_enabled():
            ledger_summary = await self.discard_interaction_ledger(
                requirement_id, operator=operator)
        summary["ledger"] = ledger_summary
        # 2) 清空全部阶段产出文档。台账刚被删掉时不再排除它；未启用台账 / 调用方要求保留
        #    （clear_ledger=false）时，台账记录不参与这次批量删除。
        stages_cleared = await self.state.clear_stage_docs(
            requirement_id,
            except_stage_ids=[] if ledger_summary else [LEDGER_STAGE_ID])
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
            + (f"，台账 {ledger_summary.get('entries_before')} 条契约 / "
               f"{ledger_summary.get('candidates_before')} 条候选已删除"
               if ledger_summary else "")
            + f"，评审范围 {summary.get('review_scope_cleared', 0)} 份）")
        return summary
