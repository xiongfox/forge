"""forge · stages API 路由（从 server.py 拆分，端点契约不变）"""
import asyncio
import logging
from typing import Optional, List, Dict, Any

from fastapi import (
    APIRouter, HTTPException, Query, Request,
)
from pydantic import BaseModel

from .state import orchestrator, state, db, run_store
from .deps import (
    _require_requirement_access,
)
from ..cli_executors import DEFAULT_SHELL_CLI
from ..stage_config import (
    LEDGER_STAGE_ID, ITERATION_KEY, REFLECTION_HISTORY_KEY, REFLECTION_STALE_KEY,
    REFLECTION_STALLED_KEY, FIX_MODE_KEY, CONFIRM_EXEMPTIONS_KEY, SECTION_FILL_KEY,
    HUMAN_CONFIRMED_ITEMS_KEY, REVIEWER_OVERRIDE_KEYS,
)
from ..review.scope import review_scope_visible
from ..pending_text import separate_confirmed
from ..stage_store import _sys_suffix
from ..store.runs_store import summarize_run

logger = logging.getLogger(__name__)

router = APIRouter(tags=["stages"])

# 阶段产出署名里对外暴露的字段（唯一口径：界面文档头 / 导出 / 审计都读这一份）
_DOC_META_FIELDS = (
    ("revision_no", "last_revision_no"),
    ("content_hash", "last_doc_hash"),
    ("actor", "last_actor"),
    ("actor_label", "last_actor_label"),
    ("node", "last_node"),
    ("node_label", "last_node_label"),
    ("model", "last_model"),
    ("run_id", "last_run_id"),
    ("at", "last_revision_at"),
    ("requested_by", "requested_by"),
    ("note", "last_actor_note"),
)


def _doc_meta_of(st_state: dict) -> Optional[Dict[str, Any]]:
    """从阶段状态里摘出产出署名；**没有任何版本痕迹时返回 None**。

    为什么用 None 而不是全空对象：前端要把「无版本记录」与「有版本但字段缺失」
    （比如人工编辑没有模型）区分开，前者不能说成「第 0 版」。
    """
    has_any = any(st_state.get(src) not in (None, "") for _, src in _DOC_META_FIELDS)
    if not has_any:
        return None
    return {name: st_state.get(src) for name, src in _DOC_META_FIELDS}


def _stale_reason(stale_from, orch) -> Optional[str]:
    """根据 stale_from 生成「需重跑+重确认」的针对性提示语。

    stale_from ∈ {'requirement', 'codebase'} 来自需求文档/代码库变更触发；
    其余为上游阶段 id（既有 mark_downstream_stale 路径）。
    """
    if stale_from == "requirement":
        return "需求文档已变更，本阶段产出基于旧需求生成，建议重新运行并再次确认。"
    if stale_from == "codebase":
        return "代码库绑定已变更，本阶段产出基于旧代码库生成，建议重新运行并再次确认。"
    if stale_from == "interaction":
        return ("跨系统交互契约已修订（对端接口契约变更或争议裁决），本阶段产出基于旧契约生成，"
                "建议重新运行并再次确认。")
    if stale_from == LEDGER_STAGE_ID:
        return ("跨系统交互契约台账已修订（对端接口契约变更），本阶段产出基于旧契约生成，"
                "建议重新运行并再次确认。")
    if stale_from == "code_facts":
        return ("代码事实清单已更新（构建合入后部分可引用条目失效），本阶段产出基于旧清单生成，"
                "建议重新运行并再次确认。")
    # 自定义阶段不在 orch.stages（catalog），经 get_stage 走实例缓存拿展示名
    try:
        up_name = (orch.get_stage(stale_from) or {}).get("name") or stale_from
    except (KeyError, TypeError):
        up_name = stale_from
    return f"上游（{up_name}）已变更，本阶段产出基于旧输入生成，建议重新运行并再次确认。"




