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
    ADMISSION_ABSENT,
    ADMISSION_ACCEPTED,
    ADMISSION_DESIGNED,
    ADMISSION_EXTERNAL,
    CANDIDATE_ADMISSIONS,
    FORMAL_ADMISSIONS,
    PHASE_FROZEN,
    PHASE_PROVISIONAL,
    STATUS_CONFIRMED,
    STATUS_CONFLICT,
    STATUS_DRAFT,
    normalize_entry_id,
)
from .chain import merge_chains, parse_chains, summarize_chains
from .endpoints import admit_iface
from .entries import parse_interaction_entries
from .evidence import fabricated_evidence, planning_in_research
from .flow import ifaces_compatible
from .merge import (mark_statement_conflict, merge_candidates, merge_entries,
                    same_statement)
from .render import all_in_scope_confirmed, render_ledger_doc
from .scope import apply_scope, requirement_terms
from .view import VIEW_INBOUND, awaiting_peer, direction_key, entry_view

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
        # 需求链路：只认 research 显式声明的 `flow X = A → B → C`（散文里的逐行箭头是措辞副产物，
        # 拿它当需求链路等于把整章都当链路）。解析也在锁外，纯函数。
        declared = parse_chains(content, bindings, src)
        async with self._ledger_lock(requirement_id):
            return await self._sync_locked(requirement_id, codebase_id, parsed, bindings,
                                           content, force, chains=declared)

    @staticmethod
    def _is_formal(p: Dict[str, Any]) -> bool:
        """准入通道是否属于「正式契约」（进契约表 / 可投影 / 可拦门禁）。"""
        return (p.get("admission") or "") in FORMAL_ADMISSIONS

    @staticmethod
    def _split_inbound(parsed: List[Dict[str, Any]], codebase_id: str,
                       entries: List[Dict[str, Any]]) -> Any:
        """把「本系统为被调方」的入向线索从正式入账里摘出来（出向契约方案 P1）。

        为什么必须摘：同一条交互只允许一个申报者。两侧都写成契约时，措辞差异会被
        `merge_entries` 判成 conflict，人工就得为一件并不矛盾的事裁决一次——归并碎片
        与裁决成本都来自「同一件事写两遍」，不是来自代码证据。

        分流规则（三分支，宁可少判不可误判）：
          - 对端**已经**申报过同一方向（`entries` 里有同向条目）→ 仍交给 `merge_entries`：
            说法一致就并入，不一致就照原判据判争议。真实分歧不能因为「本侧是被调方」
            就被吞掉——这是本方案唯一不能省的信号。
          - 对端尚未申报 → 候选池留痕（`awaiting_peer`），不单独成契约，等对端申报后
            由 `_absorb_inbound` 并入。
          - 外部系统回调（`ext:*` 调用本系统）→ 归「其余」，照常入账：外部没有产出者，
            这笔契约只能本侧记录。

        返回 `(入向候选, 其余条目)`。方向判不出（历史数据 / 链路中间跳）→ 归「其余」，
        保持旧行为。
        """
        # 「对端已申报过」必须同时看**方向 + 接口**：同一对系统之间往往有十几条交互，
        # 只比方向会把「订单→支付」的退款行误判成已被 deduct 申报过，于是漏进正式表。
        known = [(direction_key(e), e.get("iface") or "") for e in (entries or [])
                 if direction_key(e)]

        def _peer_declared(p: Dict[str, Any]) -> bool:
            dkey = direction_key(p)
            if not dkey:
                return False
            return any(dkey == k and ifaces_compatible(i, p.get("iface") or "")
                       for k, i in known)

        inbound: List[Dict[str, Any]] = []
        active: List[Dict[str, Any]] = []
        for p in parsed:
            if entry_view(p, codebase_id) != VIEW_INBOUND:
                active.append(p)
                continue
            if _peer_declared(p):
                active.append(p)          # 对端已申报 → 归并（同说法并入 / 不同说法争议）
                continue
            q = dict(p)
            q["view"] = VIEW_INBOUND
            q["awaiting_peer"] = True
            caller = q.get("caller") or "对端"
            # 保留降级通道已写下的原因（规划内容 / 证据疑点），只追加视角说明——
            # 一条候选可能有多个「为什么进候选池」的理由，覆盖掉就查不出主因了。
            prior = (q.get("admission_reason") or "").strip()
            q["admission_reason"] = ((prior + "；") if prior else "") + (
                f"本系统为被调方：该调用由「{caller}」侧申报，本侧描述只作佐证；"
                "待对端调研确认后归并（不单独成契约，避免同一交互两份说法）")
            inbound.append(q)
        return inbound, active

    @staticmethod
    def _absorb_inbound(entries: List[Dict[str, Any]],
                        candidates: List[Dict[str, Any]]) -> Any:
        """对端已申报的入向线索 → 并入该契约作被调方佐证，不再留在候选池。

        说法一致：只补 `details`（被调方对同一契约的独立陈述，不动版本与状态）。
        说法不一致：标争议——与 `merge_entries` **同一判据**（`same_statement`）和
        同一形状（`mark_statement_conflict`），不在这里另写一套相似度。

        返回 `(剩余候选, 本次标出的争议条目 ID)`：争议要计入本次入账的 conflict 计数，
        否则「台账里多了条争议、同步结果却说 0 冲突」——两处口径又分叉了。
        """
        if not entries or not candidates:
            return candidates, []
        kept: List[Dict[str, Any]] = []
        conflicts: List[str] = []
        for c in candidates:
            if not awaiting_peer(c):
                kept.append(c)
                continue
            dkey = direction_key(c)
            hit = None
            if dkey:
                for e in entries:
                    if direction_key(e) != dkey:
                        continue
                    if ifaces_compatible(e.get("iface") or "", c.get("iface") or ""):
                        hit = e
                        break
            if hit is None:
                kept.append(c)
                continue
            if same_statement(hit.get("detail") or "", c.get("detail") or ""):
                details = dict(hit.get("details") or {})
                src = c.get("source") or "?"
                if c.get("detail") and not details.get(src):
                    details[src] = c.get("detail")
                    hit["details"] = details
                continue
            if hit.get("status") == STATUS_CONFLICT:
                # 已经判过争议：每次重入账都再 +1 版本会制造无意义的修订历史，也会误触发
                # 对端 stale 传导。争议只记一次，后续由人工裁决。
                continue
            mark_statement_conflict(hit, c.get("source") or "?", c.get("detail") or "")
            if hit.get("id"):
                conflicts.append(hit["id"])
        return kept, conflicts

    @staticmethod
    def _downgrade_fabricated(p: Dict[str, Any], bindings: List[Dict[str, Any]]) -> Dict[str, Any]:
        """正式条目里「阶段错位 / 证据全假」的降为候选池（不进契约表）。

        两道判据都收口在 evidence.py，与 research 门禁同源，不在入账层另写：
          1. planning_in_research —— 调研阶段写了「需新建/需改造/新增待实现」等规划内容，
             本身就不合规（规划由 Plan / Design 完成），降候选；
          2. fabricated_evidence —— 任一引用的代码（路径或纯类名符号）核不到，降候选
             （2026-11-24 收紧：不再「整条一条都核不到」才判，同类真路径不替假引用背书）。
        豁免：`accepted`（人工已背书）尊重人工决策，不做自动降级；接口本体已被代码双侧
        命中（`iface_verified=True`）时证据路径写歪不改变契约事实，第二道跳过避免误杀。
        不豁免：`peer_unresearched` / 范围标注不再是免检令牌（2026-11-24 反转）——标了
        「未调研」却填不存在的精确路径正是截图臆造条目的形态，照降候选。
        """
        adm = p.get("admission") or ""
        if adm not in FORMAL_ADMISSIONS:
            return p
        evidence = p.get("evidence") or []
        # 第一道：调研阶段做规划（阶段错位）——不受对端豁免、不看代码库，命中即降候选。
        # 人工已背书（accepted）的条目尊重人工决策，不自动降级。
        if adm != ADMISSION_ACCEPTED:
            marks = planning_in_research(evidence)
            if marks:
                out = dict(p)
                out["admission"] = ADMISSION_ABSENT
                out["admission_reason"] = (
                    f"调研阶段包含规划内容（{'、'.join(marks[:2])}），不属于现状事实；"
                    "新增 / 改造接口的契约由 Design 阶段定义，降为候选")
                return out
        # 第二道：任一引用的代码（路径或纯类名）核不到 → 降候选。对端未调研标注不再豁免，
        # 同行真路径也不替它背书（2026-11-24 收紧）。
        # designed（新增接口本就没有真实路径）/ accepted（人工背书）仍保留跳过。
        # external：对端是绑定库之外的外部系统，其调用点类可能落在未注入的库里、核不到，
        # 由接口形态校验 + 人工确认兜底，不走「本侧路径存在性」这道判据（避免误杀合法外调）。
        if adm in (ADMISSION_DESIGNED, ADMISSION_EXTERNAL, ADMISSION_ACCEPTED):
            return p
        if p.get("iface_verified") is True:
            return p
        missing = fabricated_evidence(evidence, bindings)
        if not missing:
            return p
        out = dict(p)
        out["admission"] = ADMISSION_ABSENT
        out["admission_reason"] = (
            f"证据路径在绑定代码库中均无法核实（{('、'.join(m[:1] for m in missing[:2]))}），"
            "疑似臆造，降为候选待核对真实路径")
        return out

    @staticmethod
    def _promote_candidates(cands: List[Dict[str, Any]],
                            bindings: List[Dict[str, Any]]) -> Any:
        """候选池里的条目重算准入：代码补齐（clone 完成 / 对端补了 Feign Client）后自动转正。

        返回 `(可转正的条目, 仍留在候选池的条目)`。候选不因「重新归并」而消失——
        只要它还是单侧说法，就继续留痕，等证据长出来。

        例外：`origin="deps"`（构建依赖 / SDK 声明读出来的线索）**永不自动转正**。
        它的「准入」本来就能自证成 bilateral（SDK 声明 + 调用方引用），可它没有字段级
        契约内容——自动进契约表只会给下游塞一批「字段待补」的空壳，与「research 报的双方
        共识才算契约」相悖。要转正必须人工点。

        第二类例外：`awaiting_peer`（入向线索，本系统是被调方）。它的准入也可能算出
        bilateral——但那是「这条接口在两侧代码里成立」，不等于「本侧有资格代表对端申报」。
        自动转正会让同一交互重新出现两份契约，正是出向方案要消除的碎片。
        """
        promoted: List[Dict[str, Any]] = []
        kept: List[Dict[str, Any]] = []
        for c in cands or []:
            if (c.get("origin") or "") == "deps":
                kept.append(dict(c))
                continue
            if awaiting_peer(c):
                kept.append(dict(c))
                continue
            try:
                a = admit_iface(c.get("iface") or "", c.get("detail") or "", bindings,
                                peer_id=c.get("peer_id") or "")
            except Exception:
                kept.append(dict(c))
                continue
            cc = dict(c)
            cc["admission"] = a.get("admission") or cc.get("admission")
            cc["admission_reason"] = a.get("admission_reason") or cc.get("admission_reason") or ""
            if cc["admission"] in FORMAL_ADMISSIONS:
                promoted.append(cc)
            else:
                kept.append(cc)
        return promoted, kept

    @staticmethod
    def _merge_candidates(kept: List[Dict[str, Any]],
                          cand_in: List[Dict[str, Any]],
                          state: Dict[str, Any]) -> List[Dict[str, Any]]:
        """候选池 = research 里那些「单侧说法 / 有库不可查 / 代码查不到」的线索。

        只留痕：不投影、不拦门禁、不能被确认，等对端补齐代码或人工转正。
        人工点过「忽略」的候选按指纹记在 `candidate_dismissed`，不因重新入账复活。
        """
        dismissed = set(state.get("candidate_dismissed") or [])
        merged = merge_candidates(kept, cand_in)
        if not dismissed:
            return merged
        return [c for c in merged if (c.get("id") or "") not in dismissed]

    async def _sync_locked(self, requirement_id: str, codebase_id: str,
                           parsed: List[Dict[str, Any]], bindings: List[Dict[str, Any]],
                           content: str, force: bool,
                           chains: List[Dict[str, Any]] = None) -> Dict[str, Any]:
        """临界区：水位线判定 + 归并 + 落库 + 跨侧传导（调用方必须已持有 `_ledger_lock`）。"""
        state = await self.get_ledger_state(requirement_id) or {}
        watermark = dict(state.get("sources") or {})
        sig = hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]
        if not force and (watermark.get(codebase_id) or {}).get("sig") == sig:
            return {"enabled": True, "skipped": "unchanged"}

        watermark[codebase_id] = {"sig": sig, "at": datetime.now().isoformat(),
                                  "stage": self.ledger_source_stage()}
        # 链路是跨系统累积的：本系统声明的业务流并进存量链路（同名合并成一张图）
        merged_chains = merge_chains(state.get("chains") or [], chains or [])
        if not parsed:
            # 解析不出条目也要刷水位线，否则每次确认 / 每次 GET 都会重复解析同一份文档
            if state.get("entries") or state.get("candidates") or merged_chains != (state.get("chains") or []):
                state["sources"] = watermark
                state["chains"] = merged_chains
                phase = await self.ledger_phase(requirement_id, bindings=bindings)
                state["phase"] = phase["phase"]
                state["pending_systems"] = phase["pending_systems"]
                state["bound_systems"] = phase["bound_systems"]
                await self._save_ledger_state(requirement_id, state)
            return {"enabled": True, "skipped": "no_entries",
                    "total": len(state.get("entries") or []),
                    "candidates": len(state.get("candidates") or [])}

        prev_entries = self.entries_with_status(state)
        prev_status = {e.get("id"): e.get("status") for e in prev_entries}
        # 定稿阶段（时序闸门）：还有绑定系统没跑完来源阶段 → 本次入账一律不许自动闭环。
        # 入账本身照旧（新增 / 修订 / 冲突都照常记账），只是不给「已确认」——单侧说法不能
        # 冒充双方共识；真正的定稿判定由 `finalize_ledger_if_frozen` 在末个系统确认时触发。
        phase = await self.ledger_phase(requirement_id, bindings=bindings)
        provisional = phase["phase"] == PHASE_PROVISIONAL
        # 准入分流：只有「双侧代码角色一致命中」这类才进契约表；单侧 / 有库不可查 /
        # 双侧都查不到 → 候选池（不投影、不拦门禁、不能被确认）。见 common.ADMISSION_*。
        # 证据真实性兜底：正式条目若代码证据全假（且无对端待确认豁免），也降候选池——
        # 判据与 research 门禁同源（fabricated_evidence），假证据进不了正式契约表。
        promoted, kept = self._promote_candidates(state.get("candidates"), bindings)
        parsed = [self._downgrade_fabricated(p, bindings) for p in parsed]
        # 视角归一（出向契约方案 P1）：入向（对端调本系统）不进正式契约表——同一条交互
        # 只允许一个申报者，否则两侧措辞差异必然被归并判成 conflict。入向线索进候选池
        # 留痕（awaiting_peer），对端已申报的由 `_absorb_inbound` 并进去作被调方佐证。
        inbound, parsed = self._split_inbound(parsed, codebase_id, prev_entries)
        formal = promoted + [p for p in parsed if self._is_formal(p)]
        cand_in = [p for p in parsed if not self._is_formal(p)] + inbound
        entries, changes, next_serial = merge_entries(
            prev_entries, prev_status, formal, int(state.get("next_serial") or 1),
            removed=state.get("removed_history") or [], provisional=provisional)
        candidates, absorbed_conflicts = self._absorb_inbound(
            entries, self._merge_candidates(kept, cand_in, state))
        for cid in absorbed_conflicts:
            if cid not in changes["conflict"]:
                changes["conflict"].append(cid)
        revision = int(state.get("revision") or 0) + 1
        req = None
        try:
            req = await self.forge_db.get_requirement(requirement_id)
        except Exception:
            req = None
        # 相关性：台账只装**本次需求链路经过**的交互（主判据见 ledger/chain.py）。
        # 放在 merge 之后是有意的——存量条目每次入账都按当前链路重算：research 补声明了新的
        # 业务流、或标题改了，范围跟着变，不会有一批「按旧判据判过、之后再也不重算」的僵尸标记。
        # 人工改判过（`scope_locked`）的条目在 apply_scope 里被跳过，不覆盖人的结论。
        terms = requirement_terms((req or {}).get("name") or "", (req or {}).get("content") or "")
        for item in list(entries) + list(candidates):
            apply_scope(item, terms, merged_chains, bindings)
        doc = render_ledger_doc(entries, requirement_name=(req or {}).get("name") or "",
                                revision=revision, chains=merged_chains)
        all_confirmed = all_in_scope_confirmed(entries)
        now = datetime.now().isoformat()
        state.update({
            "requirement_id": requirement_id,
            "stage_id": LEDGER_STAGE_ID,
            "codebase_id": "",
            "status": STATUS_CONFIRMED if all_confirmed else STATUS_DRAFT,
            "draft_content": doc,
            "confirmed_content": doc if all_confirmed else "",
            "entries": entries,
            "candidates": candidates,
            "next_serial": next_serial,
            "sources": watermark,
            "revision": revision,
            "updated_at": now,
            # 定稿阶段（读侧直接下发，门禁 / 前端徽标共用同一份判定）
            "phase": phase["phase"],
            "pending_systems": phase["pending_systems"],
            "bound_systems": phase["bound_systems"],
            # 相关性判据：链路优先（需求实现经过的系统拓扑），前端展示「按什么判的相关」，
            # 出偏差时好解释、好人工改判
            "scope_terms": {"name": terms.get("name"), "core": terms.get("core"),
                            "usable": terms.get("usable"), "basis": "chain" if merged_chains else "title"},
            "chains": merged_chains,
            "virtual": True,     # 需求级虚拟阶段（非管道阶段，前端按此区别渲染）
        })
        if provisional:
            # 回到「未定稿」= 既有定稿结论作废：清掉 frozen_at，等末个系统确认后重新定稿对账
            state.pop("frozen_at", None)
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
                    f"冲突 {len(changes['conflict'])}，契约 {len(entries)} 条 / "
                    f"候选 {len(candidates)} 条"
                    + (f"（{len(promoted)} 条候选已转正）" if promoted else ""))
        return {"enabled": True, "revision": revision, "total": len(entries),
                "candidates": len(candidates), "promoted": len(promoted),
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
