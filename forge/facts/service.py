"""CodeFactsService：代码事实清单的物化 / 读写 / 投影（业务逻辑唯一实现处）。

依赖全部从构造函数注入（与 `GateService` 同一形态）：能在不构造编排器的前提下独立测这条
链路，也保证「清单怎么算」只有一份口径——`stage_gate` / `runners_doc` / API 都读这里。

三条设计约束（改本文件前先读）：

1. **物化只用已核过的原料**：来源阶段产出里的代码引用 + 已确认契约条目上的证据，
   逐条过 `ledger/evidence.py` 的存在性与行号核验，**核得到的才进清单**。清单里没有的
   名字不代表不存在（可能只是没被引用过），所以清单是「可引用白名单」，不是「全量索引」。
2. **幂等靠内容签名**：来源产出 + 绑定集 + 策略三者合成水位线，任一变了才重算；
   重复确认 / 重复 GET 不会让编号漂移，也不会反复走一遍仓库扫描。
3. **判假不抛异常**：仓库读不到、路径太深、单文件过大——一律退化成「这条不进清单」，
   整体返回结构化结果。事实清单是辅助信息，它出故障不能把阶段运行与确认打挂。
"""

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..stage_config import FACTS_STAGE_ID, FACTS_STAMP_KEY
from .common import (
    SRC_BUILD,
    SRC_GAP,
    SRC_RESEARCH,
    TIER_CITABLE,
    extract_context_files,
    extract_gap_rows,
    extract_new_decls,
    extract_refs,
    fact_identity,
    now_iso,
)
from .render import render_facts_projection
from .resolve import facts_from_entries, resolve_refs
from .store import (
    MAX_BUILD_PATHS,
    bindings_signature,
    content_signature,
    count_by_tier,
    empty_state,
    live_facts,
    merge_facts,
    merge_ref_check,
    normalize_fact,
)
from .cites import verify_cites
from .verify import (VERDICT_FABRICATED, VERDICT_LISTED, VERDICT_TRUE,
                     attach_suggestions, basename_counts, path_miss_reason,
                     verify_doc_references)

logger = logging.getLogger(__name__)