async def _recent_runs_by_stage(requirement_id: str,
                               codebase_id: str = None) -> Dict[str, Dict[str, Any]]:
    """按阶段汇总「最近一次运行」结果（失败信息落地的唯一数据源）。

    为什么需要：后端 stage_runs 一直在写（attempt_no / failure_reason / interrupted /
    起止时间），但此前只有 /api/run-metrics 用它，阶段总览不带任何运行结果 →
    前端运行失败只剩一枚 3 秒 toast，用户事后无法回答「刚才为什么失败、重试过几次」。
    这里把每个阶段的最近一条归一化后随阶段总览一起下发。

    口径：
    - 聚焦系统（codebase_id）优先；该系统没有记录时回落该阶段任意系统的最近一条；
    - attempts = 该范围内该阶段的**去重 attempt_no 条数**（一次 start 一条，
      同一 attempt 的三次覆盖写只算一次），即「试了几次」；
    - 读不到存储（无 run_store / DB 不可达）时返回空 dict——**不猜、不编**，
      前端没有该字段就当没有运行历史。
    """
    store = run_store
    if store is None or not requirement_id:
        return {}
    try:
        rows = await store.list_runs(requirement_id=requirement_id)
    except Exception as e:
        logger.warning(f"读取最近运行结果失败（不影响阶段总览）: {e}")
        return {}
    # list_runs 已按 started_at 倒序：每组第一条即最近一次
    per_stage: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        sid = r.get("stage_id")
        if not sid:
            continue
        per_stage.setdefault(sid, []).append(r)
    out: Dict[str, Dict[str, Any]] = {}
    for sid, rs in per_stage.items():
        scoped = [r for r in rs if (r.get("codebase_id") or "") == (codebase_id or "")]
        pool = scoped or rs  # 聚焦系统没有记录 → 回落该阶段任意系统
        seen = set()
        attempts = 0
        for r in pool:
            key = r.get("attempt_no") or id(r)
            if key in seen:
                continue
            seen.add(key)
            attempts += 1
        out[sid] = summarize_run(pool[0], attempts=attempts)
    return out


