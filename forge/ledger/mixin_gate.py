"""台账门禁、未闭环项与投影渲染入口。"""

import hashlib
import logging

from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID

from .common import (
    STATUS_CONFLICT,
    _direction,
)
from .direction import direction_complete
from .entries import ledger_entry_needs_action
from .render import (
    _ledger_entry_actionable,
    _pending_item_text,
    render_ledger_projection,
)
from .research import inspect_research_interaction

logger = logging.getLogger(__name__)

class LedgerGateMixin:
    """台账门禁、未闭环项与投影渲染入口。"""

    async def ledger_review_signature(self, requirement_id: str,
                                      codebase_id: str = None) -> str:
        """该系统当前台账签名（条目 ID + 版本 + 契约要点 hash）。

        变化即让评审范围确认失效——契约修订后，之前按旧契约确认的评审范围不再有效。
        """
        if not self.ledger_enabled() or not codebase_id:
            return ""
        entries = await self.get_ledger_entries(requirement_id)
        bound = {b.get("id") for b in (await self.ledger_bindings(requirement_id)) if b.get("id")}
        involved = [e for e in entries
                    if codebase_id in (e.get("systems") or [])
                    and _ledger_entry_actionable(e, bound)]
        if not involved:
            return ""
        raw = "|".join(
            f"{e.get('id')}@{e.get('version')}:"
            f"{hashlib.sha1((e.get('detail') or '').encode('utf-8')).hexdigest()[:8]}"
            for e in sorted(involved, key=lambda x: str(x.get("id"))))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    async def ledger_unclosed_items(self, requirement_id: str,
                                    codebase_id: str = None) -> List[Dict[str, Any]]:
        """未闭环（待确认 / 争议）条目，形态与阶段待确认事项一致，供前端同一套卡片渲染。

        归属规则（用户诉求：订单系统提供的接口，其待确认项不得出现在调用方的待确认清单）：
          待确认事项归「被调方」（接口提供方 `callee_id`）——契约由提供方定义与确认；
          调用方只是消费方，等契约确认后经 `{interaction_ledger}` 投影送达其 plan/design/build，
          不在本系统的待确认清单里背对端的接口。
          方向未标注（无法判定提供方）→ 退回两端都归属（宁多勿漏；「方向待标注」本身也拦确认）。
        """
        if not self.ledger_enabled():
            return []
        entries = await self.get_ledger_entries(requirement_id)
        bound = {b.get("id") for b in (await self.ledger_bindings(requirement_id)) if b.get("id")}
        if codebase_id:
            def _pending_owned(e: Dict[str, Any]) -> bool:
                callee = e.get("callee_id") or ""
                if callee:
                    return codebase_id == callee
                return codebase_id in (e.get("systems") or [])
            entries = [e for e in entries if _pending_owned(e)]
        # 排除对端未绑定的悬空条目：它们无法在 forge 内闭环，不应卡住门禁
        entries = [e for e in entries if _ledger_entry_actionable(e, bound)]
        out: List[Dict[str, Any]] = []
        for e in entries:
            if not ledger_entry_needs_action(e):
                continue
            out.append({
                "stage": LEDGER_STAGE_ID,
                "stageName": "跨系统交互契约",
                "text": _pending_item_text(e),
                "suggestion": (f"采用台账契约「{e.get('detail')}」；如需调整请在确认时填写正确契约"
                               + (f"（代码依据：{'、'.join(e.get('evidence') or [])}）"
                                  if e.get("evidence") else "（⚠️ 该条缺代码依据，须先核对真实代码）")),
                "impact": (
                    f"确认后调用方「{e.get('caller')}」的 Plan / Design / Build 将按此契约实现"
                    if e.get("caller") else
                    (f"{_direction(e)}：对端系统「{e.get('peer')}」的 Plan / Design / Build "
                     f"须按此契约实现" if e.get("peer") else
                     "对端系统未识别（待标注）")
                ),
                "direction_ok": direction_complete(e),
                "evidence_ok": bool(e.get("evidence")),
                "evidence": e.get("evidence") or [],
                "needs_input": False,
                "input_hint": "",
                "confirmation": "",
                "entry_id": e.get("id"),
                "iface": e.get("iface"),
                "status": e.get("status"),
                "version": e.get("version"),
                "details": e.get("details") or {},
                "conflict": (e.get("status") == STATUS_CONFLICT),
            })
        return out

    async def check_ledger_gate(self, requirement_id: str, stage_id: str,
                                codebase_id: str = None) -> Dict[str, Any]:
        """消费阶段的台账门禁：本系统涉及的 draft / conflict 条目未闭环则拦截。

        三道开关（任一不满足即放行）：
          1) 全局 `sdlc.policies.interaction_ledger.enabled` / `.gate`；
          2) 阶段级 `require_ledger_confirmed`（sdlc.yaml 各 stage 字段）；
          3) 需求确实绑定了 ≥2 个系统（单库需求零感知）。
        research 阶段不检查（台账由 research 沉淀，鸡生蛋问题）。
        """
        empty = {"ok": True, "items": [], "entries": [], "cleared": False}
        if not self.ledger_enabled() or not self.ledger_gate_enabled():
            return empty
        # 传入有效定义：自定义阶段不在 catalog 里，只读 catalog 会让台账门禁
        # 对其静默绕过，且无法通过任何 API 补回。
        eff_stage = await self.effective_stage(requirement_id, stage_id)
        if not self.ledger_require_confirmed(stage_id, stage=eff_stage):
            return empty
        if not await self.is_multi_codebase(requirement_id):
            return empty
        items = await self.ledger_unclosed_items(requirement_id, codebase_id)
        if not items:
            # 台账被清空且尚未重建：条目为空 → 未闭环列表也为空。此时若直接放行，
            # 「清空」就成了一条绕过门禁的捷径（下游一条契约都拿不到却静默通过）。
            st = await self.get_ledger_state(requirement_id) or {}
            if st.get("cleared_at") and not (st.get("entries") or []):
                return {
                    "ok": False,
                    "cleared": True,
                    "items": [],
                    "entries": [],
                    "reason": "跨系统交互契约台账已被清空且尚未重建：请先重跑各系统 "
                              "Research，再点「重新归并」或「重建台账」，否则下游拿不到契约",
                }
            return empty
        return {
            "ok": False,
            "cleared": False,
            "items": items,
            "entries": [{"id": i.get("entry_id"), "iface": i.get("iface"),
                         "status": i.get("status"),
                         "direction_ok": i.get("direction_ok", True),
                         "evidence_ok": i.get("evidence_ok", True)} for i in items],
        }

    async def check_research_interaction_format(self, requirement_id: str,
                                               codebase_id: str = None) -> Dict[str, Any]:
        """research 产出是否满足「跨代码库数据交互专章 + 指定表头」验收标准。

        仅在下列条件全部成立时才检查（任一不满足直接放行，保证单库 / 关闭时零感知）：
          1) `interaction_ledger.enabled`；
          2) `interaction_ledger.require_research_table`（默认 true，可在 sdlc.yaml 关闭）；
          3) 需求绑定 ≥ min_systems 个系统；
          4) 指定了具体系统且该系统已有 research 产出（没跑过不归这里管）。

        拦截语义是「本阶段自身产出未达验收标准」，与「上游待确认 / 台账未闭环」是不同门禁，
        调用方（confirm_stage）按 `blocked_by: research_interaction_format` 单独提示。
        """
        empty = {"ok": True, "issues": [], "entries": 0, "chapter": False, "header": False}
        if not self.ledger_enabled() or not self.ledger_require_research_table():
            return empty
        if not codebase_id:
            return empty
        if not await self.is_multi_codebase(requirement_id):
            return empty
        bindings = await self.ledger_bindings(requirement_id)
        src = next((b for b in bindings if (b.get("id") or "") == codebase_id), None)
        if src is None:
            return empty
        content = await self._research_content(requirement_id, codebase_id)
        if not content:
            return empty
        # 与台账对账：方向 / 证据若已在「跨系统契约台账」确认环节补齐，则 research 门禁不再重复拦截。
        ledger_entries = await self.get_ledger_entries(requirement_id)
        return inspect_research_interaction(
            content, src, bindings,
            require_evidence=self.ledger_require_evidence(),
            require_direction=self.ledger_require_direction(),
            ledger_entries=ledger_entries)

    async def render_interaction_ledger(self, requirement_id: str,
                                        codebase_id: str = None,
                                        stage_id: str = None) -> str:
        """`{interaction_ledger}` 占位符的实际渲染值；台账为空 / 未启用 / 无系统 → 空串。

        会过滤掉对端未绑定的悬空条目（见 `_ledger_entry_actionable`）。
        """
        if not self.ledger_enabled():
            return ""
        entries = await self.get_ledger_entries(requirement_id)
        bound = {b.get("id") for b in (await self.ledger_bindings(requirement_id)) if b.get("id")}
        return render_ledger_projection(entries, codebase_id=codebase_id,
                                       stage_id=stage_id or "", bound_ids=bound)
