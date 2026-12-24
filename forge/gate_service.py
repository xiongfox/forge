"""阶段确认门 / 人工确认 / stale 标记（组合式服务）。

**为什么从 Mixin 里搬出来**：这是全系统「能不能确认」的裁决点，七道门禁挂在这里
（上游待确认 / 本阶段待确认 / 研究格式 / 台账闭环 / 构建后契约回归 / 章节契约 /
验收反思）。它们的公共特征是——**判据必须与别处同源**：

- 台账参与模式只读 `ConfigService.ledger_mode`（提示词注入读同一处）；
- 上游依赖只读 `PipelineService.effective_pipeline` 的 `input_doc_types`
  （禁止回落 catalog 那份「无需求上下文的兜底依赖」）；
- stale 传导只走反向依赖图（`downstream_ids`），不按 order 索引切片。

依赖全部从构造函数注入：`state`（阶段状态存储）、`pipeline`（有效管道）、
`config`（阶段策略）、以及五组「跨关注点」回调（待确认项抽取 / 台账门禁 /
台账条目 / 台账入账 / 研究格式校验）。缺失时按「无该门禁」降级——这是给
裸实例化的测试留的余地，生产路径由编排器全部接上。

一条纪律写在这里：**顺序是先跑完所有门禁、再合入构建副本、再落库**。
先合并再检查等于「没确认却已改真实代码」。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .ledger.regression import compare as compare_contracts
from .stage_config import (CONTRACT_REGRESSION_KEY,
                           DOC_REFERENCE_ACK_KEY, DOC_REFERENCE_KEY,
                           FACTS_MODE_OFF, FACTS_MODE_STRICT, FACTS_STAMP_KEY,
                           HUMAN_CONFIRMED_ITEMS_KEY,
                           LEDGER_MODE_OFF,
                           LEDGER_PROVISIONAL_KEY,
                           LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID, RESEARCH_SECTIONS_KEY,
                           REFLECTION_GATE_KEY, REFLECTION_STALE_KEY,
                           VERDICT_ACK_KEY, VERDICT_GATE_KEY)
from .stage_config import BUILD_CHANGE_KEY
from .stage_purpose import stage_writes_code as _stage_writes_code
from .stage_sections import validate_required_sections
from .stage_verdict import evaluate_verdict
from .stage_store import _sys_suffix

logger = logging.getLogger(__name__)

# 确认门禁 pending 清单里的「本阶段门禁」key（伪阶段），不是上游阶段。
# 台账是需求级共享产物、反思与章节/交互格式都判本阶段产出，把它们统一说成
# 「上一阶段待确认事项」会让用户跑到上游阶段里找一个不存在的待办。
SELF_GATE_KEYS = {
    LEDGER_STAGE_ID: "跨系统交互契约台账",
    LEDGER_PROVISIONAL_KEY: "跨系统交互契约（待定稿）",
    LEDGER_RESEARCH_FORMAT_KEY: "研究产出的跨系统交互清单",
    RESEARCH_SECTIONS_KEY: "章节契约（必备章节）",
    VERDICT_GATE_KEY: "结论值门禁",
    REFLECTION_GATE_KEY: "验收反思",
    CONTRACT_REGRESSION_KEY: "构建后契约回归核验",
    BUILD_CHANGE_KEY: "构建变更一致性",
    DOC_REFERENCE_KEY: "代码引用完整性",
}
# 兼容旧名（多个模块 import 了这个私有常量）
_SELF_GATE_KEYS = SELF_GATE_KEYS


def gate_input_fingerprint(states: Dict[tuple, Dict[str, Any]],
                           config_version: str = None) -> str:
    """门禁输入指纹（sha256 前 32 位）——判断「节点上报结论时的输入」是否仍是当前输入。

    为什么需要：节点跑完上报的门禁结论是「那一刻」的判定。用户点确认前，产出可能被
    人工编辑、反思被重做、台账条目被确认——这些都会让旧结论失效。confirm 双轨消费
    结论时必须校验指纹，过期就回落服务端现算（不能拿旧结论放行）。

    覆盖门禁依赖的全部输入（见 evaluate_confirm_gate）：
    - 每条 state 的产出（draft/confirmed）、status、reflection、reflection_stale、
      changed_files、pending 相关字段；
    - config_version（阶段定义 / 提示词 / 角色 / 供应商元数据任一变化都会变）。
    用 sort_keys 的 canonical JSON，保证节点与服务端对同一份数据算出同一指纹。

    states 形如 `{(stage_id, codebase_id): state}`，与 StageStateStore.list_states 同形。
    """
    h = hashlib.sha256()
    # 排序保证稳定；key 转字符串避免 (str,None) 与 (str,"") 的 json 序列化差异
    keys = sorted(states.keys(), key=lambda k: (str(k[0]), str(k[1]) if len(k) > 1 else ""))
    for key in keys:
        state = states.get(key) or {}
        sid, cb = (key[0], key[1]) if isinstance(key, tuple) and len(key) > 1 else (key, "")
        # 只取门禁相关字段，避免无关元数据（时间戳/署名）导致指纹抖动
        slice_ = {
            "stage": str(sid), "codebase": str(cb or ""),
            "status": state.get("status"),
            "draft": state.get("draft_content"),
            "confirmed": state.get("confirmed_content"),
            "reflection": state.get("reflection"),
            "stale": bool(state.get(REFLECTION_STALE_KEY)),
            "changed_files": state.get("changed_files"),
            # 人工确认痕必须进指纹：模型预勾选（`- [x]` 但未人工确认）的条目在确认后
            # 只追加 human_confirmed_items，draft/confirmed/status 都可能不变——漏了它，
            # 「节点判 pending → 用户确认完 → 旧结论仍被判 fresh」会无限 409（2026-12-22 实测）。
            "human_confirmed": state.get(HUMAN_CONFIRMED_ITEMS_KEY),
            # 注入水位线有没有记上，直接决定引用门禁判不判（存量豁免），必须进指纹
            "facts_stamp": bool(state.get(FACTS_STAMP_KEY)),
        }
        h.update(json.dumps(slice_, sort_keys=True, ensure_ascii=False,
                            default=str).encode("utf-8"))
        h.update(b"\x1e")  # 记录分隔符，避免相邻记录拼接歧义
    h.update(("cfg=" + str(config_version or "")).encode("utf-8"))
    return h.hexdigest()[:32]


def gate_result_fresh(result: Optional[dict],
                      states: Dict[tuple, Dict[str, Any]]) -> bool:
    """节点上报的门禁结论是否仍对当前状态有效（唯一判据，confirm 与 UI 端点共用）。

    有效条件三条：scope=confirm（排除运行前上游门禁）、带 input_fingerprint、
    指纹与当前服务端状态一致。任何异常按「不新鲜」处理（fail-closed：宁可回落服务端现算，
    也不拿可能过期的结论放行）。config_version 取结论里记录的那份，保证与节点同口径。
    """
    if not result or result.get("scope") != "confirm":
        return False
    fp = result.get("input_fingerprint")
    if not fp:
        return False
    try:
        return gate_input_fingerprint(states, result.get("config_version")) == fp
    except Exception as _fp_err:
        # 指纹比对失败按「不匹配」保守处理（会重新判门禁），记一条便于定位。
        logger.debug("[diag] 门禁输入指纹比对失败（按不匹配处理）: %r", _fp_err)
        return False


class UpstreamPendingError(ValueError):
    """确认阶段门禁：存在未确认事项 / 未通过的门禁，阻止确认。

    pending 里混着两类完全不同的阻塞源，文案必须分开说，否则用户会去上游阶段翻半天
    找不到东西（实测：台账条目被改脏后确认 plan，报「上一阶段待确认事项未全部确认：
    跨系统交互契约（interaction_ledger）尚有 1 项待确认」——台账根本不是「上一阶段」，
    它既不挂在任何阶段下，也不需要去上游阶段确认）：

      1) 真·上游阶段（key = 上游 stage_id）：产出中尚有 `- [ ]` 未勾选项即确认本阶段，
         等于把尚未拍板的输入固化进下游。
      2) 本阶段自身的门禁（key = stage_id 本身，或 SELF_GATE_KEYS 里的伪阶段 key）：
         产出格式 / 章节契约 / 台账闭环 / 反思闭环。

    pending: {阶段 id 或门禁 key: {"name": 名称, "items": [...], ...}}
    """

    def __init__(self, pending: Dict[str, Dict[str, Any]],
                 stage_id: Optional[str] = None,
                 stage_label: Optional[str] = None):
        self.pending = pending
        self.stage_id = stage_id
        self.stage_label = stage_label
        upstream_parts: List[str] = []
        self_parts: List[str] = []
        for sid, info in pending.items():
            name = info.get("name") or sid
            items = info.get("items") or []
            if not items and info.get("reason"):
                # 「台账已清空且未重建」这类空条目阻塞：照抄原因，别报「尚有 0 项待确认」
                part = f"{name}（{sid}）：{info.get('reason')}"
            else:
                part = f"{name}（{sid}）尚有 {len(items)} 项待确认"
            if sid == stage_id:
                self_parts.append(f"{name}（本阶段自身待确认事项）尚有 {len(items)} 项待确认")
            elif sid in SELF_GATE_KEYS:
                self_parts.append(part)
            else:
                upstream_parts.append(part)
        tail = "请按提示处理后再次确认本阶段"
        if upstream_parts and self_parts:
            msg = ("阶段确认被拦截——上游：" + "；".join(upstream_parts)
                   + "。本阶段门禁：" + "；".join(self_parts) + "。" + tail)
        elif upstream_parts:
            # 纯上游场景保持原措辞（前端提示 / 既有交互按这句对齐）
            msg = ("上一阶段待确认事项未全部确认：" + "；".join(upstream_parts)
                   + "。请先逐项确认后再确认本阶段")
        elif self_parts:
            label = f"{stage_label}（{stage_id}）" if stage_label else (stage_id or "本阶段")
            msg = f"本阶段{label}门禁未通过：" + "；".join(self_parts) + "。" + tail
        else:
            msg = "阶段确认被拦截。" + tail
        super().__init__(msg)


class GateService:
    """确认门校验、人工确认、下游 / stale 标记。"""

    def __init__(self, state=None, pipeline=None, config=None,
                 extract_pending_items: Optional[Callable] = None,
                 derive_pending_items: Optional[Callable] = None,
                 get_own_pending: Optional[Callable] = None,
                 filter_stale_ledger_items: Optional[Callable] = None,
                 check_ledger_gate: Optional[Callable] = None,
                 check_research_interaction_format: Optional[Callable] = None,
                 get_ledger_entries: Optional[Callable] = None,
                 ledger_bindings: Optional[Callable] = None,
                 sync_ledger_from_research: Optional[Callable] = None,
                 finalize_ledger_if_frozen: Optional[Callable] = None,
                 derive_code_facts: Optional[Callable] = None,
                 absorb_facts_build: Optional[Callable] = None,
                 check_doc_references: Optional[Callable] = None):
        self._state = state
        self._pipeline = pipeline
        self._config = config
        self._extract_pending_items = extract_pending_items
        # 门禁判据（2026-12-01）：只认 human_confirmed_items，文档勾选不算确认。
        # 未注入时回落旧 extract_pending_items（仅 `- [ ]`），行为退化为历史口径。
        self._derive_pending_items = derive_pending_items
        self._get_own_pending = get_own_pending
        self._filter_stale = filter_stale_ledger_items
        self._check_ledger_gate = check_ledger_gate
        self._check_research_format = check_research_interaction_format
        self._get_ledger_entries = get_ledger_entries
        self._ledger_bindings = ledger_bindings
        self._sync_ledger = sync_ledger_from_research
        self._finalize_ledger = finalize_ledger_if_frozen
        # 代码事实清单物化入口（在 CodeFactsService 里，这里只在来源阶段确认后唤起一次）
        self._derive_facts = derive_code_facts
        # 产出正文的代码引用三态判定入口（同样在 CodeFactsService 里）
        self._check_doc_refs = check_doc_references
        # 构建合入后的清单增量同步入口（新增升格 / 删除失效传导）。
        # 存成 `_fn` 后缀：实例属性若与方法 `_absorb_facts_build` 同名会把方法盖掉。
        self._absorb_facts_build_fn = absorb_facts_build

    # ============ 确认门校验 ============
    async def check_gate(self, requirement_id: str, stage_id: str,
                         states: Dict[str, Dict[str, Any]] = None,
                         codebase_id: str = None,
                         pipeline: Dict[str, Any] = None) -> Dict[str, object]:
        """运行前校验：同系统（codebase_id）的上游阶段必须 confirmed。返回 {ok, missing:[...]}。

        多代码库下阶段按系统独立产出，门禁也按系统判定：运行 / 确认「(阶段, 系统)」时，
        只看同一系统上游是否已确认，不会因其它系统的上游未确认而误拦本系统。

        states: 可选，已预取的「聚焦系统」阶段状态（key=stage_id）。批量接口
        一次性取好后透传，避免每个阶段各自再 list_states 一次（N+1 读放大）。
        """
        # 有效管道：被停用 / 不存在的上游「透明通过」——需求不需要调研时，
        # plan 不应因 research 未确认而被永久卡住。
        eff = pipeline or await self._pipeline.effective_pipeline(requirement_id)
        active = eff["stages"]
        # 用有效定义（依赖已按编排顺序推导）而非 catalog 定义做门禁：
        # 改序 / 停用 / 插入自定义阶段后，前置关系自动跟着变。
        # 禁止回落 catalog 的第二份依赖：阶段不在有效管道时透明通过。
        stage = active.get(stage_id)
        if stage is None:
            return {"ok": True, "missing": []}
        missing = []
        if states is None:
            states = await self._state.list_states_for_system(requirement_id, codebase_id)
        for up in stage.get("input_doc_types", []):
            if up not in active:
                continue
            st = states.get(up)
            if not self._state.is_confirmed(st):
                missing.append(up)
        return {"ok": len(missing) == 0, "missing": missing}

    # ============ 人工确认（含「未运行直接确认」） ============
    @staticmethod
    def allows_confirm_without_run(stage: dict) -> bool:
        """该阶段是否允许「未在 forge 内运行也可人工确认」（sdlc.yaml: confirm_without_run）。

        典型场景是 build：代码修改可能通过外部工具（使用者自有的 Claude Code 会话 / IDE）
        完成，从未在 forge 里跑过，但人工确认门不应因此被卡住。
        """
        return bool(stage.get("confirm_without_run"))

    async def get_upstream_pending(self, requirement_id: str, stage_id: str,
                                   codebase_id: str = None,
                                   pipeline: Dict[str, Any] = None) -> Dict[str, Dict[str, Any]]:
        """收集「同系统」上游阶段（input_doc_types）仍未确认的待确认事项。

        多代码库下各系统产出独立，故上游待确认项按系统维度收集：确认「(阶段, 系统)」
        时只看同一系统的上游，不被其它系统的待确认项误拦。

        口径与看板 pending_items 一致：draft_content 优先，否则 confirmed_content
        （上游被人工编辑后回到 draft，其新产生的待确认项同样会拦截下游确认）。
        """
        result: Dict[str, Dict[str, Any]] = {}
        # 一次取全量（key = (stage_id, codebase_id)），避免逐上游 get_state 的 N+1 读
        all_states = await self._state.list_states(requirement_id)
        cb = codebase_id or ""
        # 停用 / 不存在的上游不参与待确认项收集（与 check_gate 透明跳过的口径一致）
        eff = pipeline or await self._pipeline.effective_pipeline(requirement_id)
        active = eff["stages"]
        stage = active.get(stage_id)
        if stage is None:
            return result
        for up in stage.get("input_doc_types", []):
            if up not in active:
                continue
            try:
                up_stage = self._config.get_stage(up)   # 内置 catalog 或自定义阶段缓存
            except KeyError:
                continue
            # 本系统独立记录优先，否则回落「无系统」共享记录（向后兼容升级前数据）。
            # _sys_suffix 兜底：历史文件记录的键可能只有文件名短后缀，与完整 id 对不上。
            st = (all_states.get((up, cb))
                  or (all_states.get((up, _sys_suffix(cb))) if cb else None)
                  or (all_states.get((up, "")) if cb else None)
                  or {})
            content = st.get("draft_content") or st.get("confirmed_content") or ""
            if callable(self._derive_pending_items):
                # 与 get_own_pending 同判据：只认人工确认痕（含模型自勾选 /
                # 自写「已确认事项」的条目），文档勾选状态不作为确认依据。
                items = (self._derive_pending_items(
                    content, st.get("human_confirmed_items")) if content else [])
            else:
                items = (self._extract_pending_items(content)
                         if callable(self._extract_pending_items) else [])
            if items and callable(self._filter_stale):
                # 与 get_own_pending 同口径：指向已删除台账条目的「契约修订：[C-x]」
                # 已无处置对象，不该继续把下游堵住（台账是动态的，清单一并动态）。
                items = await self._filter_stale(requirement_id, items)
            if items:
                result[up] = {"name": up_stage.get("label") or up_stage.get("name", up), "items": items}
        return result

    async def check_reflection_gate(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None) -> Dict[str, Any]:
        """验收反思确认门：确认前检查反思是否过期 / 是否仍有未达标项。

        返回 {ok, blocked_by, items, suggestions, stale}：
        - reflection_stale=true（产出被人工编辑 / 验收标准被定制改动）→ 拦截
          （blocked_by=reflection_stale）；
        - reflection_policy.gate_on_confirm=true 且存在 unmet 项 → 拦截
          （blocked_by=reflection_unmet）；
        - confirm_without_run 阶段（build 外部完成）无 reflection → 不拦截（尊重现状）。
        豁免由 confirm_stage 用 exempt_reason 处理。
        """
        # 阶段定义与策略都取有效管道：自定义阶段的 reflection_policy 不再被
        # 「只读 catalog」静默丢弃成全局默认值。
        stage = await self._pipeline.effective_stage(requirement_id, stage_id)
        policy = self._config.reflection_policy(stage_id, stage=stage)
        state = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
        reflection = state.get("reflection")
        # 1) 反思过期：产出被人工编辑、或验收标准被定制改动后，旧的反思结论已不代表
        #    当前判定 → 拦截并引导 re-reflect
        if state.get(REFLECTION_STALE_KEY):
            return {
                "ok": False, "blocked_by": "reflection_stale", "stale": True,
                "items": [{"text": "产出或验收标准已变更，反思结果过期。请先点「重新反思」，或重新运行本阶段后再确认。"}],
                "suggestions": [],
            }
        # 2) 反思质量：开启 gate_on_confirm 且存在未达标项 → 拦截（带豁免逃生口）
        if policy.get("gate_on_confirm") and reflection:
            unmet = [it for it in (reflection.get("items") or []) if not it.get("met")]
            if unmet:
                return {
                    "ok": False, "blocked_by": "reflection_unmet", "stale": False,
                    "items": [
                        {"criterion": it.get("criterion", ""), "comment": it.get("comment", "")}
                        for it in unmet
                    ],
                    "suggestions": reflection.get("suggestions") or [],
                }
        return {"ok": True}

    # ============ Build 后契约回归核验 ============

    @staticmethod
    def stage_writes_code(stage: Dict[str, Any]) -> bool:
        """该阶段的产出是否**改动代码**（Build 类）。

        只看阶段定义，不看阶段 id：自定义流程里的构建阶段同样要受回归核验约束
        （铁律：编排类判据不得依赖某个具体阶段 id 是否存在）。
        判据唯一实现在 `forge/stage_purpose.py::stage_writes_code`（显式 writes_code
        优先，其次 kind == claude_code 兜底），这里只做转发，不再另写一份。
        """
        return _stage_writes_code(stage)

    async def check_contract_regression(self, requirement_id: str,
                                        codebase_id: str = None) -> Dict[str, Any]:
        """把台账「确认时快照」与**当前代码事实**重算一遍，返回回归报告。

        只算不判：拦不拦由调用方（确认门 / API）决定。指定 codebase_id 时只看涉及该系统的
        条目——A 系统的构建不该被 B 系统的契约状态拦住。
        """
        if not self._config.ledger_enabled():
            return {"ok": True, "checked": 0, "counts": {}, "blocking": [], "warnings": [],
                    "implemented": [], "summary": "台账未启用", "reason": "",
                    "bindings_unreliable": []}
        if not (callable(self._get_ledger_entries) and callable(self._ledger_bindings)):
            return {"ok": True, "checked": 0, "counts": {}, "blocking": [], "warnings": [],
                    "implemented": [], "summary": "台账接口未接入", "reason": "",
                    "bindings_unreliable": []}
        try:
            entries = await self._get_ledger_entries(requirement_id)
            bindings = await self._ledger_bindings(requirement_id)
        except Exception as e:  # 台账读不到不阻断确认：没有事实就不能定罪
            logger.warning(f"读取台账失败，跳过契约回归核验: {e}")
            return {"ok": True, "checked": 0, "counts": {}, "blocking": [], "warnings": [],
                    "implemented": [], "summary": f"台账不可读（{e}）", "reason": "",
                    "bindings_unreliable": []}
        if codebase_id:
            entries = [e for e in entries
                       if codebase_id in (e.get("systems") or [])]
            bindings = [b for b in bindings if (b.get("id") or "") == codebase_id] or bindings
        # 构建隔离：若这次构建在 worktree 副本里跑，核验必须读**副本**——那才是构建后的代码。
        # 原检出在这条路径下可能一行未动（等确认后才合入），拿它核验会得到「构建前」的结论。
        try:
            from .build_sandbox import sandbox_path
            bindings = [
                {**b, "local_path": sandbox_path(requirement_id, b.get("id") or "")}
                if sandbox_path(requirement_id, b.get("id") or "") else b
                for b in bindings
            ]
        except Exception as e:
            logger.warning(f"读取构建副本路径失败（按原检出核验）: {e}")
        report = compare_contracts(entries, bindings)
        report["requirement_id"] = requirement_id
        report["codebase_id"] = codebase_id
        return report

    # ============ 结论值门禁（读结论 / 通过率的“值”） ============
    @staticmethod
    def _verdict_gate(stage: Dict[str, Any],
                      content: str,
                      test_check: Optional[Dict[str, Any]] = None) -> tuple:
        """算结论值门禁：`(pending 条目 or None, 判定明细)`。

        抽成静态纯函数：服务端两条路径（现算 / 消费节点结论）都要用，且不该各写一遍
        「什么叫不合格」——判据唯一源是 `stage_verdict.evaluate_verdict`。

        `test_check`：本阶段的客观测试记录（`stage_state.test_check`）。有它时门禁读
        「证据的値」而不是只读报告自述（建议 2）：真实通过记录可免于被「未执行」误拦，
        报告通过率与记录冲突（记录失败却写达标）直接拦。`skipped` / `inconclusive`
        不算证据，不参与校正。
        """
        info = evaluate_verdict(stage, content, test_check=test_check)
        if not info.get("blocking"):
            return None, info
        return ({
            "name": "结论值门禁",
            "items": [{"text": t} for t in info.get("items") or []],
            "codes": info.get("codes") or [],
            "conclusion": info.get("conclusion"),
            "pass_rate": info.get("pass_rate"),
            "min_pass_rate": info.get("min_pass_rate"),
            "evidence": info.get("evidence"),
            # 非阻塞告警随阻塞条目一起透传：409 时「拦下的原因」与「顺带发现的
            # 问题」要一起可见（如 pass_rate_low 阻塞 + unverified_claim 告警并存）
            "warnings": info.get("warnings") or [],
        }, info)

    # ============ 代码引用完整性门禁（strict 阶段判臆造） ============
    async def _refs_gate(self, requirement_id: str, stage_id: str,
                         stage: Dict[str, Any],
                         codebase_id: str = None) -> Optional[Dict[str, Any]]:
        """正文引用判定，返回 pending 条目或 `None`（不判）。**永不抛**。

        两档判据，互不替代（`code_cite_mode` 是唯一强度开关）：
          - **假**（`fabricated`）：文件 / 类 / 行号根本不存在——`facts_mode=strict` 时恒拦；
            其它阶段在 `cite_mode=enforce` 时同样拦（用户 2026-12-06 口径：全流程严格）。
          - **形态不全**（`cites`，见 `facts/cites.py`）：只给类名 / 缺行号 / 代码块无出处
            或贴错位置——只在 `cite_mode=enforce` 时拦，`observe` 只落度量。
        四道「不判」闸门（顺序即代价从低到高，少一道都会误杀）：
          1) 全局 `code_facts.gate=false`；
          2) 引用完整性策略为 `off` 且本阶段不是 strict（只注入，不判）；
          3) 本次产出**没有注入水位线**——它写作时手里没有可抄的真引用，事后判假等于追责；
          4) 仓库读不到 / 清单为空 / 正文为空 → `checked=false`（口径见 facts/verify.py）。
        """
        if not callable(self._check_doc_refs):
            return None
        try:
            if not self._config.facts_strict_enabled():
                return None
            facts_mode = self._config.facts_mode(stage_id, stage=stage)
            cite_mode = str(self._config.code_cite_mode(stage_id, stage=stage) or "enforce")
            if cite_mode == "off" and facts_mode != FACTS_MODE_STRICT:
                return None
            state = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
            content = state.get("draft_content") or state.get("confirmed_content") or ""
            if not content or not state.get(FACTS_STAMP_KEY):
                return None
            res = await self._check_doc_refs(requirement_id, stage_id=stage_id,
                                             codebase_id=codebase_id, content=content,
                                             stage=stage) or {}
        except Exception as e:   # 判定链路故障不拦确认：门禁不能比产出更难用
            logger.warning("代码引用判定失败（不拦确认）: %s", e)
            return None
        fabricated = res.get("fabricated") or []
        cites = (res.get("cites") or []) if res.get("cite_checked") else []
        # 拦截强度只看这一条：strict 阶段恒拦「假」；enforce 时任何阶段都拦「假 + 形态不全」
        if facts_mode != FACTS_MODE_STRICT and cite_mode != "enforce":
            fabricated = []
        if cite_mode != "enforce":
            cites = []
        # 两个 checked 必须各管各的：清单为空（`checked=False`）只说明「真伪不可判」，
        # 形态判据不依赖清单，不能跟着一起失效——否则第一步打开开关的正是没料的需求。
        fabricated = fabricated if res.get("checked") else []
        # 跨层去重：文件不存在时，真伪层（verify.py 的 path_miss_reason）与形态层
        # （cites.py ①-b 的 file_missing）会对**同一个 token** 各判一次——两层互不替代
        # 是判据层面的约定，但展示 / 409 反馈只该有一条，否则「N 条」里一半是回声。
        # 保留真伪层那条：它带 path_miss_reason 的区分措辞（省略号歧义等），
        # 且 `attach_suggestions` 已补过真实替代。
        fab_tokens = {str(r.get("token") or "") for r in fabricated}
        cites = [c for c in cites
                 if not (str(c.get("kind") or "") == "file_missing"
                         and str(c.get("token") or "") in fab_tokens)]
        if not (fabricated or cites):
            return None
        items = [{"text": f"{r.get('token') or ''}：{r.get('reason') or ''}"} for r in fabricated]
        items += [{"text": f"{c.get('token') or ''}：{c.get('reason') or ''}"
                           f"{('（应为 ' + str(c.get('suggest')) + '）') if c.get('suggest') else ''}"}
                  for c in cites]
        return {
            "name": "代码引用完整性",
            "items": items,
            # 结构化明细：api/confirm.py 透传成 409 的 `refs`，反馈块据此回指正文
            "refs": fabricated,
            "cites": cites,
            "fact_miss": res.get("fact_miss") or [],
            "suspect": res.get("suspect") or [],
            "counts": res.get("counts") or {},
            "cite_counts": res.get("cite_counts") or {},
            "coverage": res.get("coverage"),
            "truncated": res.get("truncated") or 0,
            "cite_truncated": res.get("cite_truncated") or 0,
            "granularity": res.get("granularity") or "",
            "cite_mode": cite_mode,
        }

    # ============ 阶段执行主入口 ============

    async def evaluate_confirm_gate(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None, *,
                                    by: str = None, exempt_reason: str = None,
                                    accept_regression: bool = False,
                                    accept_regression_reason: str = None,
                                    accept_verdict: bool = False,
                                    accept_verdict_reason: str = None,
                                    accept_refs: bool = False,
                                    accept_refs_reason: str = None,
                                    pending_override: Optional[dict] = None) -> Dict[str, Any]:
        """计算确认门判据（纯判据 + 豁免，不含任何写操作）。

        这是 confirm_stage 的判据内核，也是执行节点上报门禁结论的唯一入口：
        节点调用时不传豁免参数，得到原始门禁；服务端 confirm 传用户豁免参数。
        抛出 UpstreamPendingError / ValueError 的语义与 confirm_stage 历史行为完全一致
        （顺序不变、短路不变），保证 15 个门禁测试零漂移。
        返回 {"stage", "state", "pending", "exemptions", "regression_ack", "verdict",
        "verdict_ack", "refs_ack"}。

        `pending_override`：双轨判据——confirm 端点拿到节点上报的有效门禁结论时，
        传入其 pending 还原，跳过服务端判据计算（只读结论）；为 None 时走原判据。
        豁免处理与写操作仍在服务端，不受此参数影响。
        """
        # 有效管道预热：把该需求的自定义阶段注册进实例缓存，使后续同步的
        # get_stage(stage_id) / 章节契约 / 反思策略都能读到自定义定义；
        # 同时拦截「确认一个已停用阶段」这种状态倒挂。
        eff = await self._pipeline.effective_pipeline(requirement_id)
        if stage_id not in eff["stages"]:
            raise ValueError(
                f"阶段 {stage_id} 不在当前需求的有效管道中（已停用或不存在），无法确认。")
        # 用有效定义：章节契约 / 反思策略等沿用原有字段，上游依赖取「按编排顺序」推导结果
        stage = eff["stages"][stage_id]
        # 结论值判定的结论（供调用方展示「有条件通过」这类不阻塞的告警）。
        # 双轨路径（消费节点上报结论）下服务端不重算，保持 None——节点结论里已带 blockers。
        verdict_info: Dict[str, Any] = {"applicable": False}
        # 确认门：上游 + 本阶段自身的待确认事项未全部确认 → 拦截（结构化清单由调用方转为 409）
        # 双轨判据：有节点上报的有效结论时用其 pending，跳过服务端判据计算；
        # 无结论/指纹失配时 pending_override=None，走原判据（单机不回归）。
        if pending_override is None:
            pending = await self.get_upstream_pending(requirement_id, stage_id, codebase_id,
                                                      pipeline=eff)
            own_pending = (await self._get_own_pending(requirement_id, stage_id, codebase_id)
                           if callable(self._get_own_pending) else [])
            if own_pending:
                pending[stage_id] = {"name": stage.get("label") or stage.get("name", stage_id), "items": own_pending}
            # research 产出格式门禁（把验收标准变成可执行检查）：绑定多代码库时，research 必须
            # 交付「跨代码库数据交互」专章 + `接口/事件 | 对端系统 | 契约要点` 表格。否则台账拿不到
            # 素材、下游 Plan/Design 无契约可对齐，而阶段却照样能确认——验收条款等于纸面文字。
            # 只在多库 + 台账启用 + 开关开启时生效，单库需求零感知。
            if stage_id == self._config.ledger_source_stage() and callable(self._check_research_format):
                fmt = await self._check_research_format(requirement_id, codebase_id)
                if not fmt.get("ok"):
                    pending[LEDGER_RESEARCH_FORMAT_KEY] = {
                        "name": "研究产出的跨代码库交互清单",
                        "items": [{"text": s} for s in (fmt.get("issues") or [])],
                        "issues": fmt.get("issues") or [],
                    }
            # 跨系统交互契约台账门禁：消费阶段在本系统尚有未闭环契约条目时，不允许确认——
            # 确认即把基于未拍板契约的产出固化进下游。与运行门禁（run_stage）同款开关。
            if callable(self._check_ledger_gate):
                ledger_gate = await self._check_ledger_gate(requirement_id, stage_id, codebase_id)
            else:
                ledger_gate = {"ok": True}
            if not ledger_gate["ok"]:
                # 时序闸门优先报：台账还没定稿（有人没调研完）时，「逐条确认」是伪动作——
                # 此刻条目只有单侧依据，用户无从判断真假。两条阻塞分开登记，主因由
                # api/confirm.py 的优先级挑选（provisional 在前）。
                if ledger_gate.get("provisional"):
                    pend = ledger_gate.get("pending_systems") or []
                    pending[LEDGER_PROVISIONAL_KEY] = {
                        "name": "跨系统交互契约（待定稿）",
                        "items": [{"text": f"系统「{s.get('name') or s.get('id')}」尚未完成"
                                           f"{ledger_gate.get('source_stage') or 'research'}调研："
                                           f"契约只有单侧依据，仍需该系统的代码事实核对"}
                                  for s in pend],
                        "systems": pend,
                        "reason": ledger_gate.get("reason") or "",
                    }
                if ledger_gate.get("items") or ledger_gate.get("cleared"):
                    pending[LEDGER_STAGE_ID] = {
                        "name": "跨系统交互契约", "items": ledger_gate["items"],
                        # 结构化条目清单：服务端据此返回 {blocked_by:"interaction_ledger", entries:[...]}
                        "entries": ledger_gate.get("entries") or [],
                        # 台账已被清空且未重建：条目为空但门禁仍要拦，前端按 reason 提示「先重建」
                        "cleared": ledger_gate.get("cleared") or False,
                        "reason": ledger_gate.get("reason") or "",
                    }
            # Build 后契约回归核验：会改码的阶段确认前，把台账「确认时快照」与当前代码事实
            # 重算一遍。台账门禁管的是「条目还没闭环」，这里管的是「已闭环的承诺被实现弄丢了」——
            # 后者只有改码之后才可能发生，所以必须挂在改码阶段的确认口上，而不是台账面板里。
            # 只拦「承诺失效」（确认时核到、现在核不到）；分支不一致 / 库不可查只作提示，
            # 不能拿另一条分支的事实给契约定罪。
            if self.stage_writes_code(stage):
                reg = await self.check_contract_regression(requirement_id, codebase_id)
                if reg.get("checked") and not reg.get("ok"):
                    pending[CONTRACT_REGRESSION_KEY] = {
                        "name": "构建后契约回归核验",
                        "items": [{"text": f"{i.get('id') or ''} {i.get('iface') or ''}：{i.get('note')}"}
                                  for i in (reg.get("blocking") or [])],
                        "entries": reg.get("blocking") or [],
                        "warnings": reg.get("warnings") or [],
                        "reason": reg.get("reason") or "",
                        "summary": reg.get("summary") or "",
                    }
            # 本阶段产出正文：章节契约与结论值门禁共用同一份（一次读、两处判，
            # 避免同一份草稿读两遍在并发编辑下拿到不同版本）。
            sec_state = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
            sec_content = sec_state.get("draft_content") or sec_state.get("confirmed_content") or ""
            # 章节契约（section contract，确定性结构校验）：本阶段在 sdlc.yaml 声明了
            # required_sections 时，确认前校验必备章节是否齐备（标题命中 / 表格形态 /
            # 关键判定词）。缺章即拦截，给出「缺哪章、怎么补」的精确 guidance——与
            # research_interaction_format 门禁并列、互不替代（后者查得更深：方向/证据）。
            if stage.get("required_sections"):
                sec_results = validate_required_sections(stage, sec_content)
                failed = [r for r in sec_results if not r["ok"]]
                if failed:
                    pending[RESEARCH_SECTIONS_KEY] = {
                        "name": "章节契约（必备章节）",
                        "items": [{"text": r["guidance"]} for r in failed],
                        # kind：missing=纯缺章（可自动补写）/ malformed=有标题但形态不符（转人工）
                        "entries": [{"section_id": r["id"], "guidance": r["guidance"], "kind": r.get("kind")}
                                    for r in failed],
                    }
            # 结论值门禁：章节契约只校形态——它的 must_contain 里含「不通过」，
            # 所以一份写着「综合评审结论：不通过」的报告照样能过结构校验，再被人点一下
            # 确认，下游就拿着「已通过的评审」开工。这里读**结论值**与**通过率**：
            # 判据唯一源 stage_verdict.evaluate_verdict，策略来自阶段定义 verdict_policy
            # （不按阶段 id 硬编码，自定义阶段声明同样生效）。
            verdict_block, verdict_info = self._verdict_gate(
                stage, sec_content, test_check=sec_state.get("test_check"))
            if verdict_block:
                pending[VERDICT_GATE_KEY] = verdict_block
            # 反思闭环确认门：反思过期 / 反思质量未达标（unmet>0）时拦截确认，带豁免逃生口。
            # 与 interaction/section 门禁并列、互不替代；豁免只解「反思域」这一条。
            refl_gate = await self.check_reflection_gate(requirement_id, stage_id, codebase_id)
            if not refl_gate["ok"]:
                pending[REFLECTION_GATE_KEY] = {
                    "name": "验收反思",
                    "blocked_by": refl_gate["blocked_by"],
                    "stale": refl_gate.get("stale", False),
                    "items": refl_gate.get("items") or [],
                    "suggestions": refl_gate.get("suggestions") or [],
                }
        else:
            pending = dict(pending_override)
            # 双轨判据的**唯一例外**：结论值门禁由服务端自算，不吃节点上报的结论。
            # 理由：它只是对已有正文做一次正则判定（零外部 IO），而节点的 sdlc.yaml 可能是
            # 旧版本（没有 verdict_policy）——那样节点算出的 passed=true 会静默绕过本门禁，
            # 恰好是最该拦的那类「模型自评通过」。重算幂等：节点报过就覆盖成同一结果。
            try:
                st_now = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
                content_now = (st_now.get("draft_content")
                               or st_now.get("confirmed_content") or "")
                verdict_block, verdict_info = self._verdict_gate(
                    stage, content_now, test_check=st_now.get("test_check"))
                if verdict_block:
                    pending[VERDICT_GATE_KEY] = verdict_block
            except Exception as e:  # 读不到正文不该让确认卡住：交给章节 / 反思门禁兜底
                logger.warning("结论值门禁重算失败（按节点结论继续）: %s", e)
        # 代码引用完整性：**服务端恒自算**，与结论值门禁同律（不吃节点上报）。节点的
        # sdlc.yaml 可能是没有 code_facts 策略的旧版本，那它报的「无阻塞」会静默绕过本门禁，
        # 而臆造引用正是最该由服务端定罪的「模型自述读过代码」。判定幂等，重算结果一致。
        refs_block = await self._refs_gate(requirement_id, stage_id, stage, codebase_id)
        if refs_block:
            pending[DOC_REFERENCE_KEY] = refs_block
        # 豁免逃生口：携带非空 exempt_reason 且仅「反思域」阻塞时，放行并留痕带责确认；
        # 若仍有其它阻塞（上游待确认 / 台账 / 章节），豁免不生效，照常 409。
        # 是否真的用了豁免，唯一判据是 `exemptions is not None`（下方落库处同此口径）。
        exemptions = None
        exempt_val = (exempt_reason or "").strip()
        if exempt_val and REFLECTION_GATE_KEY in pending:
            refl_block = pending[REFLECTION_GATE_KEY]
            other_blocks = {k: v for k, v in pending.items() if k != REFLECTION_GATE_KEY}
            if not other_blocks:
                pending.pop(REFLECTION_GATE_KEY, None)
                exemptions = {
                    "reason": exempt_val,
                    "unmet_snapshot": [
                        {"criterion": it.get("criterion"), "comment": it.get("comment")}
                        for it in (refl_block.get("items") or [])
                    ],
                    "by": by or "human",
                    "at": datetime.now().isoformat(),
                }
        # 回归核验的带责放行：**只**解这一条，其余阻塞仍照常拦（与反思豁免同构）。
        # 留痕写进阶段状态，事后能回答「谁在什么理由下接受了承诺失效」。
        regression_ack = None
        if accept_regression and CONTRACT_REGRESSION_KEY in pending:
            reg_block = pending[CONTRACT_REGRESSION_KEY]
            other_blocks = {k: v for k, v in pending.items() if k != CONTRACT_REGRESSION_KEY}
            if not other_blocks:
                pending.pop(CONTRACT_REGRESSION_KEY, None)
                regression_ack = {
                    "reason": (accept_regression_reason or "").strip(),
                    "by": by or "human",
                    "at": datetime.now().isoformat(),
                    "entries": [{k: i.get(k) for k in ("id", "iface", "note")}
                                for i in (reg_block.get("entries") or [])],
                }
        # 结论值门禁的带责放行：**只**解这一条（评审判「不通过」/ 通过率不达标但仍要确认），
        # 其余阻塞照常拦（与反思豁免 / 回归放行同构：`other_blocks` 为空才生效）。
        # 留痕写进阶段状态，事后能回答「谁接受了一份不合格的评审」。
        verdict_ack = None
        if accept_verdict and VERDICT_GATE_KEY in pending:
            v_block = pending[VERDICT_GATE_KEY]
            other_blocks = {k: v for k, v in pending.items() if k != VERDICT_GATE_KEY}
            if not other_blocks:
                pending.pop(VERDICT_GATE_KEY, None)
                verdict_ack = {
                    "reason": (accept_verdict_reason or "").strip(),
                    "by": by or "human",
                    "at": datetime.now().isoformat(),
                    "conclusion": v_block.get("conclusion"),
                    "pass_rate": v_block.get("pass_rate"),
                    "min_pass_rate": v_block.get("min_pass_rate"),
                    "codes": v_block.get("codes") or [],
                    "items": [i.get("text") for i in (v_block.get("items") or [])],
                }
        # 引用完整性的带责放行：**只**解这一条（其余阻塞照常拦，与前三个放行口同构）。
        # 判假是确定性事实（仓库里没有这个名字），所以留痕必须记**当时判到了什么**——
        # 事后翻状态能看到「谁在知道有 N 条臆造引用的前提下仍然确认」。
        refs_ack = None
        if accept_refs and DOC_REFERENCE_KEY in pending:
            r_block = pending[DOC_REFERENCE_KEY]
            other_blocks = {k: v for k, v in pending.items() if k != DOC_REFERENCE_KEY}
            if not other_blocks:
                pending.pop(DOC_REFERENCE_KEY, None)
                refs_ack = {
                    "reason": (accept_refs_reason or "").strip(),
                    "by": by or "human",
                    "at": datetime.now().isoformat(),
                    "counts": r_block.get("counts") or {},
                    "coverage": r_block.get("coverage"),
                    "refs": [{k: i.get(k) for k in ("token", "path", "line", "symbol", "reason")}
                             for i in (r_block.get("refs") or [])],
                    # 形态不全（cites）在 enforce 下同样会拦，放行留痕必须一并记录——
                    # 否则审计显示 0 条，事后无法回答「谁在知道有 N 条缺行号 / 贴错
                    # 位置的前提下确认了」（留痕完整性，红线 17 精神）。
                    "cites": [{k: i.get(k) for k in ("kind", "token", "path", "line", "block", "reason")}
                              for i in (r_block.get("cites") or [])],
                    "cite_counts": r_block.get("cite_counts") or {},
                }
        if pending:
            raise UpstreamPendingError(
                pending, stage_id=stage_id,
                stage_label=stage.get("label") or stage.get("name"))
        # 上游阶段状态门禁（写码阶段通用，与前端 buildUpstreamGate 同款）：
        # 写码阶段的确认 / 重新确认 / 外部直接确认，一律要求上游（设计阶段）已确认
        # ——构建产出以设计定稿为前提。confirm_without_run 的外部完成路径同样不豁免。
        # 判据用 stage_writes_code(stage)（与上方 / 下方各处同口径）：自定义写码阶段
        # 声明了 input_doc_types 就同样受约束，不按内置 stage_id 硬编码（红线 17）。
        if self.stage_writes_code(stage):
            states = await self._state.list_states_for_system(requirement_id, codebase_id)
            # 与 check_gate 同口径：停用的上游透明跳过，否则「需求不需要设计」时
            # 构建永远无法确认。
            active = (await self._pipeline.effective_pipeline(requirement_id))["stages"]
            unconfirmed = [
                up for up in stage.get("input_doc_types", [])
                if up in active and not self._state.is_confirmed(states.get(up))
            ]
            if unconfirmed:
                names = "、".join(
                    (active.get(up) or {}).get("label") or (active.get(up) or {}).get("name", up)
                    for up in unconfirmed
                )
                raise ValueError(
                    f"上游阶段尚未确认：{names}。请先在对应阶段卡片点「确认」"
                    "（设计阶段确定或重新确定）后，再确认构建阶段。"
                )
        # 按 (需求, 阶段, 系统) 主键定位本系统的产出（多系统各自独立确认）
        state = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
        # 构建变更一致性门禁：执行器声称完成、但 git 工作区检测到零变更（checked=true
        # 且 added/modified/deleted 全空）→ 「声称已完成」与「磁盘真实状态」矛盾。
        # 这是确定性事实（git status --porcelain），不是「带责可放行」的判断，故不可豁免：
        # 零变更就是零变更，唯一出路是重跑构建。checked=false（git 检测失败/跳过，如非
        # git 仓库）不拦截——前端本就回落为展示构建文档，不存在「假成功」信号。
        if self.stage_writes_code(stage):
            changed = state.get("changed_files")
            if isinstance(changed, dict) and changed.get("checked") \
                    and not (changed.get("added") or changed.get("modified") or changed.get("deleted")):
                raise UpstreamPendingError(
                    {BUILD_CHANGE_KEY: {
                        "name": "构建变更一致性",
                        "items": [{"text":
                            "构建阶段声称已完成，但 git 工作区未检测到任何代码变更"
                            "（新增/修改/删除均为 0）。可能原因：执行器未真正改码、改到了未绑定的目录、"
                            "或改动未落盘。请重跑构建阶段，确认代码实际产生变更后再确认。"}],
                        "reason": "zero_change",
                    }},
                    stage_id=stage_id,
                    stage_label=stage.get("label") or stage.get("name"))

        return {"stage": stage, "state": state, "pending": pending,
                "exemptions": exemptions, "regression_ack": regression_ack,
                # 结论值判定的结果（含「有条件通过」这类不阻塞的告警）：
                # 门禁通过时调用方据此展示提示，不必重算一遍。
                "verdict": verdict_info, "verdict_ack": verdict_ack,
                "refs_ack": refs_ack}

    async def confirm_stage(self, requirement_id: str, stage_id: str, by: str = None,
                            allow_without_run: bool = False,
                            codebase_id: str = None,
                            exempt_reason: str = None,
                            accept_regression: bool = False,
                            accept_regression_reason: str = None,
                            pending_override: Optional[dict] = None,
                            accept_verdict: bool = False,
                            accept_verdict_reason: str = None,
                            accept_refs: bool = False,
                            accept_refs_reason: str = None) -> Dict[str, Any]:
        """人工确认某阶段：draft 固化为 confirmed，解锁下游。

        确认门（前置）：
        1) 上一阶段（全部上游 input_doc_types）的待确认事项必须已全部确认；
        2) **本阶段自身**的待确认事项也必须已全部确认（目前仅 review：评审范围 4 要素
           + 产出中的待确认项）。
        任一不满足即抛 UpstreamPendingError——结构化清单由调用方转为 409。

        常规路径（有 draft_content）：委托 state.confirm 固化。
        未运行路径（无 draft_content）：仅当 allow_without_run=True 且该阶段在 sdlc.yaml
        配置了 confirm_without_run 时放行——使用者可能已通过外部工具完成本阶段工作。
        """
        gate = await self.evaluate_confirm_gate(
            requirement_id, stage_id, codebase_id, by=by,
            exempt_reason=exempt_reason, accept_regression=accept_regression,
            accept_regression_reason=accept_regression_reason,
            accept_verdict=accept_verdict,
            accept_verdict_reason=accept_verdict_reason,
            accept_refs=accept_refs,
            accept_refs_reason=accept_refs_reason,
            pending_override=pending_override)
        stage = gate["stage"]
        state = gate["state"]
        exemptions = gate["exemptions"]
        regression_ack = gate["regression_ack"]
        verdict_ack = gate.get("verdict_ack")
        refs_ack = gate.get("refs_ack")
        verdict_info = gate.get("verdict") or {}
        # 构建隔离副本落回原分支：放在**所有门禁都已放行之后**——先合并再检查等于
        # 「没确认却已改真实代码」。合并不了（原分支前进 / 有本地改动）时不强行 merge，
        # 副本保留并如实报路径，由人处理。
        # 先判「这次确认确实会成功」再合入：没有 draft 又不允许外部确认的阶段若先合入再抛错，
        # 用户会看到「确认失败但代码已经变了」——那是最难解释的状态。
        sandbox_applied = None
        will_confirm = bool(state.get("draft_content")) or (
            allow_without_run and self.allows_confirm_without_run(stage))
        if will_confirm and self.stage_writes_code(stage):
            try:
                from .build_sandbox import apply as apply_sandboxes, commit_message as build_commit_message
                req_name = None
                if hasattr(self._state, "get_requirement"):
                    try:
                        req = await self._state.get_requirement(requirement_id)
                        req_name = (req or {}).get("name")
                    except Exception as e:
                        logger.warning("读取需求名以生成构建 commit 信息失败（回退默认标题）: %s", e)
                sandbox_applied = await asyncio.to_thread(
                    apply_sandboxes, requirement_id, codebase_id,
                    build_commit_message(
                        requirement_id, req_name,
                        trigger="确认构建合入",
                        stage_label=stage.get("label") or stage_id))
            except Exception as e:
                raise ValueError(
                    f"构建副本合入失败：{e}。改动仍在隔离副本中，未影响原检出；"
                    "可处理完冲突后重试确认，或在构建沙箱接口手动清理。")
            sandbox_reason = (sandbox_applied or {}).get("reason")
            if sandbox_reason == "ff_failed":
                raise ValueError(
                    "构建副本无法合入绑定分支：" + (sandbox_applied.get("message") or "")
                    + "。请先把原仓库切回构建时的分支并保持无本地改动，再重试确认"
                    "（改动仍在隔离副本中，原检出未被修改）。")
            if sandbox_reason == "error":
                # 副本状态读不到（rev-list / status 失败）绝不当作「无改动」继续确认：
                # 那会静默跳过合入，让改动永远留在副本里。如实报错，副本原样保留。
                raise ValueError(
                    "构建副本状态异常，无法安全合入：" + (sandbox_applied.get("message") or "")
                    + "。副本已保留，请检查后重试或手动清理。")
            # 副本已合入原检出：原仓库的文件清单变了 → 证据索引必须失效。
            # 否则「确认构建 → 立刻跑评审 / 台账核验」会把刚合入的文件判成不存在。
            try:
                from .ledger.evidence import invalidate_bindings
                invalidate_bindings(None)
            except Exception as e:  # 清缓存失败不影响确认本身
                logger.warning("证据索引失效失败（不影响确认）: %s", e)
            # 索引已失效，才能拿真实文件去核对：把本次合入的文件升格进代码事实清单，
            # 并把「清单里因此失效的条目」所属系统标脏（新增文件不标脏，只补进清单）。
            await self._absorb_facts_build(requirement_id, codebase_id, state)
        if state.get("draft_content"):
            res = await self._state.confirm(requirement_id, stage_id, by, codebase_id=codebase_id,
                                            confirm_exemptions=exemptions)
            # 回归核验 / 结论值 / 代码引用三处带责放行 + 构建合入结果留痕：确认已落库，
            # 这里补写审计字段（重新读取再持久化，避免用确认前的旧快照覆盖 status=confirmed）。
            if regression_ack or sandbox_applied or verdict_ack or refs_ack:
                st_after = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
                if regression_ack:
                    st_after["contract_regression_ack"] = regression_ack
                if verdict_ack:
                    st_after[VERDICT_ACK_KEY] = verdict_ack
                if refs_ack:
                    st_after[DOC_REFERENCE_ACK_KEY] = refs_ack
                if sandbox_applied:
                    st_after["build_sandbox"] = {
                        "applied": bool(sandbox_applied.get("applied")),
                        "reason": sandbox_applied.get("reason") or "",
                        "details": sandbox_applied.get("details") or [],
                    }
                await self._state._persist(requirement_id, stage_id, st_after, codebase_id)
            # 定稿：本系统已确认内容变更 → 本系统下游应基于最新产出重审（防过期）
            await self.mark_downstream_stale(requirement_id, stage_id, codebase_id)
            await self._ingest_ledger_if_source(requirement_id, stage_id, codebase_id)
            await self._refresh_facts_if_source(requirement_id, stage_id, codebase_id)
            # 「有条件通过」不拦确认，但必须让调用方看得见——否则它就是一句被忽略的话。
            # 同理 `unverified_claim` 这类不阻塞告警：确认后也要回到界面，不能静默吞掉。
            if isinstance(res, dict) and (verdict_info.get("conclusion") == "warn"
                                          or verdict_info.get("warnings")):
                res = {**res, "verdict": verdict_info}
            return res
        if not (allow_without_run and self.allows_confirm_without_run(stage)):
            raise ValueError(f"阶段 {stage_id} 尚无 draft 产出，无法确认")
        # ---- 外部完成直接确认：合成占位产出 ----
        now = datetime.now().isoformat()
        by = by or "human"
        placeholder = (
            f"# {stage.get('name', stage_id)}\n\n"
            f"> 本阶段未在 forge 工作台内运行：使用者通过外部工具直接完成了本阶段工作，"
            f"并于 {now} 在此人工确认。\n\n"
            f"- 确认人：{by}\n"
            f"- 确认方式：外部完成后直接确认（sdlc.yaml `confirm_without_run`）\n"
        )
        state.update({
            "requirement_id": requirement_id,
            "stage_id": stage_id,
            "status": "confirmed",
            "draft_content": placeholder,
            "confirmed_content": placeholder,
            "confirmed_at": now,
            "confirmed_by": by,
            "external_confirm": True,
            "updated_at": now,
        })
        if regression_ack:
            # 外部完成直接确认同样要留痕（否则「带责放行」只在 forge 内运行时可见）
            state["contract_regression_ack"] = regression_ack
        if verdict_ack:
            state[VERDICT_ACK_KEY] = verdict_ack
        if refs_ack:
            state[DOC_REFERENCE_ACK_KEY] = refs_ack
        if sandbox_applied:
            state["build_sandbox"] = {"applied": bool(sandbox_applied.get("applied")),
                                      "reason": sandbox_applied.get("reason") or "",
                                      "details": sandbox_applied.get("details") or []}
        # 反思闭环：带责确认豁免留痕（见上方 exemptions 计算）
        if exemptions is not None:
            state["confirm_exemptions"] = exemptions
        else:
            state.pop("confirm_exemptions", None)
        # 清掉本阶段可能残留的「上游过期」标记（刚被确认，不再是过期下游）
        for k in ("stale", "stale_from", "stale_at"):
            state.pop(k, None)
        await self._state._persist(requirement_id, stage_id, state, codebase_id)
        # 与 run_stage / save_draft 保持一致：产出变化 → 同系统下游标记 stale
        await self.mark_downstream_stale(requirement_id, stage_id, codebase_id)
        await self._ingest_ledger_if_source(requirement_id, stage_id, codebase_id)
        await self._refresh_facts_if_source(requirement_id, stage_id, codebase_id)
        logger.info(f"阶段 {stage_id} 外部完成直接确认（by={by}, codebase={codebase_id}）")
        return state

    async def _ingest_ledger_if_source(self, requirement_id: str, stage_id: str,
                                       codebase_id: str = None) -> None:
        """跨系统交互契约台账：来源阶段（默认 research）确认后解析其交互章节入账。

        只同步**本次确认的那个系统**（其余系统各自在自身确认时入账），入账失败不影响
        阶段确认本身（台账是横向增强，不能反过来阻断主流程）。

        同步完立刻问一次「是否已定稿」：最后一个绑定系统确认的那一刻，双侧信息才第一次
        齐备 → 触发一次全量对账（重灌 + 重判 + 落 frozen_at）。
        """
        if not self._config.ledger_enabled() or stage_id != self._config.ledger_source_stage():
            return
        if not (callable(self._sync_ledger) and callable(self._finalize_ledger)):
            return
        # 来源阶段在流程编排里被设为「不涉及」：不再解析入账。否则「关掉了」只是在
        # 提示词 / 门禁上关了，台账里照样每天长出新条目。
        try:
            eff_stage = await self._pipeline.effective_stage(requirement_id, stage_id)
        except Exception:
            eff_stage = None
        if (eff_stage is not None
                and self._config.ledger_mode(stage_id, stage=eff_stage) == LEDGER_MODE_OFF):
            return
        try:
            summary = await self._sync_ledger(requirement_id, codebase_id)
            logger.info(f"交互契约台账入账（codebase={codebase_id or '-'}）：{summary}")
        except Exception as e:
            logger.warning(f"交互契约台账入账失败（非致命, req={requirement_id}, "
                           f"codebase={codebase_id or '-'}）: {e}")
            return
        try:
            fin = await self._finalize_ledger(requirement_id)
            if fin.get("frozen"):
                logger.info(f"交互契约台账已定稿（req={requirement_id}）：{fin.get('rejudge')}")
        except Exception as e:
            logger.warning(f"交互契约台账定稿失败（非致命, req={requirement_id}）: {e}")

    async def _refresh_facts_if_source(self, requirement_id: str, stage_id: str,
                                       codebase_id: str = None) -> None:
        """来源阶段（默认 research）确认后刷新代码事实清单：把这次产出里的代码引用重新核验入库。

        放在确认而不是运行链路里：清单是「已定稿的引用」的冻结物，草稿阶段的内容还会变，
        拿它当白名单等于给未核过的说法背书。

        只重算**本次确认的那个系统**的事实（`scope`），其余系统的既有条目原样保留——
        A 系统重新调研不该把 B 系统的事实标成失效。刷新失败不影响阶段确认本身。
        """
        if not callable(self._derive_facts):
            return
        try:
            srcs = [str(x) for x in (self._config.facts_source_stages() or [])]
        except Exception:
            srcs = []
        if stage_id not in srcs:
            return
        try:
            res = await self._derive_facts(
                requirement_id, scope=[codebase_id] if codebase_id else None)
            logger.info(f"[facts] 来源阶段确认刷新清单（codebase={codebase_id or '-'}）："
                        f"{res if isinstance(res, dict) else ''}")
        except Exception as e:
            logger.warning(f"[facts] 清单刷新失败（非致命, req={requirement_id}, "
                           f"stage={stage_id}, codebase={codebase_id or '-'}）: {e}")

    async def _absorb_facts_build(self, requirement_id: str, codebase_id: str,
                                  state: Dict[str, Any]) -> None:
        """build 合入后把本次改动同步进代码事实清单（新增升格 / 删除失效 + 标脏传导）。

        数据源是本次构建自己检测到的 `changed_files`，不是重新扫全仓：清单要回答的是
        「这个需求动了哪些文件」，全仓扫描会把无关的历史改动混进来。
        非致命同上——清单同步失败不该让一次已通过的确认回滚。
        """
        if not callable(self._absorb_facts_build_fn):
            return
        changes = (state or {}).get("changed_files")
        if not isinstance(changes, dict):
            return
        try:
            res = await self._absorb_facts_build_fn(requirement_id, codebase_id, changes)
            if isinstance(res, dict) and res.get("skipped"):
                logger.debug(f"[facts] 构建合入跳过清单同步（{res.get('skipped')}）")
            else:
                logger.info(f"[facts] 构建合入同步清单（codebase={codebase_id or '-'}）：{res}")
        except Exception as e:
            logger.warning(f"[facts] 构建合入同步清单失败（非致命, req={requirement_id}, "
                           f"codebase={codebase_id or '-'}）: {e}")

    async def _mark_state_stale(self, requirement_id: str, stage_id: str,
                                state: Dict[str, Any], codebase_id: str,
                                source: str, now: str) -> None:
        """把单条阶段状态就地标记为 stale 并落库（stale 传导的唯一底层写入口）。

        stale 只作「输入已变，需重跑 + 重确认」的提示标记，不改 status、不动 confirmed_content
        ——已确认产出的锁链由消费方（前端徽章 / 运行门禁）重新驱动，避免这里一把清空造成
        「下游突然失去上游输入」的连锁反应。
        """
        state["stale"] = True
        state["stale_from"] = source
        state["stale_at"] = now
        await self._state._persist(requirement_id, stage_id, state, codebase_id)
        logger.info(f"已标记 {stage_id} 为 stale（{source}, codebase={codebase_id or '-'}）")

    async def _mark_stages_stale(self, requirement_id: str, stage_ids: List[str],
                                 codebase_id: str = None, source: str = "interaction",
                                 from_plan: bool = False, policy: str = "ledger") -> int:
        """按「系统 + 阶段清单」标记 stale，返回标记数量（自 plan 起 / 指定清单共用）。

        from_plan=True 时按有效顺序从 stale_from_stage（默认 plan）开始截取清单——
        契约修订只影响「按契约做事」的下游阶段，不该把作为台账来源的 research 标脏。

        `policy` 决定「哪些阶段算参与者」：`ledger` 按台账模式筛（契约变了才惊动读契约的
        阶段），`facts` 按代码事实清单模式筛（引用失效只惊动读清单的阶段）。把两者混成
        一个筛子会出现「台账关了、代码引用失效却无人被标脏」的静默漏传。
        """
        # 有效管道口径：顺序定制 / 阶段停用时，stale 目标也随需求变化；
        # 未定制需求 = catalog 原序，行为不变。
        eff = await self._pipeline.effective_pipeline(requirement_id)
        order_ids = list(eff["order"])
        targets = list(stage_ids or [])
        if from_plan:
            start = self._config.ledger_stale_from_stage()
            idx = order_ids.index(start) if start in order_ids else min(1, len(order_ids))
            targets = order_ids[idx:]
        now = datetime.now().isoformat()
        states = await self._state.list_states_for_system(requirement_id, codebase_id)
        count = 0
        for sid in targets:
            # 台账是需求级共享产物，不参与「某阶段产出过期」语义（由重新入账刷新）
            if sid == LEDGER_STAGE_ID:
                continue
            # 修订只传导到「真会因此返工」的阶段：契约变更筛台账模式，代码事实失效筛清单模式。
            # 编排里声明不参与该机制的阶段，标脏只会制造一次无谓的重跑。
            if from_plan:
                if policy == "facts":
                    if self._config.facts_mode(sid, (eff["stages"].get(sid) or {})) == FACTS_MODE_OFF:
                        continue
                elif (eff["stages"].get(sid) or {}).get("ledger_mode") == LEDGER_MODE_OFF:
                    continue
            st = states.get(sid)
            if not st or not (st.get("draft_content") or st.get("confirmed_content")):
                continue
            await self._mark_state_stale(requirement_id, sid, st, codebase_id, source, now)
            count += 1
        return count

    async def mark_systems_stale(self, requirement_id: str, systems: List[str],
                                 source: str = "interaction",
                                 policy: str = "ledger") -> int:
        """对指定系统列表标记 stale：自 plan 起（含 build / review / test）的已产出阶段。

        跨系统契约修订（含争议裁决）后调用：契约变了，对端系统基于旧契约做的规划 / 设计 /
        构建 / 评审 / 测试都需要重跑并重新确认。返回被标记的 (阶段, 系统) 数量。

        `policy="facts"` 供代码事实清单失效传导使用（见 `_mark_stages_stale`）。
        """
        total = 0
        for cb in [s for s in (systems or []) if s]:
            try:
                total += await self._mark_stages_stale(
                    requirement_id, [], codebase_id=cb, source=source, from_plan=True,
                    policy=policy)
            except Exception as e:
                logger.warning(f"标记系统 {cb} 下游 stale 失败（req={requirement_id}）: {e}")
        return total

    async def mark_downstream_stale(self, requirement_id: str, stage_id: str,
                                    codebase_id: str = None):
        """某系统（codebase_id）某阶段产出变化（重跑 / 人工编辑）后，把该系统所有
        下游阶段标记为 stale，提示人工「上游已变更，需重新运行并再次确认」。

        多代码库下各系统产出独立，stale 只在同一系统内向下传导——A 系统重跑设计
        不会让 B 系统的构建产出变脏（二者输入本就不同）。
        """
        # 反向依赖图：下游 = 传递依赖本阶段的「仍生效」阶段（由 input_doc_types 推导）。
        # 相比旧的「按 order 索引切片」，天然支持自定义顺序 / 停用阶段 / 分支 DAG，
        # 且不会把停用阶段的产出标脏。未定制需求与旧行为等价。
        eff = await self._pipeline.effective_pipeline(requirement_id)
        downstream = self._pipeline.downstream_ids(eff["stages"], eff["order"], stage_id)
        if stage_id not in eff["stages"]:
            return
        now = datetime.now().isoformat()
        for down in downstream:
            st = await self._state.get_state(requirement_id, down, codebase_id)
            # 只标记已有产出（draft/confirmed）的下游；纯 pending 无意义。
            # 注意：get_state 含「无系统共享记录」兜底，若该阶段尚未按系统拆分，
            # 这里会把共享记录标脏——符合预期（共享记录即本系统当前展示的产出）。
            if st and (st.get("draft_content") or st.get("confirmed_content")):
                await self._mark_state_stale(requirement_id, down, st, codebase_id, stage_id, now)

    async def mark_all_stages_stale(self, requirement_id: str, source: str,
                                    codebase_id: str = None) -> int:
        """需求文档或代码库绑定变更后，把「已执行」阶段（有 draft/confirmed 产出）
        标记为 stale，提示人工「输入已变更，需重新运行并再次确认」。

        source ∈ {'requirement', 'codebase'}，记录到 stale_from 以便前端给出针对性提示。
        与 mark_downstream_stale 同口径：只标记已有产出的阶段（纯 pending 无意义）；
        stale 仅作「需要重跑+重确认」的提示标记，不改变 status。

        codebase_id：
        - 传入 → 只标记该系统各阶段的独立产出（代码库绑定变更：只影响这个库）；
        - 不传 → 标记本需求全部 (阶段, 系统) 记录（需求文档变更：影响所有系统）。
        """
        now = datetime.now().isoformat()
        count = 0
        cb_filter = codebase_id or ""
        # 只标「仍生效」的阶段：已停用 / 已删除自定义阶段的遗留产出不该被
        # 全量扫描误标脏（它与当前管道无关，也不该继续影响进度口径）。
        eff = await self._pipeline.effective_pipeline(requirement_id)
        active_ids = set(eff["order"])
        all_states = await self._state.list_states(requirement_id)
        for (sid, key_cb), st in all_states.items():
            # 台账是需求级共享产物，不参与「某阶段产出过期」语义（它由 research 重新入账刷新）
            if sid == LEDGER_STAGE_ID or sid not in active_ids:
                continue
            if cb_filter and key_cb != cb_filter:
                continue
            # 仅当该阶段确已执行过（有产出）才标记：需求/代码库变了，这些产出都是基于
            # 旧输入生成的，全部需要重跑并重新确认；纯 pending（未跑过）无需提示。
            if st and (st.get("draft_content") or st.get("confirmed_content")):
                await self._mark_state_stale(requirement_id, sid, st, key_cb or None, source, now)
                count += 1
        return count

    async def reconcile_pipeline_stale(
        self, requirement_id: str,
        before_stages: Dict[str, Dict[str, Any]],
        source: str = "pipeline",
    ) -> int:
        """流程结构变更（改序 / 启停 / 增删自定义阶段）后重算受影响阶段的 stale。

        stale 是落在 stage_states 上的字段，原本只有「产出变化」才写；结构变更
        本身不写，于是停用期间下游残留的脏不清、重新启用后该补的脏不补、
        插入阶段后下游也不会重审。这里按「变更前后上游集合是否一致」精确补写，
        覆盖全部系统维度；未产出过的阶段不标脏（与既有口径一致）。
        """
        eff = await self._pipeline.effective_pipeline(requirement_id)
        after = eff["stages"]
        changed: set = set()
        for sid, st in after.items():
            new_ups = list(st.get("input_doc_types") or [])
            old_ups = list((before_stages.get(sid) or {}).get("input_doc_types") or [])
            if sid not in before_stages or new_ups != old_ups:
                changed.add(sid)
        if not changed:
            return 0
        now = datetime.now().isoformat()
        all_states = await self._state.list_states(requirement_id)
        count = 0
        for (sid, key_cb), st in all_states.items():
            if sid not in changed or sid == LEDGER_STAGE_ID:
                continue
            if not (st.get("draft_content") or st.get("confirmed_content")):
                continue
            await self._mark_state_stale(requirement_id, sid, st, key_cb or None,
                                         source, now)
            count += 1
        return count