@router.get("/api/stages")
async def list_stages(request: Request, requirement_id: Optional[str] = Query(None),
                     codebase_id: Optional[str] = Query(None)):
    if requirement_id:
        await _require_requirement_access(request, requirement_id)
    # 多代码库：阶段产出按 (需求, 阶段, 系统) 独立落库。此处取「聚焦系统」视角的
    # 阶段状态（key=stage_id）：本系统有独立产出取本系统，否则回落「无系统」共享记录
    # （兼容升级前的单记录数据），保证旧产出不被一刀切隐藏。
    states = (await state.list_states_for_system(requirement_id, codebase_id)
              if requirement_id else {})
    # 需求级覆盖 + 有效管道（唯一权威口径）：阶段顺序 / 启停 / 自定义阶段都由此决定。
    # 无 requirement_id 时回落 catalog 原序，行为与改造前一致。
    overrides = await db.list_stage_overrides(requirement_id) if requirement_id else {}
    eff = await orchestrator.effective_pipeline(requirement_id, overrides=overrides)
    eff_stages, eff_order = eff["stages"], eff["order"]
    # 编排健康度：与有效管道同源、只读不改行为。空流程 / 失效 needs / 环等声明
    # 会被 effective_pipeline 静默收敛，不告诉用户就等于「连线配了却不生效」。
    pipeline_health = orchestrator.pipeline_health(eff, overrides=overrides)
    # 各系统胶囊进度：{codebase_id: "done"|"running"|"waiting"}
    # done=全部生效阶段已确认；running=已开始（有产出）但未全确认；waiting=尚未运行任何阶段。
    codebase_statuses: Dict[str, str] = {}
    if requirement_id:
        try:
            binds = await db.list_codebase_bindings(requirement_id)
            all_states = await state.list_states(requirement_id)
            stage_ids = list(eff_order)
            for b in binds:
                cb = b.get("id") or ""
                done_n = 0
                started = False
                for sid in stage_ids:
                    # 复合键 (stage, codebase_id)；历史文件记录可能只带文件名短后缀，再兜一次
                    rec = (all_states.get((sid, cb))
                           or all_states.get((sid, _sys_suffix(cb)))
                           or all_states.get((sid, "")))
                    if not rec:
                        continue
                    if rec.get("draft_content") or rec.get("confirmed_content"):
                        started = True
                    if rec.get("status") == "confirmed" and rec.get("confirmed_content"):
                        done_n += 1
                codebase_statuses[cb] = (
                    "done" if started and done_n >= len(stage_ids)
                    else ("running" if started else "waiting")
                )
        except Exception as e:
            logger.warning(f"计算各系统阶段进度失败: {e}")
    # 最近一次运行结果（失败信息落地）：随阶段总览同响应下发，不新增请求。
    # 失败 / 中断 / 被拦截的痕迹必须**常驻**在卡片上，不能只靠 3 秒 toast。
    recent_runs = await _recent_runs_by_stage(requirement_id, codebase_id) if requirement_id else {}
    # 构建隔离副本状态（P0）：只给写码阶段附带，前端在构建卡片上展示副本路径 / 未合入改动
    # 并提供合入/丢弃入口。读不到（非本机 / 未隔离）一律当无副本，不影响阶段总览。
    sandbox_by_cb: Dict[str, Dict[str, Any]] = {}
    if requirement_id:
        try:
            from ..build_sandbox import status as _sandbox_status
            _sb = await asyncio.to_thread(_sandbox_status, requirement_id)
            for _it in (_sb.get("sandboxes") or []):
                if isinstance(_it, dict):
                    sandbox_by_cb[str(_it.get("codebase_id") or "")] = _it
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取构建隔离副本状态失败（阶段总览忽略）: {e}")
    # 需求级覆盖（每需求 × 每阶段），用于返回生效的 provider/model/acceptance
    out = []
    for sid in eff_order:
        st = eff_stages[sid]
        # P0-A：优先用顶部已预取的 states（一次性全量读取）取阶段状态，避免逐阶段
        # get_state 的 N+1（此前每阶段再触发一次按记录 id 的读取 + 一次建表检查）。
        # 仅当 list_states 因 SurrealDB 版本问题返回空（理论上不应发生）时，回落逐阶段
        # 直查，保持与原「按记录 id 读取」口径一致、不丢状态（防御性兜底）。
        if requirement_id:
            st_state = states.get(sid, {}) if states else (
                (await state.get_state(requirement_id, sid, codebase_id)) or {})
        else:
            st_state = {}
        status = st_state.get("status", "pending")
        gate = await orchestrator.check_gate(
            requirement_id, sid, states, codebase_id=codebase_id, pipeline=eff
        ) if requirement_id else {"ok": st.get("order", 1) == 1, "missing": []}
        # 生效的 LLM / 验收标准：需求覆盖 > sdlc.yaml 默认
        ov = overrides.get(sid)
        eff_provider = (ov or {}).get("provider") or st.get("provider")
        eff_model = (ov or {}).get("model") or st.get("model")
        eff_acceptance = (ov or {}).get("acceptance") if (ov and ov.get("acceptance") is not None) else st.get("acceptance", [])
        # 生效的执行模式（自研 self / 执行器 shell）与执行器 CLI（claude）：
        # 需求覆盖 > sdlc.yaml 阶段配置 > 默认（claude_code 默认 shell+claude，其余 self）
        eff_mode = (ov or {}).get("execution_mode") or st.get("execution_mode") or (
            "shell" if st.get("kind") == "claude_code" else "self")
        eff_cli = (ov or {}).get("shell_cli") or st.get("shell_cli")
        if eff_mode == "shell" and not eff_cli:
            eff_cli = DEFAULT_SHELL_CLI
        # 生效的验收方案（执行器 / 供应商 / 模型）：与执行方案独立解析。
        # 需求覆盖已在上方一次性取到，这里直接透传给解析器，避免逐阶段重复查库。
        try:
            rv_mode, rv_cli, rv_provider, rv_model, rv_meta = await orchestrator._effective_reviewer(
                st, requirement_id, override=(ov or {}))
        except Exception as e:
            logger.warning(f"解析阶段验收方案失败（回落执行方案）: {e}")
            rv_mode, rv_cli = eff_mode, eff_cli
            rv_provider, rv_model = eff_provider, eff_model
            rv_meta = {"source": "generator", "source_label": "跟随执行方案",
                       "independent": False, "mode": "self_review"}
        # 「定制」判定：需求级覆盖（override）存在，或阶段在 sdlc.yaml 里定义了专属 skills
        # （即该阶段由流水线做了配置化，而非仅用全局默认），流程进度里均显示「定制 · 模型」徽章。
        stage_customized = bool(ov) or bool(st.get("skills"))
        # 该阶段自身产出中的待确认事项（含模型建议），供看板内联确认入口；无 requirement_id 时为空。
        # 与运行 / 确认门禁同一判据：只认人工确认痕，模型预勾选 / 自写「已确认事项」
        # 的条目同样出现在这里，否则会出现「门禁拦了、看板却没有可确认项」的死锁。
        # pending_scope=requirement 的阶段（research）走需求级聚合（跨绑定条目带
        # codebase_id 来源标注）——门禁拦了别的绑定的项，看板必须能确认它；
        # 其余阶段保持预取的 st_state 直取，不回查库（避免 N+1）。
        if requirement_id and orchestrator.stage_pending_scope(sid) == "requirement":
            content_items = await orchestrator.get_own_content_pending(
                requirement_id, sid, codebase_id)
        else:
            content_items = (
                orchestrator.derive_pending_items(
                    (st_state.get("draft_content") or st_state.get("confirmed_content") or ""),
                    st_state.get(HUMAN_CONFIRMED_ITEMS_KEY),
                ) if requirement_id else []
            )
        # 已确认事项 = 文档已确认条目减去仍待人工确认的条目（与 pending_items 互斥；
        # 单一判据源仍是 derive_pending_items，模型自述已确认不会在绿色区冒充人工闭环）。
        content_confirmed = (
            orchestrator.derive_confirmed_items(
                (st_state.get("draft_content") or st_state.get("confirmed_content") or ""),
                content_items,
            ) if requirement_id else []
        )
        # review 阶段前置条件：评审范围是独立事实源（由代码库绑定自动解析），
        # 不是阶段产出里的待确认事项——**不**注入 pending_items / confirmed_items，
        # 而是作为独立的 `precondition`（状态机 + 生效范围 + 命中摘要）随阶段返回，
        # 由卡片顶部的「前置条件 · 评审范围」面板承载并一次确认。
        # 上游已确认（门禁放行）之后才解析：上游未定时不暴露范围确认入口。
        scope_precondition: Optional[Dict[str, Any]] = None
        if (requirement_id and st.get("review_scope") is True
                and review_scope_visible(gate.get("missing"))):
            try:
                scope_precondition = await orchestrator.review_scope_snapshot(
                    requirement_id, codebase_id=codebase_id)
            except Exception as e:
                logger.warning(f"解析评审范围前置条件失败: {e}")
        writes_code_eff = orchestrator.stage_writes_code(st)
        _sb_key = st_state.get("codebase_id") or codebase_id or ""
        _sb_item = sandbox_by_cb.get(str(_sb_key)) if _sb_key else (
            next(iter(sandbox_by_cb.values())) if len(sandbox_by_cb) == 1 else None)
        out.append({
            "id": sid,
            "order": (overrides.get(sid) or {}).get("order", st.get("order")),
            "name": st.get("name"),
            # 阶段产出文档下载用的纯中文短名（如「需求调研」），与展示名 name
            # （「Research · 需求调研」）区分；缺省回落到 name。
            "label": st.get("label") or st.get("name"),
            "kind": st.get("kind"),
            "roles": st.get("roles"),
            "doc_type": st.get("doc_type"),
            "accept_role": st.get("accept_role"),
            "acceptance": eff_acceptance,
            "input_doc_types": st.get("input_doc_types", []),
            "provider": eff_provider,
            "model": eff_model,
            "execution_mode": eff_mode,
            "shell_cli": eff_cli,
            # CLI 内建模型（native 执行器用）：与 model 是两套命名空间，前端模型下拉回显它
            "shell_model": (ov or {}).get("shell_model") or "",
            # 验收方案（谁判本阶段产出是否达标）：执行器 / 供应商 / 模型 + 来源标注。
            # 与上面执行方案并列返回，卡片据此并排渲染「执行 / 验收」两行选择器。
            "reviewer": {
                "execution_mode": rv_mode,
                "shell_cli": rv_cli,
                "provider": rv_provider,
                "model": rv_model,
                # 用户显式选的 CLI 内建模型（native 验收执行器）；空=跟随 CLI 默认
                "shell_model": rv_meta.get("shell_model") or "",
                "source": rv_meta.get("source"),
                "source_label": rv_meta.get("source_label"),
                "independent": rv_meta.get("independent"),
                "mode": rv_meta.get("mode"),
            },
            "reviewer_overridden": any((ov or {}).get(k) for k in REVIEWER_OVERRIDE_KEYS),
            "customized": stage_customized,
            # 跨系统契约台账参与模式（生效值，流程编排可配）：off / consume / require。
            # 卡片据此提示「本阶段不涉及契约台账 / 强制对齐」——门禁口径与提示词注入
            # 都读同一字段，界面上不该出现「没提契约却被拦台账」这种不一致。
            "ledger_mode": st.get("ledger_mode"),
            # 该阶段累计 token 消耗（跨多次运行累加）；供应商未返回 usage 时为全 0
            "token_usage": st_state.get("token_usage") or {
                "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            },
            "status": status,
            # 最近一次运行的归一化结果（成功 / 失败 / 中断 / 被拦截…）：
            # 无运行历史时为 null。前端据此在卡片与流程进度上常驻失败痕迹。
            "last_run": recent_runs.get(sid),
            "has_draft": bool(st_state.get("draft_content")),
            "confirmed_at": st_state.get("confirmed_at"),
            "confirmed_by": st_state.get("confirmed_by"),
            "stale": bool(st_state.get("stale")),
            "stale_from": st_state.get("stale_from"),
            "stale_at": st_state.get("stale_at"),
            # stale 针对性提示语：需求/代码库变更 vs 上游阶段变更，前端直接展示；
            # 仅当该阶段确为 stale 时给出，避免污染正常阶段
            "stale_reason": (
                _stale_reason(st_state.get("stale_from"), orchestrator)
                if st_state.get("stale") else None
            ),
            # 阶段产出迭代版本号（从 0 起；首次运行=0 → V1.0，重跑一次 +1 → V1.1…），
            # 用于下载文件名区分同一阶段的多次迭代。
            "minor_version": st_state.get("minor_version", 0) or 0,
            # 本阶段产出所基于的代码库（系统）id：多代码库需求下阶段按系统运行，
            # 前端据此计算每个系统的进度（等待执行 / 进行中 / 全部完成）。
            # 旧数据或未指定系统运行时为 None（视为该需求共享进度）。
            "codebase_id": st_state.get("codebase_id") or None,
            # 产出署名与版本（控制面/执行面分离后的必要信息）：
            # 服务端只给「上次是谁、在哪台机器、用哪个模型产出的这一版」这条事实，
            # 判据仍在节点侧算。无版本记录时为 null——**不编造 r0**（历史数据与
            # 单机 SSE 运行不进版本链，界面据此显示「无版本记录」而不是「第 0 版」）。
            "doc_meta": _doc_meta_of(st_state),
            "runnable": gate["ok"],
            "gate_missing": gate["missing"],
            # 该阶段是否允许「未运行直接确认」（sdlc.yaml: confirm_without_run，如 build）：
            # 供前端在 pending 态也放开「确认」入口（二次确认后标记为外部完成并解锁下游）
            "confirm_without_run": orchestrator.allows_confirm_without_run(st),
            # 是否为写码阶段（sdlc.yaml: writes_code，与后端 stage_writes_code 同一判据）：
            # 前端的变更清单 / 客观验证面板、上游门禁提示与确认按钮禁用逻辑一律以它为准，
            # 不再硬编码 stage_id === "build"——自定义写码阶段同样具备这些能力（红线 3）。
            "writes_code": writes_code_eff,
            # 构建隔离副本状态（仅写码阶段可能有）：路径 / 分支 / 未合入改动数。
            # 主工程目录在确认前不会被改动；前端据此展示「构建副本」卡片与合入/丢弃入口。
            "build_sandbox": _sb_item if writes_code_eff else None,
            # 本阶段是否声明了评审范围前置条件（sdlc.yaml: review_scope，声明式开关；
            # 前端据此渲染前置条件面板，不按阶段 id 硬编码）
            "review_scope": st.get("review_scope") is True,
            # review 前置条件快照：state（no_codebase / collect_failed / unconfirmed /
            # stale / tuning_error / confirmed）+ 生效范围 + 命中提交摘要；其他阶段为 null
            "precondition": scope_precondition,
            # 待确认事项 = 产出文档中的 - [ ] 项（评审范围不再混入，见 precondition）
            "pending_items": content_items,
            # 已确认事项 = 产出文档中的 - [x] 项
            "confirmed_items": content_confirmed,
            # 构建阶段（执行器直接改码）检测到的变更文件清单（新增 / 修改 / 删除）：
            # 有值时前端以「变更文件清单」替代全量构建文档展示，使构建产出于文档类阶段明显区分。
            "changed_files": st_state.get("changed_files"),
            # 运行后「验收反思」：依据本阶段验收标准逐条评审的结构化结论（含整体判定 /
            # 逐条 met / 改进建议），供看板「验收反思」区展示；未生成（反思失败 / 无标准）为 null。
            "reflection": st_state.get("reflection"),
            # 构建阶段（执行器直接改码）结束后自动执行的「本地构建/编译验证」客观结果：
            # 有值时前端以「客观验证」面板展示真实证据（通过 / 未通过 / 跳过），并作为反思硬事实。
            "build_check": st_state.get("build_check"),
            # 测试阶段结束后自动执行的「自动化测试验证」客观结果（与 build_check 同构）：
            # 有值时前端以「客观验证」面板展示真实证据，并作为「已执行自动化测试」「通过率达标」
            # 等验收标准的硬事实喂给运行后反思；失败仅标记违规、不阻断确认。仅 test 阶段写。
            "test_check": st_state.get("test_check"),
            # ---- 验收反思闭环（reflection loop）扩展字段 ----
            # 修复性迭代计数（全新重跑=0，修复重跑 +1），供下载文件名与收敛轨迹区分；
            "iteration": st_state.get(ITERATION_KEY, 0) or 0,
            # 收敛轨迹（每轮一条，≤10）：前端渲染「V1.0 ✗1 → V1.1 ✓」点列；
            "reflection_history": st_state.get(REFLECTION_HISTORY_KEY) or [],
            # 反思是否过期（产出被人工编辑后 stale，确认门据此拦截并引导 re-reflect）；
            "reflection_stale": bool(st_state.get(REFLECTION_STALE_KEY)),
            # 收敛停滞（连续两轮 unmet 未下降）：自动修复应停用、前端给「建议人工介入」黄条；
            "reflection_stalled": bool(st_state.get(REFLECTION_STALLED_KEY)),
            # 本次产出来源（run 普通运行 / reflection_fix 修复重跑）；
            "fix_mode": st_state.get(FIX_MODE_KEY) or "run",
            # 带责确认豁免留痕（unmet>0 强确认时记录理由 + unmet 快照），供前端徽标与下游传导；
            "confirm_exemptions": st_state.get(CONFIRM_EXEMPTIONS_KEY),
            # 缺章自愈环标记：已执行过一次自动补章（最多 1 次）后为 True，前端据此隐藏「自动补章」按钮；
            "section_fill_applied": bool(st_state.get(SECTION_FILL_KEY)),
        })
    # 上游阶段（input_doc_types）仍未确认的待确认事项：确认本阶段前的门禁。
    # 与 orchestrator.get_upstream_pending 同源口径（draft 优先），供前端在卡片上
    # 提前提示、点击「确认」时直接弹门禁弹窗；此处二次遍历复用已算出的 pending_items，
    # 避免每个阶段各读一次上游状态（N+1）。
    # 注意：上游门禁按**当前绑定**校验（多系统上游独立是显式设计），因此需求级聚合
    # 的上游 pending_items 在此要滤掉其它绑定来的条目（codebase_id 标注），保证
    # 「卡片提示的上游阻塞」与「真实上游门禁」一致——不一致就是新的假象。
    cur_cb = codebase_id or ""
    pending_by_stage = {
        s["id"]: [it for it in s["pending_items"] if not it.get("codebase_id")
                  or it.get("codebase_id") == cur_cb]
        for s in out
    }
    for s in out:
        up_pending: Dict[str, Any] = {}
        for up in s.get("input_doc_types") or []:
            items = pending_by_stage.get(up) or []
            if items:
                up_pending[up] = {
                    "name": (eff_stages.get(up) or orchestrator.stages.get(up) or {}).get("name", up),
                    "items": items,
                }
        if up_pending:
            s["upstream_pending"] = up_pending
    return {"stages": out, "seed": orchestrator.seed,
            "codebase_statuses": codebase_statuses,
            "current_codebase_id": codebase_id or None,
            "pipeline_health": pipeline_health}


# ============ 管道阶段定义（供全局提示词维护等无需 requirement 的场景） ============


@router.get("/api/pipeline")
async def pipeline(requirement_id: Optional[str] = Query(None), request: Request = None):
    """管道阶段定义。

    无 requirement_id：返回 catalog（全局提示词维护用），行为与改造前一致。
    带 requirement_id：返回该需求的有效管道（顺序 / 启停 / 自定义阶段），
    并附停用与自定义 id 列表，供流程定制面板使用。
    """
    if requirement_id:
        await _require_requirement_access(request, requirement_id)
    eff = await orchestrator.effective_pipeline(requirement_id)
    return {"stages": [
        {"id": sid,
         "order": (eff["overrides"].get(sid) or {}).get("order", eff["stages"][sid].get("order")),
         "name": eff["stages"][sid].get("name"),
         "label": eff["stages"][sid].get("label") or eff["stages"][sid].get("name"),
         "kind": eff["stages"][sid].get("kind"),
         "is_custom": sid in eff["custom"]}
        for sid in eff["order"]
    ], "disabled": eff["disabled"], "custom": eff["custom"]}


# ============ 运行阶段（SSE，后台执行 + 可订阅/重连）============


@router.get("/api/stage/output/{stage}")
async def stage_output(stage: str, requirement_id: str = Query(...), which: str = "draft",
                       codebase_id: Optional[str] = Query(None),
                       request: Request = None):
    await _require_requirement_access(request, requirement_id)
    st_state = await state.get_state(requirement_id, stage, codebase_id)
    if not st_state:
        return {"stage": stage, "content": None, "status": "pending"}
    if which == "confirmed":
        content = st_state.get("confirmed_content")
    else:
        content = st_state.get("draft_content") or st_state.get("confirmed_content")
    return {"stage": stage, "status": st_state.get("status"), "content": content}


# ============ 人工编辑 draft 回写 ============


class DraftBody(BaseModel):
    content: str




@router.put("/api/stage/draft/{stage}")
async def update_draft(stage: str, requirement_id: str = Query(...), body: DraftBody = None,
                       codebase_id: Optional[str] = Query(None),
                       request: Request = None):
    if not requirement_id or body is None:
        raise HTTPException(status_code=400, detail="需要 requirement_id 与 content")
    await _require_requirement_access(request, requirement_id)
    # 若已确认，编辑会先把状态降回 draft（确认门重新打开）
    st_state = await state.get_state(requirement_id, stage, codebase_id) or {}
    # 人工编辑即把该产出固化到当前系统名下（多代码库下各系统产出独立）
    st_state["codebase_id"] = codebase_id or None
    # 待确认/已确认分离兜底：人工编辑草稿也可能把已确认项留在「待确认事项」标题下，
    # 落库前统一迁到独立的「已确认事项」章节，杜绝「标题叫待确认、内容却已确认」的歧义（幂等）。
    try:
        edited = separate_confirmed(body.content or "")
    except Exception:  # noqa: BLE001 —— 兜底保存，异常必须留痕
        logger.exception("编辑草稿时待确认/已确认分离失败，按原文保存")
        edited = body.content
    st_state.update({"status": "draft", "draft_content": edited,
                     "confirmed_content": None})
    # 人工编辑即主动刷新本阶段产出：清除自身「需重跑」标记（与 run_stage → save_draft 同口径）。
    # 否则需求/代码库变更后把某阶段标 stale，用户编辑草稿却仍看到「需重新运行并确认」会困惑。
    for k in ("stale", "stale_from", "stale_at"):
        st_state.pop(k, None)
    # F5 保鲜：产出被人工编辑 → 既有反思结论已不代表当前产出，标记 reflection_stale=true。
    # 确认门会据此拦截并引导先「重新反思」；re-reflect API 刷新后清除（见 update_reflection）。
    # 置标行为统一走 state_store 入口（顺带清停滞预警，与 mark_reflection_stale 同口径）。
    state.apply_reflection_stale(st_state)
    # 人工编辑也进版本链：否则「谁在什么时候改了什么」只有自动运行留痕，
    # 而人工改动恰恰是最需要追责的那一类（它是唯一绕过 AI 的写入路径）。
    # 先追加版本、再把署名并进同一条状态记录，避免两次落库（第二次会把
    # 第一次写的 updated_at 覆盖成另一个时间，看起来像被改了两遍）。
    user = getattr(request.state, "user", None) or {}
    try:
        rev = await db.append_stage_revision(
            requirement_id, stage, codebase_id or "", edited,
            source="manual",
            actor_user=user.get("id"),
            actor_label=user.get("display_name") or user.get("username"),
            actor_node="server",
            node_label="服务端（浏览器编辑）",
            note="人工编辑草稿")
        st_state.update({
            "last_revision_no": rev.get("revision_no"),
            "last_doc_hash": rev.get("content_hash"),
            "last_actor": user.get("id"),
            "last_actor_label": user.get("display_name") or user.get("username"),
            "last_node": "server",
            "last_node_label": "服务端（浏览器编辑）",
            "last_model": None,
            "last_revision_at": rev.get("created_at"),
        })
    except Exception as e:  # 版本链写入失败不能挡住「草稿已保存」这件事实
        logger.warning("人工编辑写入版本链失败（草稿仍会保存）：%s", e)
    await state._persist(requirement_id, stage, st_state, codebase_id)
    # 产出已人工修改：标记同系统下游阶段为 stale，提示重新运行与再次确认
    await orchestrator.mark_downstream_stale(requirement_id, stage, codebase_id)
    return {"success": True, "stage": stage, "status": "draft",
            "codebase_id": codebase_id or None}


# ============ 技能有效性 / 工具一致性辅助 ============
# config/skills 下的「可选技能清单」不应是无脑 iterdir：需过滤掉无 SKILL.md、无 name、
# 或标记为 hidden 的目录；同时要把「需求已引用但已失效（删除/隐藏/垃圾）」的技能暴露给前端，
# 并在保存时拦截，避免运行时静默 warning 跳过。
# _SKILL_ROOT 由技能有效性助手使用，已迁至 api/overrides.py