class CodeFactsService:
    """需求级代码事实清单（虚拟阶段 `code_facts`，共享槽 codebase_id=None）。"""

    def __init__(self,
                 state: Any = None,
                 config: Any = None,
                 bindings: Optional[Callable[[str], Any]] = None,
                 ledger_entries: Optional[Callable[[str], Any]] = None,
                 lock: Optional[Callable[[str], Any]] = None,
                 mark_stale: Optional[Callable[..., Any]] = None):
        self.state = state
        self.config = config
        self._bindings = bindings or (lambda rid: [])
        self._ledger_entries = ledger_entries or (lambda rid: [])
        self._lock = lock
        # 失效传导的执行侧（编排器 `mark_systems_stale`）：服务只判「该不该传」，
        # 怎么标脏（哪些阶段、什么文案）是门禁侧的口径，不在这里另写一套。
        self._mark_stale = mark_stale

    # ---------------- 策略读取（全部经 ConfigService，杜绝第二套口径） ----------------

    def _c(self, name: str, *args) -> Any:
        fn = getattr(self.config, name, None)
        return fn(*args) if callable(fn) else None

    def enabled(self) -> bool:
        return bool(self._c("facts_enabled"))

    def mode(self, stage_id: str = "", stage: Optional[Dict[str, Any]] = None) -> str:
        return str(self._c("facts_mode", stage_id, stage) or "off")

    def granularity(self, stage_id: str = "",
                    stage: Optional[Dict[str, Any]] = None) -> str:
        return str(self._c("facts_granularity", stage_id, stage) or "symbol")

    def cite_mode(self, stage_id: str = "",
                  stage: Optional[Dict[str, Any]] = None) -> str:
        """引用完整性拦截策略：`enforce` / `observe` / `off`。

        与 `mode()` 正交：`mode` 管「要不要把清单注入提示词、要不要按旧口径判假」，
        `cite_mode` 管「引用形态不合格时拦不拦」。两者分开是因为「注入」与「拦截」的
        代价差一个量级——注入错了只是提示词长一点，拦错了会让整条需求确认不了。
        """
        return str(self._c("code_cite_mode", stage_id, stage) or "observe")

    def _int(self, key: str, default: int) -> int:
        try:
            return int(self._c("facts_int", key, default, 0) or default)
        except (TypeError, ValueError):
            return default

    def _policy(self, key: str, default: Any = None) -> Any:
        return self._c("facts_policy_value", key, default)

    def budget_for(self, repo_budget: Optional[int]) -> Optional[int]:
        """投影预算：有窗口上限时按「代码库现状」预算的比例分摊，否则用策略原值。

        比例默认 0.35——清单是给 `{codebase}` 补行号用的，量级应与它同阶；给多了会挤掉
        原始仓库结构，反而让模型看不到全貌（与 stage_repo 的两段式索引此消彼长）。
        """
        if repo_budget and repo_budget > 0:
            ratio = self._policy("budget_ratio", 0.35)
            try:
                return max(1200, int(repo_budget * float(ratio)))
            except (TypeError, ValueError):
                return max(1200, int(repo_budget * 0.35))
        return self._int("budget_chars", 6000)

    # ---------------- 状态读写 ----------------

    async def get_state(self, requirement_id: str) -> Dict[str, Any]:
        if self.state is None:
            return {}
        try:
            st = await self.state.get_state(requirement_id, FACTS_STAGE_ID, None)
        except Exception as e:  # 读不到 = 没有清单，不阻断阶段运行
            logger.warning(f"[facts] 读取代码事实清单失败（req={requirement_id}）: {e}")
            return {}
        return st or {}

    async def _save(self, requirement_id: str, st: Dict[str, Any]) -> None:
        # 与台账同款：直接 _persist 落共享槽（codebase_id=None），不走 save_draft，
        # 否则派生产物会把虚拟阶段标成 draft、混进「待确认」计数。
        await self.state._persist(requirement_id, FACTS_STAGE_ID, st, None)

    def lock_for(self, requirement_id: str):
        if self._lock is not None:
            return self._lock(requirement_id)
        return asyncio.Lock()

    async def facts(self, requirement_id: str,
                    codebase_id: str = None) -> List[Dict[str, Any]]:
        st = await self.get_state(requirement_id)
        items = live_facts(st.get("facts") or [])
        if codebase_id:
            items = [f for f in items if (f or {}).get("system") == codebase_id]
        return items

    # ---------------- 物化 ----------------

    async def signature(self, requirement_id: str) -> str:
        """当前原料签名（不写库）：门禁与「是否需重算」都读它。"""
        parts = [await self._sources_blob(requirement_id)]
        parts.append(await self._bindings_blob(requirement_id))
        parts.append(await self._build_paths_blob(requirement_id))
        parts.append(str(self._policy("granularity", "symbol")))
        parts.append(str(self._int("max_facts", 120)))
        return content_signature(*parts)

    async def _build_paths_blob(self, requirement_id: str) -> str:
        """构建合入文件的指纹：它改变了「清单里该有哪些条目」，必须进水位线。

        不进去的话，`absorb_build_changes` 写入 `build_paths` 后一次普通 derive 会被
        「签名未变」短路掉，新增文件永远进不了清单（而构建确认每次都走这条路）。
        """
        st = await self.get_state(requirement_id) or {}
        refs = st.get("build_paths") or {}
        rows = [f"{sys}:{path}" for sys, paths in sorted(refs.items()) for path in (paths or [])]
        return content_signature("\n".join(rows))

    async def _bindings_blob(self, requirement_id: str) -> str:
        return bindings_signature(await self._resolve(self._bindings, requirement_id))

    async def _sources_blob(self, requirement_id: str) -> str:
        srcs = await self.source_contents(requirement_id)
        return content_signature(*[f"{k}::{v or ''}" for k, v in sorted(srcs.items())])

    async def source_contents(self, requirement_id: str) -> Dict[str, str]:
        """来源阶段产出：`{codebase_id: 正文}`，draft 优先 confirmed 兜底。

        读法与台账入账口径一致（`_research_content`）：用户在 research 上逐条确认时正文
        仍在 draft 里，只读 confirmed 会让刚确认的引用永远进不了清单。
        来源阶段由配置声明（默认工作流首阶段），不在代码里写死 "research"。
        """
        if self.state is None:
            return {}
        stages = self.source_stages()
        out: Dict[str, str] = {}
        for b in (await self._resolve(self._bindings, requirement_id) or []):
            cid = str((b or {}).get("id") or "")
            if not cid:
                continue
            texts: List[str] = []
            for sid in stages:
                try:
                    st = await self.state.get_state(requirement_id, sid, cid) or {}
                except Exception as e:
                    logger.warning(f"[facts] 读取 {sid}/{cid} 产出失败: {e}")
                    continue
                body = st.get("draft_content") or st.get("confirmed_content") or ""
                if body:
                    texts.append(body)
            if texts:
                out[cid] = "\n\n".join(texts)
        return out

    def source_stages(self) -> List[str]:
        return list(self._c("facts_source_stages") or [])

    @staticmethod
    async def _resolve(fn: Callable, *args, **kwargs) -> Any:
        res = fn(*args, **kwargs)
        if asyncio.iscoroutine(res) or isinstance(res, asyncio.Future):
            return await res
        return res

    async def derive(self, requirement_id: str, force: bool = False,
                     scope: Optional[List[str]] = None) -> Dict[str, Any]:
        """重算清单并落库（幂等：签名一致且非 force → 直接返回现状）。

        `scope` 给定时只重算这些系统的事实（单系统 research 确认后的增量刷新）：
        其余系统的既有条目原样保留——A 系统重新调研不该把 B 系统的事实标成失效。
        """
        if not self.enabled():
            return {"enabled": False, "skipped": "disabled"}
        if self.state is None:
            return {"enabled": True, "skipped": "no_state"}
        bindings = await self._resolve(self._bindings, requirement_id) or []
        if not bindings:
            return {"enabled": True, "skipped": "no_bindings"}
        sig = await self.signature(requirement_id)
        cur = await self.get_state(requirement_id)
        if not force and cur.get("signature") == sig and cur.get("facts"):
            return {"enabled": True, "skipped": "fresh",
                    "counts": cur.get("counts") or count_by_tier(cur.get("facts") or []),
                    "signature": sig}

        # 解析（含仓库扫描）在锁外：纯读，不碰共享状态。临界区只包「读→归并→写」。
        try:
            derived, contract_only, new_decls, err, gaps = await self._collect(
                requirement_id, bindings, scope, cur.get("build_paths") or {})
        except Exception as e:
            logger.warning(f"[facts] 物化代码事实失败（req={requirement_id}）: {e}")
            return {"enabled": True, "skipped": "error", "error": str(e)[:200]}

        async with self.lock_for(requirement_id):
            st = await self.get_state(requirement_id) or empty_state()
            facts, seq, diff = merge_facts(st.get("facts") or [], derived,
                                           int(st.get("seq") or 0), scope=scope)
            st.update({
                "facts": facts, "seq": seq,
                "contract_only": contract_only, "new_decls": new_decls,
                # 对照表快照按系统覆盖：某系统重算只换它自己那几行，别系统的对齐关系
                # 不该因为一次增量刷新被抹掉（scope 为 None 时全量替换）。
                "gaps": _merge_gaps(st.get("gaps") or [], gaps, scope),
                "signature": sig, "updated_at": now_iso(),
                "counts": count_by_tier(facts), "derive_error": err,
                "bound_systems": len(bindings),
            })
            st["status"] = "materialized"
            await self._save(requirement_id, st)
        logger.info(f"[facts] 代码事实清单刷新（req={requirement_id}）：新增 {diff['added']}、"
                    f"复核 {diff['renewed']}、失效 {diff['vanished']}，"
                    f"可引用 {st['counts'].get(TIER_CITABLE)} 条")
        return {"enabled": True, "skipped": "", "added": diff["added"],
                "renewed": diff["renewed"], "vanished": diff["vanished"],
                "counts": st["counts"], "signature": sig}

    async def _collect(self, requirement_id: str, bindings: List[Dict[str, Any]],
                       scope: Optional[List[str]],
                       build_paths: Optional[Dict[str, Any]] = None
                       ) -> Tuple[List[Dict[str, Any]],
                                                             List[Dict[str, Any]],
                                                             List[str], str,
                                                             List[Dict[str, Any]]]:
        """原料 → 候选 → 已核验事实（含 ③ 契约锚点与 ④ 新增声明）。"""
        srcs = await self.source_contents(requirement_id)
        per_system = max(10, self._int("max_facts", 120) // max(1, len(bindings)))
        derived: List[Dict[str, Any]] = []
        new_decls: List[str] = []
        gaps: List[Dict[str, Any]] = []
        err = ""
        # ⓪ 构建合入的文件：模型下一步要引用的正是它刚写出来的代码。research 产出里
        # 不可能提到它们，所以必须由 `build_paths` 这条来源单独喂给清单，否则评审 / 测试
        # 阶段一引用新建文件就被判臆造（判定器没有「这是本次新建」的概念）。
        for cb_id, paths in sorted((build_paths or {}).items()):
            if scope and str(cb_id) not in {str(s) for s in scope}:
                continue
            cands = [{"token": p, "path": p, "line": None, "end": None,
                      "symbol": Path(str(p)).stem, "seg": True}
                     for p in (paths or [])[:per_system * 3] if p]
            if not cands:
                continue
            got = resolve_refs(cands, _only(bindings, cb_id) or bindings,
                               max_facts=per_system, src=SRC_BUILD)
            derived += got
        for cb_id, text in sorted(srcs.items()):
            if scope and str(cb_id) not in {str(s) for s in scope}:
                continue
            if not (text or "").strip():
                continue
            # 先吃《能力缺口对照表》的来源路径：它们是模型显式对齐「需求功能点 ↔ 现有实现」
            # 的结果，`max_facts` 截断时必须留在清单里（排序靠前的意义就在这）。
            gap_facts, gap_rows = await self._gap_facts(text, bindings, cb_id, per_system)
            derived += gap_facts
            gaps += gap_rows
            cands = extract_refs(text, limit=per_system * 3)
            got = resolve_refs([c for c in cands if c.get("path")],
                               _only(bindings, cb_id) or bindings,
                               max_facts=per_system, src=SRC_RESEARCH)
            # 纯类名候选单独走一遍：它们要在全绑定集里按文件名唯一命中才算数
            got += resolve_refs([c for c in cands if not c.get("path")],
                                bindings, max_facts=per_system, src=SRC_RESEARCH)
            derived += got
            for tok in extract_new_decls(text):
                if tok not in new_decls:
                    new_decls.append(tok)

        entries = await self._resolve(self._ledger_entries, requirement_id) or []
        ledger_facts, bare_ids = facts_from_entries(
            [e for e in entries if (e or {}).get("status") == "confirmed"],
            bindings, max_facts=self._int("max_facts", 120))
        derived += ledger_facts
        contract_only = [{"id": eid, "iface": _iface_of(entries, eid)} for eid in bare_ids]

        # 同一 (system,path,line,symbol) 可能来自 research 与 ledger 两处：合并并保留来源标记
        derived = _dedup(derived)
        cap = self._int("max_facts", 120)
        if len(derived) > cap:
            derived = derived[:cap]
            err = f"truncated:{cap}"
        return derived, contract_only, new_decls, err, gaps

    async def _gap_facts(self, text: str, bindings: List[Dict[str, Any]],
                         cb_id: str, per_system: int
                         ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """《能力缺口对照表》→ (可引用事实, 对照表行快照)。

        与正文引用分开处理是有意的：对照表是模型**显式**做的「需求功能点 ↔ 现有实现」
        对齐，下游 design/plan 最需要的就是这份对应关系；但表里的路径同样可能是臆造的，
        所以照样过 `resolve_refs` 核验——核不到的不进清单，只在行快照里留 `resolved=false`
        供追溯（留在快照里而不是丢掉的唯一目的：重算后能看出「上一版引用过的路径没了」）。

        `status="gap"` 的行不产事实：作者已写明该功能点没有既有实现，硬把「参考借鉴」的
        路径升成可引用白名单条目，等于替模型预设了一个它本应自己论证的落点。
        """
        rows = extract_gap_rows(text) or []
        usable = [r for r in rows if r.get("cand") and r.get("status") != "gap"]
        path_c = [r["cand"] for r in usable if r["cand"].get("path")]
        name_c = [r["cand"] for r in usable if not r["cand"].get("path")]
        got: List[Dict[str, Any]] = []
        if path_c:
            got += resolve_refs(path_c, _only(bindings, cb_id) or bindings,
                                max_facts=per_system, src=SRC_GAP)
        if name_c:
            got += resolve_refs(name_c, bindings, max_facts=per_system, src=SRC_GAP)
        hit_paths = {str(f.get("path") or "").lower() for f in got}
        hit_syms = {str(f.get("symbol") or "").lower() for f in got}
        for f in got:
            f["from_gap"] = True

        def _resolved(rel: str, sym: str) -> bool:
            """该行是否真落成了清单条目——省略号写法按文件名命中，其余按归一化路径比对。

            比对的是**解析后**的路径：作者写 `.../PayAuditHandler.java`，清单里存的是
            `svc/src/main/java/com/x/pay/PayAuditHandler.java`，按字面串比会把已核到的
            行标成未核到，快照就成了误导性的「审计证据」。
            """
            if not rel:
                return sym.lower() in hit_syms
            low = rel.lower()
            if low in hit_paths:
                return True
            if any(p in ("...", "…", "..") for p in low.split("/")):
                tail = low.rsplit("/", 1)[-1]
                return sum(1 for p in hit_paths
                           if p == tail or p.endswith("/" + tail)) == 1
            return False

        brief: List[Dict[str, Any]] = []
        for r in rows:
            cand = r.get("cand") or {}
            rel = str(cand.get("path") or "").strip()
            sym = str(cand.get("symbol") or "").strip()
            brief.append({
                "feature": r.get("feature") or "",
                "status": r.get("status") or "",
                "system": str(cb_id or ""),
                "path": rel,
                "symbol": sym,
                "resolved": _resolved(rel, sym),
            })
        return got, [b for b in brief if b["feature"] or b["path"] or b["symbol"]]

    # ---------------- 构建合入后的增量刷新 ----------------

    async def absorb_build_changes(self, requirement_id: str, codebase_id: Optional[str],
                                   changes: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """构建产出合入原检出后，把清单对齐到磁盘真实状态（P2-b）。

        只在**确认构建**（副本已快进合入 / 未隔离时直接改真实目录）后调用——隔离副本里
        的改动还没落地，那时升格等于把「可能被驳回的代码」写进白名单。

        零变更一律原样返回、不重算、不标脏：确认按钮每次都会走这里，任何一次空改动都
        触发一遍全仓扫描 + 下游标脏，代价是用户从此不敢点确认。

        返回 `{skipped | systems, added, gone, stale}`；`stale` 是本次判定「该向下游传导」
        的系统列表（已实际调用注入的 `mark_stale`，未注入时只回报不执行）。
        """
        if not self.enabled():
            return {"enabled": False, "skipped": "disabled"}
        if self.state is None:
            return {"enabled": True, "skipped": "no_state"}
        ch = changes or {}
        if not ch.get("checked"):
            return {"enabled": True, "skipped": "unchecked"}   # 非 git 仓 / git 不可用：不判也不动
        bindings = await self._resolve(self._bindings, requirement_id) or []
        touched = _changes_by_system(ch, bindings, codebase_id)
        if not touched:
            return {"enabled": True, "skipped": "no_changes"}

        async with self.lock_for(requirement_id):
            st = await self.get_state(requirement_id) or empty_state()
            # 失效判定按**行号无关同一性**比较：构建合入后符号挪行是常态，含行号的
            # key 比较会把「符号还在、只是挪了位置」误报成失去可引用条目
            # （签名不变、可引用数不变也照标脏，2026-12-22 实测误标 plan/design/build）。
            # 报数仍按事实条数：同一符号的多条锚点（类声明 + 文档引用行）删文件时都算失去。
            before_facts = [f for f in live_facts(st.get("facts") or [])
                            if (f or {}).get("tier") == TIER_CITABLE]
            before = {fact_identity(str(f.get("key") or "")) for f in before_facts}
            refs: Dict[str, List[str]] = {str(k): list(v or [])
                                          for k, v in (st.get("build_paths") or {}).items()}
            for sys_id, d in touched.items():
                drop = {_norm_rel(p) for p in d["deleted"]}
                kept = [p for p in refs.get(sys_id, []) if _norm_rel(p) not in drop]
                have = {_norm_rel(p) for p in kept}
                for p in list(d["added"]) + list(d["modified"]):
                    n = _norm_rel(p)
                    if n and n not in have:
                        kept.append(n)
                        have.add(n)
                refs[sys_id] = kept[-MAX_BUILD_PATHS:]
            st["build_paths"] = refs
            st["build_sync"] = {"at": now_iso(), "systems": sorted(touched),
                                "files": {s: {k: len(v or []) for k, v in d.items()}
                                          for s, d in touched.items()}}
            await self._save(requirement_id, st)

        # 重算放在锁外、写库之后：`derive` 自己取同一把锁，嵌套会自死锁。
        res = await self.derive(requirement_id, force=True, scope=sorted(touched))
        after_state = await self.get_state(requirement_id) or {}
        after = {fact_identity(str(f.get("key") or ""))
                 for f in live_facts(after_state.get("facts") or [])
                 if (f or {}).get("tier") == TIER_CITABLE}
        lost = sorted({str(f.get("key") or "") for f in before_facts
                       if fact_identity(str(f.get("key") or "")) not in after})
        stale = sorted({k.split("|", 1)[0] for k in lost if "|" in k})
        marked = 0
        if lost and callable(self._mark_stale):
            try:
                # `policy="facts"`：标脏范围按**清单参与模式**筛阶段，不按台账模式。
                # 沿用台账口径会出现「台账关了、代码引用失效却没人被标脏」的静默漏传。
                # source 必须用专用值 `code_facts`：它不是「上游阶段产出变更」，而是
                # 「构建合入后清单失去可引用条目」——借阶段 id 当 source 会被前端
                # 渲染成「上游（Build · 构建）已变更」，让用户以为依赖接错了（2026-12-22 实测）。
                marked = int(await self._resolve(self._mark_stale, requirement_id,
                                                 stale, "code_facts", policy="facts") or 0)
            except Exception as e:      # 传导失败不影响清单本身（判据已落库）
                logger.warning(f"[facts] 构建后失效传导失败（req={requirement_id}）: {e}")
        logger.info(f"[facts] 构建后清单对齐（req={requirement_id}）：参与系统 "
                    f"{len(touched)}、失去可引用条目 {len(lost)}、标脏 {marked}")
        return {"enabled": True, "skipped": "", "systems": sorted(touched),
                "derive": res, "lost": lost[:20], "lost_count": len(lost),
                "stale": stale, "stale_marked": marked}

    # ---------------- 构建前：设计《上下文文件引用清单》核对 ----------------

    async def build_context_check(self, requirement_id: str, design_text: str = "",
                                  codebase_id: str = None, stage_id: str = "",
                                  stage: Optional[Dict[str, Any]] = None,
                                  max_listed: int = 8) -> Dict[str, Any]:
        """把设计声明「构建要加载哪些文件」对**当前磁盘**核一遍，产出非阻断提示块。

        为什么核在 build 运行前、而不是 design 确认门里：设计写下这些路径时它们多半是真的，
        失效发生在**之后**——另一系统的构建合入、重构、人工挪目录。构建运行前拿到的是执行器
        即将面对的真实仓库状态，这时说才有意义；确认门里核一次，等构建时早就不准了。

        为什么**不拦**：清单少一个文件不等于这次改造做不下去（设计可能只是漏写、或那个文件
        本就要新建）。把它做成 409 会让用户为一个提示反复点确认，和引用门禁的收益完全不同。

        核不到（仓库不可用 / 没绑定本地库）→ `checked=False`，与判定侧同一口径：宁可不判。
        """
        if not self.enabled() or self.mode(stage_id, stage) == "off":
            return {"checked": False, "skipped": "disabled", "text": ""}
        listings = extract_context_files(design_text)
        if not listings:
            return {"checked": False, "skipped": "no_context_section", "text": ""}
        bindings = [b for b in (await self._resolve(self._bindings, requirement_id) or [])
                    if (b or {}).get("local_path")]
        if not bindings:
            # 没有任何本地目录可核：这既不是设计的问题也不是模型的问题，不判
            return {"checked": False, "skipped": "no_bindings", "text": ""}

        roots = {str(b.get("id") or ""): str(b.get("local_path") or "").rstrip("/")
                 for b in bindings}
        groups: Dict[str, List[Dict[str, Any]]] = {}
        written: List[Tuple[str, str]] = []     # (as_written, system) —— 保留原写法供措辞
        for raw in listings:
            p = (raw or "").strip().strip("`'\" ").replace("\\", "/")
            if not p:
                continue
            sys_id = ""
            for cid, root in roots.items():
                if root and p.lower().startswith(root.lower() + "/"):
                    sys_id, p = cid, p[len(root) + 1:]      # 绝对路径折成仓库内相对路径
                    break
            if codebase_id and sys_id and sys_id != str(codebase_id):
                continue     # 单系统构建：别的库没有这个文件是正常的，不算失效
            key = sys_id or "*"
            if "/" in p:
                cand = {"token": raw, "path": p, "line": None, "end": None,
                        "symbol": "", "seg": True}
            else:
                cand = {"token": raw, "path": "", "line": None, "end": None,
                        "symbol": p.rsplit(".", 1)[0], "seg": True}
            groups.setdefault(key, []).append(cand)
            written.append((raw, sys_id))

        facts = live_facts((await self.get_state(requirement_id) or {}).get("facts") or [])
        fact_paths = {(str(f.get("system") or ""), str(f.get("path") or "").lower())
                      for f in facts}
        bases = basename_counts([Path(r) for r in roots.values() if r])
        hit: set = set()          # {(system, 仓库内相对路径小写)}
        for key, cands in groups.items():
            scoped = bindings if key == "*" else (_only(bindings, key) or bindings)
            for f in resolve_refs(cands, scoped, max_facts=len(cands) or 1,
                                  src=SRC_RESEARCH):
                hit.add((str(f.get("system") or ""), str(f.get("path") or "").lower()))
        listed = {k for k in hit if k in fact_paths}

        def _hit(sys_id: str, low: str) -> bool:
            """绝对路径折出来的系统已知 → 只认那个系统；相对写法按路径认任一系统。

            只写文件名（`OrderService.java`）时，`resolve_refs` 走的是「同名唯一」的符号口径，
            落回的是完整仓库路径——按整串比会永远核不上，把真文件判成失效（典型误杀）。
            """
            if "/" not in low:
                return any(p.rsplit("/", 1)[-1] == low for _, p in hit)
            return any(p == low and (not sys_id or s == sys_id) for s, p in hit)

        gone, seen_low = [], set()
        for raw, sys_id in written:
            p = (raw or "").replace("\\", "/")
            for cid, root in roots.items():
                if root and p.lower().startswith(root.lower() + "/"):
                    p = p[len(root) + 1:]
                    break
            low = p.lower().lstrip("./")
            if low in seen_low or _hit(sys_id, low):
                continue
            seen_low.add(low)
            gone.append({"path": raw, "system": sys_id,
                         "reason": path_miss_reason(p, bases)})
        res: Dict[str, Any] = {"checked": True, "skipped": "", "total": len(written),
                               "hit": len(hit), "listed": len(listed),
                               "unlisted": len(hit) - len(listed), "gone": gone,
                               "text": ""}
        res["text"] = _context_notice_text(res, max_listed)
        return res

    # ---------------- 投影 ----------------
    async def projection(self, requirement_id: str, codebase_id: str = None,
                         stage_id: str = "", stage: Optional[Dict[str, Any]] = None,
                         repo_budget: Optional[int] = None) -> str:
        """`{code_facts}` 的实际渲染值；off / 无清单 / 无预算 → **空串**。

        与 `render_interaction_ledger` 同律：阶段模式为 off 时必须整节为空，否则
        「界面上关了、提示词还在注入」。
        """
        if not self.enabled() or self.mode(stage_id, stage) == "off":
            return ""
        st = await self.get_state(requirement_id)
        items = live_facts(st.get("facts") or [])
        if not items and not (st.get("new_decls") or st.get("contract_only")):
            return ""
        if codebase_id:
            mine = [f for f in items if (f or {}).get("system") == codebase_id]
            # 单系统运行时：本系统一条事实都没有就不要注入别系统的（跨库路径写进本库
            # 改造点是最典型的串位），但「只有约定、没有代码」的契约仍要如实标出。
            items = mine
        news = list(st.get("new_decls") or []) if self._policy("inject_new", True) else []
        return render_facts_projection(
            items, bindings=await self._resolve(self._bindings, requirement_id) or [],
            budget_chars=self.budget_for(repo_budget), codebase_id=codebase_id,
            new_decls=news, contract_only=st.get("contract_only") or [])

    # ---------------- 引用判定（确认门消费） ----------------

    async def verify_doc_refs(self, requirement_id: str, stage_id: str = "",
                              codebase_id: str = None, content: str = "",
                              stage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """本阶段产出的代码引用三态判定。判据全在 `verify.py`，这里只负责取料与取策略。

        先过**存量豁免**：产出运行时没注入过清单（`FACTS_STAMP_KEY` 缺失）就整体不判——
        那时模型手上没有可抄的真引用，事后拿清单定罪等于让产出为系统缺料背锅，而且会
        把用户推向「删掉标注」而不是「改掉引用」。

        判定本身从不抛错：读不到阶段状态 / 仓库不可核 / 清单为空 → `checked=False`，
        门禁照常放行（宁可不判，不可误杀）。
        """
        if not self.enabled():
            return {"checked": False, "skipped": "disabled"}
        st_state: Dict[str, Any] = {}
        if self.state is not None:
            try:
                st_state = await self.state.get_state(requirement_id, stage_id,
                                                       codebase_id) or {}
            except Exception as e:  # 读不到阶段状态按「未注入」处理：不判比误判安全
                logger.warning(f"[facts] 读取 {stage_id}/{codebase_id or '-'} 阶段状态失败"
                               f"（跳过引用判定）: {e}")
        if not st_state.get(FACTS_STAMP_KEY):
            return {"checked": False, "skipped": "not_injected"}
        facts_state = await self.get_state(requirement_id)
        bindings = await self._resolve(self._bindings, requirement_id) or []
        gran = self.granularity(stage_id, stage)
        res = verify_doc_references(
            content, bindings, facts_state.get("facts") or [],
            granularity=gran, codebase_id=codebase_id,
            min_facts=self._int("min_facts", 1), max_flag=self._int("max_flag", 12))
        if res.get("fabricated"):
            attach_suggestions(res, bindings)
        # 形态与代码块出处（`cites.py`）：与上面的「真伪」判定**互不替代**——
        # 那条管线允许「真文件 + 没行号」，这里专门补这一个缺口。仓库不可读时它只判形态。
        cite = verify_cites(
            content, bindings,
            require_path=bool(self._policy("require_path", True)),
            require_line=bool(self._policy("require_line", True)),
            fences=bool(self._policy("cite_fences", True)),
            fence_slack=self._int("fence_slack", 20),
            max_flag=self._int("max_flag", 12))
        res["cite_checked"] = bool(cite.get("checked"))
        res["cite_skipped"] = cite.get("skipped") or ""
        res["cites"] = cite.get("issues") or []
        res["cite_counts"] = cite.get("counts") or {}
        res["cite_truncated"] = int(cite.get("truncated") or 0)
        # 「形态判据是否生效」要能被门禁读到：`cite_checked=false` 时门禁不得据此拦截。
        res["granularity"] = gran
        res["facts_signature"] = str(facts_state.get("signature") or "")
        res["stage"] = stage_id
        res["codebase_id"] = codebase_id or ""
        if res.get("checked"):
            await self._record_ref_check(requirement_id, stage_id, codebase_id, res)
        return res

    async def _record_ref_check(self, requirement_id: str, stage_id: str,
                                codebase_id: str, res: Dict[str, Any]) -> None:
        """把本次判定的计数按「阶段+系统」覆盖式落进清单槽，供效果度量读。

        为什么落库而不是让 `/api/effect-metrics` 现算：判定要建整仓索引，只读诊断口
        不该为此扫仓库；更要紧的是**度量必须复现产出当时的那一份清单**——清单后来被
        重算过，现算出来的比例就与当时拦下的那份产出无关了。
        写失败只影响一个指标缺样本，绝不影响确认：判定本身已在上面算完。
        """
        counts = res.get("counts") or {}
        snap = {
            "stage": stage_id or "", "codebase_id": codebase_id or "",
            "at": now_iso(), "sig": str(res.get("facts_signature") or ""),
            "verdict": str(res.get("verdict") or ""),
            "total": int(res.get("total") or 0),
            VERDICT_LISTED: int(counts.get(VERDICT_LISTED) or 0),
            VERDICT_TRUE: int(counts.get(VERDICT_TRUE) or 0),
            VERDICT_FABRICATED: int(counts.get(VERDICT_FABRICATED) or 0),
            "suspect": int(counts.get("suspect") or 0),
            "exempt": int(counts.get("exempt") or 0),
            "fact_miss": len(res.get("fact_miss") or []),
            "granularity": str(res.get("granularity") or ""),
        }
        try:
            async with self.lock_for(requirement_id):
                st = await self.get_state(requirement_id) or empty_state()
                st["ref_checks"] = merge_ref_check(st.get("ref_checks") or [], snap)
                await self._save(requirement_id, st)
        except Exception as e:   # 度量留痕失败不反噬判定与放行
            logger.warning(f"[facts] 引用判定计数落库失败（req={requirement_id}, "
                           f"stage={stage_id or '-'}, 非致命）: {e}")

    # ---------------- 人工 pin ----------------

    async def pin(self, requirement_id: str, fact_id: str,
                  note: str = "") -> Dict[str, Any]:
        """把一条事实标成「人工背书」：后续重算不会把它判失效（人工优先于系统推断）。

        只允许 pin **已存在**的条目——pin 一条不存在的事实等于往白名单里塞私货，
        那正是本机制要防的行为。需要补录请改来源产出（重跑 research 会重新核）。
        """
        async with self.lock_for(requirement_id):
            st = await self.get_state(requirement_id) or empty_state()
            hit = next((f for f in st.get("facts") or []
                        if (f or {}).get("id") == str(fact_id)), None)
            if hit is None:
                return {"ok": False, "reason": "unknown_fact", "id": fact_id}
            hit["pinned"] = True
            hit["pin_note"] = (note or "")[:200]
            hit["pinned_at"] = now_iso()
            st["updated_at"] = now_iso()
            await self._save(requirement_id, st)
        return {"ok": True, "fact": hit}

    async def unpin(self, requirement_id: str, fact_id: str) -> Dict[str, Any]:
        async with self.lock_for(requirement_id):
            st = await self.get_state(requirement_id) or empty_state()
            hit = next((f for f in st.get("facts") or []
                        if (f or {}).get("id") == str(fact_id)), None)
            if hit is None:
                return {"ok": False, "reason": "unknown_fact", "id": fact_id}
            hit["pinned"] = False
            hit.pop("pin_note", None)
            st["updated_at"] = now_iso()
            await self._save(requirement_id, st)
        return {"ok": True, "fact": hit}


def _only(bindings: List[Dict[str, Any]], cb_id: str) -> List[Dict[str, Any]]:
    """只看本系统那一库（带路径的引用绝大多数指本库）——避免跨库串位。

    返回空列表表示该 id 没有本地目录，调用方据此回落到全绑定集。
    """
    out = [b for b in (bindings or []) if str((b or {}).get("id") or "") == str(cb_id)]
    return out if out and all(b.get("local_path") for b in out) else []


def _merge_gaps(old: List[Dict[str, Any]], new: List[Dict[str, Any]],
                scope: Optional[List[str]]) -> List[Dict[str, Any]]:
    """对照表快照按「功能点 + 系统」覆盖，其余原样保留。

    快照不带系统字段时（历史数据）只能整份替换——宁可多留一份旧快照，也不要在增量刷新
    时把别系统的对齐关系清掉（清掉会让「上一版引用过、这一版没了」这种信号看不见）。
    """
    if not scope:
        return new
    keep = {str(r.get("feature") or "") for r in (new or []) if r.get("feature")}
    out = [r for r in (old or [])
           if str(r.get("feature") or "") not in keep and r.get("system") not in scope]
    return out + list(new or [])


def _iface_of(entries: List[Dict[str, Any]], entry_id: str) -> str:
    for e in entries or []:
        if (e or {}).get("id") == entry_id:
            return str(e.get("iface") or "")
    return ""


def _norm_rel(p: str) -> str:
    """仓库内相对路径归一（用于 `build_paths` 比对）：只统一分隔符与前缀，不改大小写。"""
    s = str(p or "").strip().strip("`'\" ").replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _changes_by_system(changes: Dict[str, Any], bindings: List[Dict[str, Any]],
                       codebase_id: Optional[str]) -> Dict[str, Dict[str, List[str]]]:
    """`run.build_changes` → `{系统 id: {added, modified, deleted}}`（仓库内相对路径）。

    只认 `per_repo`：多库时顶层 `added/modified` 带 `<仓库名>/` 前缀（前端展示用），
    按名字剥前缀会在「仓库名恰好是某层目录名」时归错系统。`per_repo` 里本来就是
    仓库内相对路径 + 仓库名，归属唯一可靠。仓库名匹配不到任何绑定时**跳过**——
    归不出是哪个系统，就不该往那个系统的清单里写文件。
    """
    by_name: Dict[str, str] = {}
    for b in bindings or []:
        cid = str((b or {}).get("id") or "")
        if not cid:
            continue
        nm = str((b or {}).get("name") or "").strip()
        lp = str((b or {}).get("local_path") or "").rstrip("/")
        for key in (nm, Path(lp).name if lp else ""):
            if key:
                by_name.setdefault(key, cid)
    out: Dict[str, Dict[str, List[str]]] = {}

    def _bucket(cid: str) -> Dict[str, List[str]]:
        return out.setdefault(cid, {"added": [], "modified": [], "deleted": []})

    for pr in (changes or {}).get("per_repo") or []:
        cid = by_name.get(str((pr or {}).get("repo") or "").strip())
        if not cid:
            continue
        d = _bucket(cid)
        for key in ("added", "modified", "deleted"):
            d[key] += [_norm_rel(p) for p in (pr.get(key) or []) if _norm_rel(p)]
    if not out:
        # 手工构造的变更集（无 per_repo，如单库脚本）：按本次运行的系统归属
        cid = str(codebase_id or "") if len(bindings or []) <= 1 else ""
        if cid:
            d = _bucket(cid)
            for key in ("added", "modified", "deleted"):
                d[key] += [_norm_rel(p) for p in ((changes or {}).get(key) or [])
                           if _norm_rel(p)]
    return {c: {k: sorted(set(v)) for k, v in d.items()} for c, d in out.items()
            if any(d.values())}


def _context_notice_text(res: Dict[str, Any], max_listed: int = 8) -> str:
    """核对结果 → 提示块（**只提示、不指挥**：给事实与可执行动作，不替执行器决定改法）。

    全命中时返回空串：注入一段「一切正常」等于每次构建多占几百字符，还稀释了真正有用的告警。
    """
    gone = res.get("gone") or []
    if not res.get("checked") or not gone:
        return ""
    total = int(res.get("total") or 0)
    lines = ["## 设计上下文文件核对（系统，不阻断本次构建）",
             f"设计《上下文文件引用清单》共 {total} 条，其中 **{len(gone)} 条在当前仓库里"
             "核不到**（多为他系统构建合入 / 重构后的路径漂移）："]
    for g in gone[:max(1, max_listed)]:
        lines.append(f"- `{g.get('path')}` —— {g.get('reason') or '路径不存在'}")
    if len(gone) > max_listed:
        lines.append(f"- …另有 {len(gone) - max_listed} 条")
    if int(res.get("unlisted") or 0):
        lines.append(f"另有 {res['unlisted']} 条命中仓库但未进入代码事实清单："
                     "引用它们时按清单外文件处理（先读再改，不要凭设计里的行号）。")
    lines.append("")
    lines.append("处理方式：确需这些文件时先在仓库里核对真实路径；**不要**因为设计里写了它"
                 "就新建一个同名文件——那会盖掉既有实现。若确属新增文件，在《待确认事项》里写明即可。")
    return "\n".join(lines) + "\n"


def _dedup(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按归并键去重，来源合并进 `src`（research + ledger 同时命中要如实记两条来源）。"""
    by_key: Dict[str, Dict[str, Any]] = {}
    for f in facts or []:
        n = normalize_fact(f)
        key = n["key"]
        if key in by_key:
            prev = by_key[key]
            srcs = {s for s in (prev.get("src") or "").split("+") if s}
            srcs.add(n.get("src") or "")
            prev["src"] = "+".join(sorted(s for s in srcs if s))
            for k2 in ("entry_id", "iface"):
                if n.get(k2) and not prev.get(k2):
                    prev[k2] = n[k2]
            if (prev.get("tier") or "") != TIER_CITABLE and n.get("tier") == TIER_CITABLE:
                prev.update({"tier": TIER_CITABLE, "line": n.get("line"),
                             "symbol": n.get("symbol"), "snippet": n.get("snippet")})
            continue
        by_key[key] = n
    srcs = {SRC_BUILD, SRC_GAP}     # 系统自己核到的来源：截断时排在模型引用之前
    ordered = sorted(by_key.values(), key=lambda f: (
        0 if srcs & set(str(f.get("src") or "").split("+")) else 1,
        0 if f.get("tier") == TIER_CITABLE else 1,
        str(f.get("system") or ""), str(f.get("path") or ""), int(f.get("line") or 0)))
    return ordered


__all__ = ["CodeFactsService"]
