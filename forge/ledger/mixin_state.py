"""台账状态读写与访问器。"""

import asyncio
import logging

from datetime import datetime
from typing import (
    Any,
    Dict,
    List,
)
from ..stage_config import LEDGER_STAGE_ID
from ..stage_context import StageContextMixin

from .rows import parse_ledger_status
from .scope import SCOPE_IN, SCOPE_OUT
from .sanitize import sanitize_entry
from .render import all_in_scope_confirmed, render_ledger_doc
from .common import (
    PHASE_FROZEN,
    PHASE_PROVISIONAL,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    binding_display_name,
    normalize_entry_id,
)

logger = logging.getLogger(__name__)

class LedgerStateMixin(StageContextMixin):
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

    async def set_entry_scope(self, requirement_id: str, entry_id: str,
                              scope: str) -> Dict[str, Any]:
        """人工改判一条契约「是否属于本需求范围」（`in` / `out` / `auto`）。

        相关性是**提示**不是判决：链路判定再准也会遇到「链路没声明到 / 同一条边上还有别的
        业务动作」这类边界。人一键改判即可，改完打 `scope_locked`——之后重新归并不会把人的
        结论翻回去（旧实现每次入账都无条件重算，人工折叠形同没做）。`auto` = 撤掉人工结论，
        交回链路判定。

        **必须联动阶段文档**（用户 2026-11-17：「忽略和删除某项契约时，在阶段的输出文档中
        也需要移除对应的部分，确保阶段文档能正确确认」）：文档就是确认面，`- [ ]` 会被
        `get_own_pending` 当成待确认事项。旧实现只改 `entries` 里的字段、不重渲染文档，于是
        被忽略的契约仍以「待确认」躺在台账文档里——门禁早已放行（`out` 不拦门禁），阶段却
        永远确认不掉。所以这里一次做完四件事：
          1. 重渲染台账文档（`out` 的条目从表格 / 待确认 / 已确认 / 业务流里消失）；
          2. 整体状态按**范围内**条目重算（忽略的那条不再把台账永久卡在「待定稿」）；
          3. 摘除下游系统文档里该条目的 `[C-x]` 引用；原本已投影出去的，连投影块一起摘；
          4. 状态真的从「下游可见」变成「不可见」（或反之）时，让相关系统自 plan 起 stale，
             否则下游会继续拿着一条已被忽略的契约施工。
        """
        scope = (scope or "").strip()
        if scope not in (SCOPE_IN, SCOPE_OUT, "auto"):
            raise ValueError("scope 只能是 in / out / auto")
        purged_docs = 0
        entries: List[Dict[str, Any]] = []
        target: Dict[str, Any] = {}
        prior_scope = ""
        prior_status = ""
        async with self._ledger_lock(requirement_id):
            state = await self.get_ledger_state(requirement_id) or {}
            entries = [dict(e) for e in (state.get("entries") or [])]
            found = None
            for e in entries:
                if normalize_entry_id(e.get("id") or "") == normalize_entry_id(entry_id):
                    found = e
                    break
            if found is None:
                raise ValueError(f"台账条目不存在：{entry_id}")
            target = found
            prior_scope = target.get("scope") or ""
            prior_status = target.get("status") or ""
            if scope == "auto":
                target.pop("scope_locked", None)
                target["scope_reason"] = "已撤掉人工结论，下次归并按链路重新判定"
            else:
                target["scope"] = scope
                target["scope_locked"] = True
                target["scope_reason"] = ("人工纳入：按本次需求范围处理" if scope == SCOPE_IN
                                          else "人工排除：与本次需求无关")
            state["entries"] = entries
            # ---- 文档 + 状态同上一次改判一起落库（否则面板与文档会短暂各说各话）----
            req = None
            try:
                req = await self.forge_db.get_requirement(requirement_id)
            except Exception:
                req = None
            now = datetime.now().isoformat()
            doc = render_ledger_doc(entries, requirement_name=(req or {}).get("name") or "",
                                    revision=int(state.get("revision") or 0),
                                    chains=state.get("chains") or [])
            finalized = all_in_scope_confirmed(entries)
            state.update({
                "status": STATUS_CONFIRMED if finalized else STATUS_DRAFT,
                "draft_content": doc,
                "confirmed_content": doc if finalized else "",
                "updated_at": now,
            })
            if finalized:
                state["confirmed_at"] = state.get("confirmed_at") or now
            else:
                state.pop("confirmed_at", None)
            await self._save_ledger_state(requirement_id, state)

        # ---- 锁外做传导：涉及多个阶段文档的读写，不该占着台账锁 ----
        in_scope_now = (target.get("scope") or "") != SCOPE_OUT
        was_downstream = (prior_scope != SCOPE_OUT and prior_status == STATUS_CONFIRMED)
        try:
            purged_docs = await self._purge_ledger_in_system_docs(
                requirement_id, entry_ids=[target.get("id") or entry_id],
                drop_projection=was_downstream)
        except Exception as e:
            logger.warning(f"[ledger] 范围改判后清理系统文档失败（req={requirement_id}, "
                           f"entry={target.get('id')}）: {e}")
        try:
            if was_downstream and not in_scope_now:
                # 已投影出去的契约被忽略：下游不能再拿着它施工
                await self._stale_all_systems(requirement_id)
            elif prior_scope == SCOPE_OUT and in_scope_now and prior_status == STATUS_CONFIRMED:
                # 忽略过的契约被纳回：下游须重跑一次才能拿到这条投影
                await self._propagate_ledger_changes(requirement_id, entries,
                                                     [target.get("id") or entry_id])
        except Exception as e:
            logger.warning(f"[ledger] 范围改判后标记 stale 失败（req={requirement_id}）: {e}")
        return {"entry_id": target.get("id"), "scope": target.get("scope"),
                "locked": bool(target.get("scope_locked")),
                "purged_docs": purged_docs,
                "status": state.get("status") or "pending"}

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
        """把文档里的实时状态叠加回 entries（文档是单一事实源）。

        叠加后统一过一遍契约清洗：库里的存量条目可能带着 research 的调研范围标注
        （「⚠️未验证（本次未调研该系统的代码）」），那是过程信息不是契约内容。
        在读回这一处清洗，能保证 UI / 投影 / 门禁 / 评审签名看到的口径一致——
        已确认条目绝不会再显示「未验证」。
        """
        entries = [dict(e) for e in (state or {}).get("entries") or []]
        status = parse_ledger_status((state or {}).get("draft_content")
                                     or (state or {}).get("confirmed_content") or "")
        out: List[Dict[str, Any]] = []
        for e in entries:
            live = status.get(e.get("id"))
            if live:
                e["status"] = live
            out.append(sanitize_entry(e))
        return out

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

    async def ledger_phase(self, requirement_id: str,
                           bindings: List[Dict[str, Any]] = None) -> Dict[str, Any]:
        """台账**定稿阶段**：`provisional`（有绑定系统还没完成来源阶段）/ `frozen`（全部确认过）。

        为什么需要它：契约是「两个系统之间」的事实，而 research 一次只注入一个系统的代码。
        系统 A 先确认、B 还没跑时，台账里全是 A 的**单侧说法**——实测 C-1 的
        `POST /pay/pos`、C-3 的 `POST /notify/yeshang` 在支付系统里根本不存在，都是 A
        「替 B 编」的。所以定稿时机必须是「最后一个绑定系统确认完成」那一刻，而不是
        「第一个系统确认」就定稿。判定依据只看来源阶段的状态，不看条目内容：
        单库需求 / 台账关闭时恒为 frozen（否则单库需求会被永久拦在下游门外）。

        返回 `{phase, pending_systems, bound_systems, source_stage, reason}`；
        `pending_systems` 是「还没确认来源阶段」的绑定（id + 展示名），直接用于门禁文案。
        """
        empty = {"phase": PHASE_FROZEN, "pending_systems": [], "bound_systems": 0,
                 "source_stage": "", "reason": ""}
        if not self.ledger_enabled():
            return {**empty, "reason": "disabled"}
        binds = list(bindings if bindings is not None
                     else (await self.ledger_bindings(requirement_id) or []))
        stage = self.ledger_source_stage()
        if len(binds) < max(2, self.ledger_min_systems()):
            return {**empty, "bound_systems": len(binds), "source_stage": stage,
                    "reason": "single_system"}
        pending: List[Dict[str, str]] = []
        for b in binds:
            cid = b.get("id") or ""
            try:
                st = await self.state.get_state(requirement_id, stage, cid or None) or {}
            except Exception as e:
                # 读不到就当「未完成」：宁可多拦一次（用户点一下重跑），也不要拿半套信息定稿
                logger.warning(f"[ledger] 读取 {stage} 状态失败（codebase={cid or '-'}）: {e}")
                st = {}
            if not ((st.get("status") or "") == "confirmed"
                    and (st.get("confirmed_content") or "")):
                pending.append({"id": cid, "name": binding_display_name(b) or cid or "未命名"})
        return {
            "phase": PHASE_PROVISIONAL if pending else PHASE_FROZEN,
            "pending_systems": pending,
            "bound_systems": len(binds),
            "source_stage": stage,
            "reason": "",
        }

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
        locks = self.ctx.ledger_locks
        key = str(requirement_id)
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock
