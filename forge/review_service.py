"""评审范围采集 / 确认门 + 静态发现抽取 + 单条范围受限修复（组合式服务）。

**为什么从 Mixin 里搬出来**：这里有三处「静默失真」的高发点，都需要能独立测试：

1. **评审范围采集**：点一次需求卡片会走两条链路各采一遍 git（阶段总览的待确认项、
   评审范围接口）。缓存键必须同时覆盖「绑定签名 + 需求名 + 交互契约签名」——少一项
   就会让用户拿着旧范围去确认按新契约改过的代码。
2. **范围受限修复**：只许改该发现涉及的文件。修复后必须捕获实际 diff 并**校验范围**，
   超出就得报出来（`extra_files` / `scope_ok=False`），而不是默默改完。
3. **git 采集必须在 `asyncio.to_thread`** 里跑：`collect_review_changes` 是一串同步
   子进程（rev-parse / log / diff），直接在协程里调会把事件循环钉住 200~500ms，
   同一页面并发的其它请求全部排队。

依赖全部从构造函数注入：`db`（绑定 / 范围状态 / 发现修复状态）、`llm`（发现抽取）、
`build_workspace` / `cleanup_workspace` / `inject_build_skills` / `run_shell_stream`
（统一工作区与 CLI 通道）、`ledger_review_signature`（契约修订签名）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import subprocess
import time

from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from .code_review import (
    REVIEW_STAGE_ID,
    build_review_scope_items,
    collect_review_changes,
    review_scope_signature,
)
from .repo_state import local_dir
from .stage_constants import decision_text_matches

logger = logging.getLogger(__name__)

# 评审范围采集结果的进程内短缓存（仅 with_diff=False 的范围解析，不含完整 diff）。
#
# 为什么要它：点一次需求卡片会走两条链路各自采一遍 git ——
#   1. `GET /api/stages` 里 review 阶段的「评审范围 4 要素」待确认项；
#   2. `GET /api/requirements/{id}/review-scope`（卡片上"会被评审什么"的透明展示）。
# 两条链路都调 collect_review_changes（同步 git 子进程），本机实测每遍 200~500ms，
# 而第 1 条在首屏关键路径上 → 点击体感"卡半秒"，CPU 也被白跑一遍。
#
# 安全边界：缓存条目带「绑定签名 + 需求名」的指纹，命中前逐字比对——换分支 / 改本地路径 /
# 增删绑定 / 需求改名任一发生即失配重采，用户不会拿到过期范围。TTL 只兜「同一份绑定下
# 新提交还没被看到」这种天然漂移，20 秒远小于人改绑定的操作节奏。
REVIEW_SCOPE_TTL_SECONDS = 20.0
REVIEW_SCOPE_CACHE: Dict[tuple, tuple] = {}
REVIEW_SCOPE_CACHE_MAX = 64


def review_scope_fingerprint(binds: List[dict], req_name: Optional[str]) -> str:
    """绑定 + 需求名的稳定指纹：任何一项变化都视为范围变更，缓存立即失效。"""
    return repr([
        (b.get("id"), b.get("local_path"), b.get("branch"), b.get("name")) for b in binds
    ] + [req_name])


class ReviewService:
    """review 阶段：评审范围、静态发现、单条修复。"""

    def __init__(self, db=None, llm=None, build_workspace: Optional[Callable] = None,
                 cleanup_workspace: Optional[Callable] = None,
                 inject_build_skills: Optional[Callable] = None,
                 run_shell_stream: Optional[Callable] = None,
                 ledger_review_signature: Optional[Callable] = None,
                 finding_fix_prompt: Optional[Callable] = None,
                 capture_scope_diff: Optional[Callable] = None,
                 snapshot_scope_baseline: Optional[Callable] = None,
                 verify_finding_ref: Optional[Callable] = None,
                 parse_findings_json: Optional[Callable] = None):
        self._db = db
        self._llm = llm
        self._build_workspace = build_workspace
        self._cleanup_workspace = cleanup_workspace
        self._inject_build_skills = inject_build_skills
        self._run_shell_stream = run_shell_stream
        self._ledger_review_signature = ledger_review_signature
        # 这三项是「纯函数但可能被替换」的接缝：运维/测试会用实例级替换改提示词或
        # 范围校验行为（见 tests/test_review_adopt_fix.py），故同样从构造参数进。
        self._fix_prompt = finding_fix_prompt or ReviewService.finding_fix_prompt
        self._capture = capture_scope_diff or ReviewService.capture_scope_diff
        self._snapshot_baseline = (snapshot_scope_baseline
                                   or ReviewService.snapshot_scope_baseline)
        self._verify_finding_ref = verify_finding_ref or ReviewService.verify_finding_ref
        self._parse_findings = parse_findings_json or ReviewService.parse_findings_json

    # ============ 评审范围（review 阶段：4 个待确认事项） ============
    async def collect_review_scope(self, requirement_id: str,
                                   with_diff: bool = False,
                                   codebase_id: str = None) -> List[tuple]:
        """读需求绑定的代码库 → 逐库采集评审范围。返回 [(binding, collected), ...]。

        无可用绑定时返回 []；单个库采集失败时该库 collected.ok=False（由调用方决定
        是报错还是展示）。binding 携带 name / local_path，collected 追加 repo_name。

        codebase_id：前端选中单一「系统」时传入，仅采集该代码库（控制评审扫描范围）；
        为 None 时遍历全部绑定（兼容旧行为与「全部」汇总视图）。

        不带 diff 的采集走 20 秒进程内缓存：同一需求的两条展示链路只跑一次 git。
        带 diff 的预览接口不缓存——diff 体积大，且它本就是"点一次采一次"的一次性动作。
        """
        binds = await self._db.list_codebase_bindings(requirement_id)
        if codebase_id:
            binds = [b for b in binds if b.get("id") == codebase_id]
        # 判空必须走 local_dir：`Path("")` 等于当前目录，会把「未填本地路径」当成
        # 「代码就在进程工作目录」，进而拿 forge 自己的源码去采评审范围。
        valid = [b for b in binds if local_dir(b.get("local_path"))]
        if not valid:
            return []
        requirement = await self._db.get_requirement(requirement_id)
        req_name = requirement.get("name") if isinstance(requirement, dict) else None

        cache_key = (requirement_id, codebase_id or "", bool(with_diff))
        fingerprint = review_scope_fingerprint(valid, req_name)
        if not with_diff:
            hit = REVIEW_SCOPE_CACHE.get(cache_key)
            if hit and hit[0] > time.time() and hit[1] == fingerprint:
                # 浅拷贝返回：调用方可自由增改字段，不会污染缓存里的那份
                return [(dict(b), dict(c)) for b, c in hit[2]]

        pairs = []
        for b in valid:
            # 必须放线程池：collect_review_changes 内部是一串同步 git 子进程
            # （rev-parse / log / diff），直接在协程里调用会把整个事件循环钉住
            # 200~500ms —— 此时**同一页面并发的其它请求**全部跟着排队。
            collected = await asyncio.to_thread(
                collect_review_changes, str(local_dir(b.get("local_path"))), b.get("branch"),
                requirement_name=req_name, with_diff=with_diff)
            collected["repo_name"] = b.get("name")
            pairs.append((b, collected))
        if not with_diff:
            if len(REVIEW_SCOPE_CACHE) >= REVIEW_SCOPE_CACHE_MAX:
                now = time.time()
                for k in [k for k, v in REVIEW_SCOPE_CACHE.items() if v[0] <= now]:
                    REVIEW_SCOPE_CACHE.pop(k, None)
                if len(REVIEW_SCOPE_CACHE) >= REVIEW_SCOPE_CACHE_MAX:
                    REVIEW_SCOPE_CACHE.clear()
            REVIEW_SCOPE_CACHE[cache_key] = (
                time.time() + REVIEW_SCOPE_TTL_SECONDS, fingerprint,
                [(dict(b), dict(c)) for b, c in pairs])
        return pairs

    async def review_scope_stage_items(self, requirement_id: str,
                                        codebase_id: str = None) -> List[Dict[str, Any]]:
        """review 阶段的「评审范围待确认事项」列表（含各事项确认状态）。

        无可用代码库绑定 / 全部采集失败时返回 []（此时由运行门禁报采集失败）。
        签名与已确认状态不一致（绑定被改 / 需求名变化）→ 自动重置为全部未确认。
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        collecteds = [c for _, c in pairs if c.get("ok")]
        if not collecteds:
            return []
        items, _ = await self.resolve_review_scope_items(requirement_id, collecteds,
                                                         codebase_id=codebase_id)
        return items

    async def resolve_review_scope_items(self, requirement_id: str,
                                         collecteds: List[Dict[str, Any]],
                                         codebase_id: str = None) -> Tuple[list, dict]:
        """解析**某系统**的评审范围待确认事项 + 逐项确认状态（签名不一致时自动重置）。

        返回 (items, state)：items 每项带 confirmed / confirmation / confirmed_at；
        state 为持久化的确认状态（signature + items + confirmed_at）。

        签名与事项建议值都按**生效值**派生（先把用户已确认的自定义时间窗 / 关键字
        应用到采集结果）：自动值的 `until` 就是「今天」，签名若按自动值算，用户钉住的
        窗口第二天就会因签名漂移被整包重置，重跑静默回退自动值——「编辑后重跑生效」
        也就无从谈起（2026-12-22 用户要求范围参数可编辑，编辑必须能活过第二天）。
        """
        st = await self._db.get_review_scope_state(requirement_id, codebase_id) or {}
        effective = await asyncio.to_thread(
            self.apply_confirmed_scope_overrides, collecteds, st, with_diff=False)
        items = build_review_scope_items(effective)
        sig = review_scope_signature(effective)
        # 跨系统交互契约台账签名：台账里与本系统相关的条目若被修订（版本变化）/ 新增 /
        # 争议，说明本系统的「被评审对象边界」已经变了——已确认的评审范围必须重新确认，
        # 否则用户拿着旧范围确认去评审按新契约改过的代码。
        try:
            ledger_sig = (await self._ledger_review_signature(requirement_id, codebase_id)
                          if callable(self._ledger_review_signature) else "")
        except Exception as e:
            logger.warning(f"计算交互契约签名失败（按无台账处理）: {e}")
            ledger_sig = ""
        if st.get("signature") != sig or (st.get("ledger_sig") or "") != (ledger_sig or ""):
            # 历史数据兼容：旧版签名按**自动值**算（自定义值重采失败时静默回退自动值），
            # 而新口径按**生效值**算。若旧签名 == 自动值签名、台账签名未变、且用户确曾填过
            # 自定义值，这只是口径修正而非绑定漂移——只更新签名，保留确认与自定义值，
            # 否则重置会把用户填的时间窗/关键字清空，重跑又退回旧自动范围。
            auto_sig = review_scope_signature(collecteds)
            has_custom = any(
                (rec.get("confirmation") or "").strip()
                for rec in (st.get("items") or {}).values()
                if isinstance(rec, dict))
            if (st.get("signature") == auto_sig
                    and (st.get("ledger_sig") or "") == (ledger_sig or "")
                    and has_custom):
                st = {**st, "signature": sig}
            else:
                # 范围已变（换分支 / 换路径 / 改需求名 / 交互契约修订）→ 旧确认全部作废。
                # 时间窗漂移不再触发重置：签名按生效值算，用户钉住的窗口不随「今天」变。
                # stale_reason 供看板明确说明「为什么确认失效」，而不是静默变回未确认。
                stale_reason = ""
                if st.get("signature") and st.get("signature") != sig:
                    stale_reason = "代码库绑定（本地路径 / 分支 / 代码库）、需求名称或评审范围参数已变更"
                if (st.get("signature") and (st.get("ledger_sig") or "") != (ledger_sig or "")):
                    stale_reason = ("交互契约台账已修订" if not stale_reason
                                    else stale_reason + "，且交互契约台账已修订")
                st = {"signature": sig, "ledger_sig": ledger_sig, "items": {}, "confirmed_at": None}
                if stale_reason:
                    st["stale_reason"] = stale_reason
            await self._db.save_review_scope_state(requirement_id, st, codebase_id)
        confirmed_map = st.get("items") or {}
        keys = set()
        for it in items:
            keys.add(it["scope_key"])
            rec = confirmed_map.get(it["scope_key"]) or {}
            it["confirmed"] = bool(rec.get("confirmed_at"))
            it["confirmation"] = rec.get("confirmation") or ""
            it["confirmed_at"] = rec.get("confirmed_at")
        all_confirmed = bool(keys) and all(
            (confirmed_map.get(k) or {}).get("confirmed_at") for k in keys)
        st["all_confirmed"] = all_confirmed
        return items, st

    def apply_confirmed_scope_overrides(self, collecteds: List[Dict[str, Any]],
                                        scope_state: Dict[str, Any],
                                        with_diff: bool = True) -> List[Dict[str, Any]]:
        """用用户在「确认事项」中填入的自定义值覆盖自动解析值，重新采集被评审对象。

        仅当用户确认时填了自定义值（提交记录匹配关键字 / 代码时间范围）才覆盖；
        留空则沿用自动建议值。idx 与 scope_key 的 `<库序号>` 一致（collecteds 已是
        ok 过滤后的有序列表），故按位置映射。`with_diff=False` 供展示 / 签名派生等
        不需要 diff 文本的路径使用（省一次大 diff 拼接）。
        """
        confirmed_map = scope_state.get("items") or {}
        out: List[Dict[str, Any]] = []
        for idx, c in enumerate(collecteds):
            kw_rec = confirmed_map.get(f"{idx}:keywords") or {}
            tr_rec = confirmed_map.get(f"{idx}:time_range") or {}
            kw_val = (kw_rec.get("confirmation") or "").strip()
            tr_val = (tr_rec.get("confirmation") or "").strip()
            kwargs: Dict[str, Any] = {}
            if kw_val:
                # 支持「、」/ 英文逗号 / 空白多分隔符
                kws = [k.strip() for k in re.split(r"[、,\s]+", kw_val) if k.strip()]
                kwargs["keywords_override"] = kws
            if tr_val:
                m = re.match(r"(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})", tr_val)
                if m:
                    kwargs["since_override"] = m.group(1)
                    kwargs["until_override"] = m.group(2)
            if kwargs:
                # allow_empty=True：用户显式指定的时间窗 / 关键字命中 0 提交是合法空范围，
                # 必须如实返回 0 提交，绝不能回退到自动范围（2026-12-22 实测不生效根因）。
                re_c = collect_review_changes(
                    c["repo"], c["branch"],
                    requirement_name=c.get("requirement_name"),
                    with_diff=with_diff, allow_empty=True, **kwargs)
                if re_c.get("ok"):
                    # 重采结果没有绑定名：保留原库名，界面按系统展示时不能丢
                    re_c["repo_name"] = c.get("repo_name")
                    out.append(re_c)
                    continue
                # 重采真失败（路径/分支/git 异常）不再静默回退到旧的自动范围：
                # 否则用户填了自定义值、界面也显示已确认，重跑却按旧范围执行且无任何提示。
                raise ValueError(
                    f"自定义评审范围重采失败（{c.get('repo_name') or c['repo']}）："
                    f"{re_c.get('message') or re_c.get('error') or '未知原因'}"
                )
            out.append(c)
        return out

    @staticmethod
    def _scope_repo_view(c: Dict[str, Any]) -> Dict[str, Any]:
        """单库评审范围对外视图（/api/review-scope 与前置条件共享同一字段口径）。"""
        return {
            "name": c.get("repo_name"), "local_path": c.get("repo"),
            "branch": c.get("branch"), "ok": True,
            "mode": c.get("scope_mode"),
            "since": c.get("since"), "until": c.get("until"),
            "requirement_name": c.get("requirement_name"),
            "keywords": c.get("keywords"),
            "total_commits": c.get("total_commits"),
            "matched_commits": c.get("matched_commits"),
            "excluded_commits": c.get("excluded_commits"),
            "commit_count": c.get("commit_count"),
            "file_count": c.get("file_count"),
            "insertions": c.get("insertions"),
            "deletions": c.get("deletions"),
            "truncated": c.get("truncated"),
            "commits": c.get("commits"),
            "files": c.get("files"),
        }

    async def review_scope_snapshot(self, requirement_id: str,
                                    codebase_id: str = None) -> Dict[str, Any]:
        """评审范围前置条件快照（看板 / 接口单一判据源）。

        评审范围是 review 阶段的**前置条件**（独立于阶段产出文档），不混入
        pending_items / confirmed_items。state 取值：
          no_codebase   —— 尚未绑定可用的代码库
          collect_failed—— 所有绑定都采集失败
          unconfirmed   —— 已采集待确认（含用户刚调整参数后的「待确认」）
          stale         —— 绑定 / 需求名 / 交互契约变更导致原确认失效，需重新确认
          tuning_error  —— 自定义范围参数重采失败，需调整参数
          confirmed     —— 已人工确认并锁定，运行评审按此范围采集
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        if not pairs:
            return {"ok": False, "reason": "no_codebase", "state": "no_codebase",
                    "message": "尚未绑定可用的代码库（需填写本地路径并指向 git 仓库）。",
                    "repos": [], "items": [], "confirmed": False,
                    "confirmed_at": None, "total_commit_count": 0,
                    "stale_reason": "", "adjusted": False, "scope_error": None}
        collecteds: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        for b, collected in pairs:
            if collected.get("ok"):
                collecteds.append(collected)
            else:
                failed.append({"name": b.get("name"), "local_path": b.get("local_path"),
                               "branch": b.get("branch"), "ok": False,
                               "error": collected.get("error"),
                               "message": collected.get("message")})
        if not collecteds:
            msg = next((f.get("message") for f in failed if f.get("message")),
                       "代码采集失败")
            return {"ok": False, "reason": "collect_failed", "state": "collect_failed",
                    "message": msg, "repos": failed, "items": [],
                    "confirmed": False, "confirmed_at": None,
                    "total_commit_count": 0, "stale_reason": "",
                    "adjusted": False, "scope_error": None}
        items, scope_state = await self.resolve_review_scope_items(
            requirement_id, collecteds, codebase_id=codebase_id)
        scope_error = None
        try:
            effective = await asyncio.to_thread(
                self.apply_confirmed_scope_overrides,
                collecteds, scope_state, with_diff=False)
        except ValueError as e:
            scope_error = str(e)
            effective = collecteds
        repos = [self._scope_repo_view(c) for c in effective]
        repos.extend(failed)
        confirmed = bool(scope_state.get("all_confirmed"))
        stale_reason = (scope_state.get("stale_reason") or "").strip()
        adjusted = bool(scope_state.get("adjusted"))
        if scope_error:
            state = "tuning_error"
        elif confirmed:
            state = "confirmed"
        elif stale_reason:
            state = "stale"
        else:
            state = "unconfirmed"
        return {
            "ok": True, "reason": "", "state": state, "message": "",
            "repos": repos, "items": items,
            "confirmed": confirmed,
            "confirmed_at": scope_state.get("confirmed_at"),
            "stale_reason": stale_reason, "adjusted": adjusted,
            "scope_error": scope_error,
            "total_commit_count": sum(
                int(r.get("commit_count") or 0) for r in repos if r.get("ok")),
        }

    async def edit_review_scope_item(self, requirement_id: str, scope_key: str,
                                     item_text: str, value: str = "",
                                     codebase_id: str = None) -> Dict[str, Any]:
        """调整评审范围参数（时间窗 / 匹配关键字）：立即重采预览，但**不记确认**。

        前置条件的分量来自「明确的一次人工确认」：调参后范围已变，必须重新点
        「确认此范围」才放行运行；此前所有确认记录一并清空（保留各自自定义值）。
        分支 / 本地路径由代码库绑定派生，不允许在这里伪编辑。
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        collecteds = [c for _, c in pairs if c.get("ok")]
        if not collecteds:
            raise ValueError("尚未绑定可用的代码库，无法编辑评审范围")
        items, st = await self.resolve_review_scope_items(
            requirement_id, collecteds, codebase_id=codebase_id)
        target = next((it for it in items if it["scope_key"] == scope_key), None)
        if target is None or (item_text and not decision_text_matches(target["text"], item_text)):
            raise ValueError(f"未找到评审范围待确认项：{item_text or scope_key}")
        val = (value or "").strip()
        if scope_key.endswith(":branch") or scope_key.endswith(":local_path"):
            if val:
                raise ValueError("代码分支与本地路径由代码库绑定决定，请在「代码库」绑定中修改")
        if scope_key.endswith(":time_range") and val and \
                not re.match(r"^\d{4}-\d{2}-\d{2}\s*~\s*\d{4}-\d{2}-\d{2}$", val):
            raise ValueError("时间窗格式应为：YYYY-MM-DD ~ YYYY-MM-DD（如 2024-01-01 ~ 2026-12-31）")
        items_map: Dict[str, Any] = {}
        for it in items:
            k = it["scope_key"]
            rec = dict((st.get("items") or {}).get(k) or {})
            # 范围变了 → 之前的人工确认全部失效，需重新整体确认
            rec.pop("confirmed_at", None)
            if k == scope_key:
                if val:
                    rec["confirmation"] = val
                else:
                    rec.pop("confirmation", None)
            items_map[k] = rec
        candidate = {**st, "items": items_map, "confirmed_at": None,
                     "all_confirmed": False, "adjusted": bool(val)}
        candidate.pop("stale_reason", None)
        effective = await asyncio.to_thread(
            self.apply_confirmed_scope_overrides,
            collecteds, candidate, with_diff=False)
        candidate["signature"] = review_scope_signature(effective)
        await self._db.save_review_scope_state(requirement_id, candidate, codebase_id)
        return {
            "stage": REVIEW_STAGE_ID, "item": target["text"], "scope_key": scope_key,
            "edited_value": val, "reconfirmed": False, "all_confirmed": False,
            "codebase_id": codebase_id or "",
            "note": "参数已更新，需重新确认评审范围后才生效",
            "effective": [{
                "since": c.get("since"), "until": c.get("until"),
                "keywords": c.get("keywords"),
                "total_commits": c.get("total_commits"),
                "matched_commits": c.get("matched_commits"),
                "commit_count": c.get("commit_count"),
            } for c in effective],
        }

    async def confirm_all_review_scope(self, requirement_id: str,
                                       codebase_id: str = None) -> Dict[str, Any]:
        """一次性确认（锁定）当前评审范围全部要素。

        确认前先验证自定义参数能成功重采（避免确认一个无法生效的范围）；
        成功后写入 signature（按生效值派生）并清除 stale/adjusted 痕迹。
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        collecteds = [c for _, c in pairs if c.get("ok")]
        if not collecteds:
            raise ValueError("尚未绑定可用的代码库（需填写本地路径并指向 git 仓库）。")
        items, scope_state = await self.resolve_review_scope_items(
            requirement_id, collecteds, codebase_id=codebase_id)
        now = datetime.now().isoformat()
        conf = dict(scope_state.get("items") or {})
        for it in items:
            rec = dict(conf.get(it["scope_key"]) or {})
            rec["confirmed_at"] = rec.get("confirmed_at") or now
            rec.setdefault("confirmation", "")
            conf[it["scope_key"]] = rec
        scope_state["items"] = conf
        scope_state["confirmed_at"] = now
        scope_state["all_confirmed"] = True
        scope_state.pop("stale_reason", None)
        scope_state.pop("adjusted", None)
        effective = await asyncio.to_thread(
            self.apply_confirmed_scope_overrides,
            collecteds, scope_state, with_diff=False)
        scope_state["signature"] = review_scope_signature(effective)
        await self._db.save_review_scope_state(requirement_id, scope_state, codebase_id)
        return {"success": True, "confirmed": True, "confirmed_at": now,
                "codebase_id": codebase_id or None, "items": items,
                "state": "confirmed"}

    # ---- 评审发现抽取 + 逐条范围受限修复 ----
    def _cli_provider(self) -> Optional[dict]:
        """从当前生效的供应商配置里找 `claude_cli` 供应商（不写死名字）。

        优先遍历 `providers` 表 / providers.yaml 的全部供应商；找不到时兼容旧名
        `claude_litellm`（测试桩也常只提供 get_provider）。
        """
        providers = getattr(self._llm, "providers", None)
        if isinstance(providers, dict):
            for p in providers.values():
                if isinstance(p, dict) and p.get("type") == "claude_cli":
                    return p
        try:
            p = self._llm.get_provider("claude_litellm")
        except (KeyError, AttributeError):
            return None
        return p if p and p.get("type") == "claude_cli" else None

    async def extract_static_findings(self, review_content: str,
                                      provider: Optional[str] = None) -> List[Dict[str, Any]]:
        """从评审报告中**只**抽取「静态审查」子阶段产出的问题清单（四维：安全 / 健壮性 /
        性能 / 架构），结构化为发现列表；不抽取业务逻辑审查的阻塞项。

        返回每条发现：{id(序号), severity, category, file, line, description, impact,
        suggestion}；静态审查结论为「已核查未见异常 / 无问题」时返回 []。
        id 为抽取时的 1-based 序号，作为本版本（content_hash）内的稳定引用键。
        """
        prompt = (
            "你是一名代码评审发现提取器。下面是一份软件评审报告（含「静态审查」与「业务逻辑审查」"
            "两个子阶段）。请**仅**提取「静态审查」子阶段里「静态审查问题清单（汇总）」中的条目"
            "（维度限定：安全 / 健壮性 / 性能 / 架构），**不要**提取「业务逻辑审查」子阶段的阻塞项。\n\n"
            "对每条发现问题，输出一个 JSON 对象，字段必须严格为：\n"
            "  - severity: 严重度，取值之一：阻塞 / 严重 / 一般 / 建议\n"
            "  - category: 维度，取值之一：安全 / 健壮性 / 性能 / 架构\n"
            "  - file: 涉及的真实文件路径（若报告中未指明则填空串 \"\"）\n"
            "  - line: 行号或方法名（若未指明则填空串 \"\"）\n"
            "  - description: 问题描述（精炼）\n"
            "  - impact: 影响\n"
            "  - suggestion: 修改建议（可执行）\n\n"
            "**输出要求**：只输出一个 JSON 数组（不要任何额外文字、不要 markdown 代码块围栏），"
            "例如 [{\"severity\":\"一般\",\"category\":\"健壮性\",...}, ...]。"
            "若静态审查问题清单为空或明确标注「已核查未见异常 / 无问题」，输出空数组 []。\n\n"
            "==== 评审报告开始 ====\n"
            f"{review_content}\n"
            "==== 评审报告结束 ===="
        )
        raw = ""
        try:
            async for ev in self._llm.run_agent_stream(
                "static_reviewer", prompt, provider=provider,
                system_prompt_override=(
                    "你是结构化 JSON 提取器。严格只输出 JSON 数组，不要任何解释或代码块围栏。"
                ),
            ):
                if isinstance(ev, dict) and ev.get("type") == "content":
                    raw += ev.get("text", "")
                elif isinstance(ev, str):
                    raw += ev
        except Exception as e:  # 抽取失败不致命：返回空，前端提示稍后重试
            logger.error(f"抽取静态审查发现失败: {e}", exc_info=True)
            return []
        return self._parse_findings(raw)

    @staticmethod
    def parse_findings_json(raw: str) -> List[Dict[str, Any]]:
        """从模型原始输出中解析 JSON 数组（容忍代码块围栏 / 前后冗余文字）。"""
        if not raw:
            return []
        s = raw.strip()
        # 去掉可能的 ```json ... ``` 围栏
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        # 截取第一个 [ 到最后一个 ] 之间的内容
        a, b = s.find("["), s.rfind("]")
        if a == -1 or b == -1 or b < a:
            return []
        s = s[a:b + 1]
        try:
            arr = json.loads(s)
        except json.JSONDecodeError:
            return []
        if not isinstance(arr, list):
            return []
        out: List[Dict[str, Any]] = []
        for i, item in enumerate(arr, start=1):
            if not isinstance(item, dict):
                continue
            out.append({
                "id": str(i),
                "severity": str(item.get("severity", "")).strip(),
                "category": str(item.get("category", "")).strip(),
                "file": str(item.get("file", "") or "").strip(),
                "line": str(item.get("line", "") or "").strip(),
                "description": str(item.get("description", "") or "").strip(),
                "impact": str(item.get("impact", "") or "").strip(),
                "suggestion": str(item.get("suggestion", "") or "").strip(),
                "fix_status": "pending",
                "fix_diff": "",
                "fix_error": "",
                "fix_at": "",
            })
        return out

    @staticmethod
    def verify_finding_ref(finding: Dict[str, Any],
                           bindings: List[Dict[str, Any]]) -> Tuple[bool, str]:
        """确定性校验评审发现的 `file` / `line` 是否落在绑定代码库的真实文件内。

        发现抽取是 LLM 输出 JSON，路径 / 行号可能臆造；而 `run_finding_fix` 会拿
        `file` 当「只许改这一个文件」的范围约束，假路径会污染自动修复。这里不判
        语义真伪，只做存在性校验（文件存在 + 行号不越界），与正文代码引用判据互补。
        """
        raw_file = str(finding.get("file") or "").strip()
        if not raw_file:
            return False, "报告未指明真实文件路径，无法做范围受限修复"
        roots = [r for r in (local_dir(b.get("local_path")) for b in (bindings or [])) if r]
        if not roots:
            return False, "没有可用的绑定代码库，无法核验发现中的文件路径"

        p = Path(raw_file)
        fp: Optional[Path] = None
        if p.is_absolute() and p.is_file():
            # 绝对路径也必须落在某个绑定仓库内：只判 `is_file()` 会让报告里指向
            # 仓库外真实文件（如 /etc/hosts、~/.ssh/*）的发现通过校验并进入自动
            # 修复——「只许改这一个文件」的范围约束反而成了精确打击任意文件。
            resolved = p.resolve()
            if any(resolved.is_relative_to(r.resolve()) for r in roots):
                fp = p
        if fp is None:
            rel = raw_file.replace("\\", "/").lstrip("/")
            for root in roots:
                cand = root / rel
                if cand.is_file():
                    fp = cand
                    break
            if fp is None:
                # 报告常省略仓库前缀（如 `src/main/.../A.java`），按路径后缀匹配
                tail = rel.split("/")[-1]
                for root in roots:
                    for cand in root.rglob(tail):
                        if cand.is_file() and cand.as_posix().endswith(rel):
                            fp = cand
                            break
                    if fp is not None:
                        break
        if fp is None:
            return False, f"发现中的文件路径在绑定代码库中不存在：{raw_file}"

        line = str(finding.get("line") or "").strip()
        m = re.fullmatch(r"(\d+)", line)
        if m:
            try:
                with fp.open("r", encoding="utf-8", errors="replace") as f:
                    total = sum(1 for _ in f)
            except OSError:
                total = 0
            n = int(m.group(1))
            if total and n > total:
                return False, f"发现中的行号 {n} 超出文件实际行数 {total}：{raw_file}"
        return True, ""

    @classmethod
    def verify_findings(cls, findings: List[Dict[str, Any]],
                        bindings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """给每条发现标注 `unverified` / `unverified_reason`（原字段不变）。"""
        out = []
        for f in findings or []:
            ok, reason = cls.verify_finding_ref(f or {}, bindings)
            item = dict(f or {})
            item["unverified"] = not ok
            item["unverified_reason"] = "" if ok else reason
            out.append(item)
        return out

    @staticmethod
    def finding_fix_prompt(finding: Dict[str, Any], ws_file: str,
                           link_mapping: Dict[str, str]) -> str:
        """构造**严格范围受限**的修复提示：只修这一条发现、只动它涉及的文件。"""
        mapping_lines = "\n".join(f"- `./{name}/` → 真实路径 `{real}`"
                                 for name, real in link_mapping.items())
        return (
            "你是一名资深的代码修复工程师。下面给你**单独一条**代码评审发现，请你**只修复这一条发现**。\n\n"
            "# 严格范围约束（最高优先级，务必遵守）\n"
            f"- 只能修改该发现涉及的真实文件：工作区下的 `{ws_file}`（统一工作区用符号链接映射真实代码库，"
            "修改会直接写回真实路径）。\n"
            "- **严禁**修改其它任何文件；**严禁**超出该发现范围的代码改动"
            "（不要顺手重构 / 优化 / 格式化 / 重命名 / 调整无关逻辑）。\n"
            "- 若修复该发现确需改动其它文件才能成立，请**立即停止修改**，在回复中说明原因与建议，"
            "不要擅自扩大范围。\n"
            "- 只在确有必要时做最小必要改动；不要为了「看起来整洁」而改动无关代码。\n\n"
            "# 该评审发现\n"
            f"- 类别：{finding.get('category', '')}\n"
            f"- 严重度：{finding.get('severity', '')}\n"
            f"- 文件（真实路径）：{finding.get('file', '') or '（报告未指明）'}\n"
            f"- 行号 / 方法：{finding.get('line', '') or '（未指明）'}\n"
            f"- 问题描述：{finding.get('description', '')}\n"
            f"- 影响：{finding.get('impact', '')}\n"
            f"- 修改建议：{finding.get('suggestion', '')}\n\n"
            "# 代码库目录结构（统一工作区）\n"
            f"{mapping_lines}\n\n"
            "请直接动手修复（Edit 工具编辑文件，必要时 Read / Grep 辅助定位）。修复完成后，"
            "用一段简短说明：改了什么、是否严格限定在该文件 / 该发现范围内。"
            "所有修改通过符号链接直接写回真实代码库；不要执行 git commit / push。"
        )

    @staticmethod
    def _git_changed_files(real: str) -> List[str]:
        """列出工作树相对 HEAD 的全部变动文件（含未跟踪），保留中文路径。

        必须 `-z` + `core.quotepath=false`：默认 porcelain 会把中文路径转义成
        `"\\344\\270\\255..."`，与 finding 里的真实路径比对必然失败。
        """
        base = ["git", "-C", real, "-c", "core.quotepath=false"]
        name_res = subprocess.run(
            base + ["diff", "--name-only", "-z", "HEAD"],
            capture_output=True, timeout=60)
        status_res = subprocess.run(
            base + ["status", "--porcelain", "-z"],
            capture_output=True, timeout=60)
        names = [n for n in name_res.stdout.decode("utf-8", "replace").split("\0") if n]
        seen = set(names)
        parts = [p for p in status_res.stdout.decode("utf-8", "replace").split("\0") if p]
        i = 0
        while i < len(parts):
            entry = parts[i]
            code, fpath = entry[:2], entry[3:]
            i += 1
            # -z 格式下重命名 / 复制后紧跟原路径一项，取新路径即可
            if "R" in code or "C" in code:
                i += 1
            if not fpath or fpath in seen:
                continue
            seen.add(fpath)
            names.append(fpath)
        return names

    @staticmethod
    def _file_digest(path: Path) -> str:
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return ""

    @staticmethod
    def snapshot_scope_baseline(link_mapping: Dict[str, str]) -> Dict[str, Dict[str, str]]:
        """修复前拍工作树变动快照 `{real: {相对路径: sha256}}`。

        Build 阶段本身就会留下未提交改动；若不先拍基线、直接拿 `diff HEAD` 判越界，
        所有预存改动都会被算成本次修复的 `extra_files`，范围校验永远误报。
        """
        out: Dict[str, Dict[str, str]] = {}
        for real in link_mapping.values():
            if not Path(real).is_dir():
                continue
            try:
                names = ReviewService._git_changed_files(real)
            except Exception as e:  # 快照失败不阻断修复，退化为旧的全量口径
                logger.warning("采集修复前基线失败（%s）: %s", real, e)
                continue
            out[real] = {n: ReviewService._file_digest(Path(real) / n) for n in names}
        return out

    @staticmethod
    def capture_scope_diff(link_mapping: Dict[str, str], finding_file: str,
                           baseline: Optional[Dict[str, Dict[str, str]]] = None
                           ) -> Dict[str, Any]:
        """修复后捕获实际 diff，校验范围：仅统计 finding 涉及文件的改动，并列出来改文件。

        返回 {diff, changed_files, extra_files, scope_ok}：scope_ok=False 表示出现了
        超出该发现文件的改动（范围外泄露），前端 / 调用方据此警示。

        `baseline`：修复前 :func:`snapshot_scope_baseline` 的快照。给了就只认「相对基线
        新增或内容变化」的文件，避免把 Build 阶段遗留下来的未提交改动算成越界；
        不传时保持历史行为（全量工作树改动），兼容旧覆写入口。
        """
        changed_files: List[str] = []
        extra_files: List[str] = []
        diff_parts: List[str] = []
        scope_ok = True
        target = (finding_file or "").strip()
        for real in link_mapping.values():
            if not Path(real).is_dir():
                continue
            try:
                names = ReviewService._git_changed_files(real)
            except Exception as e:
                logger.warning(f"捕获 diff 失败（{real}）: {e}")
                continue
            before = (baseline or {}).get(real)
            if before is not None:
                # 差集：新增文件 / 内容相对基线发生变化的文件才算本次修复引入
                names = [n for n in names
                         if n not in before or before[n] != ReviewService._file_digest(Path(real) / n)]
            if not names:
                continue
            for n in names:
                full = str(Path(real) / n)
                changed_files.append(full)
                # 范围判定：该改动文件是否就等于发现涉及的文件（前缀匹配，容忍相对/绝对路径差异）
                if target and (full == target or full.endswith("/" + target.lstrip("/")) or target.endswith("/" + n)):
                    try:
                        d = subprocess.run(
                            ["git", "-C", real, "-c", "core.quotepath=false",
                             "diff", "HEAD", "--", n],
                            capture_output=True, text=True, timeout=120)
                        diff_parts.append(f"# 文件：{full}\n{d.stdout or '(新增文件，无 diff 文本)'}")
                    except Exception:
                        diff_parts.append(f"# 文件：{full}\n(捕获 diff 失败)")
                else:
                    extra_files.append(full)
                    scope_ok = False
        return {
            "diff": "\n\n".join(diff_parts),
            "changed_files": changed_files,
            "extra_files": extra_files,
            "scope_ok": scope_ok,
        }

    async def run_finding_fix(self, requirement_id: str,
                             finding: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        """逐条采纳修复：对单条评审发现，在统一工作区中**严格范围受限**地修改代码。

        仅改该发现涉及的真实文件，禁止超出范围；修复后捕获实际 diff 并落库修复状态。
        产出为结构化事件 dict：{type:'content'|'tool'|'error'|'diff'|'done', ...}。
        """
        binds = await self._db.list_codebase_bindings(requirement_id)
        valid = [cb for cb in binds if local_dir(cb.get("local_path"))]
        if not valid:
            msg = "未绑定可用的代码库，无法修复。请先在「代码库」中绑定本需求的 git 仓库（含本地路径）。"
            yield {"type": "error", "error": msg, "text": msg}
            return
        # 发现出自 LLM JSON，路径 / 行号可能臆造；不通过事实校验不得作为范围约束进入修复
        ref_ok, ref_reason = self._verify_finding_ref(finding, valid)
        if not ref_ok:
            msg = (f"该评审发现未通过代码事实校验，已拒绝自动修复：{ref_reason}。"
                   "请先核对报告里的真实文件路径与行号。")
            yield {"type": "error", "error": msg, "text": msg}
            return
        cli_provider = self._cli_provider()
        if not cli_provider:
            msg = ("未配置任何 `claude_cli` 类型供应商。评审发现采纳修复依赖 "
                   "Claude Code CLI 直连模型，请先在「LLM 配置」中添加并启用该类型供应商。")
            yield {"type": "error", "error": msg, "text": msg}
            return

        finding_file = finding.get("file") or ""
        ctx_doc = (
            "# 代码修复任务上下文\n"
            f"本次只修复一条代码评审发现，涉及文件：{finding_file or '（报告未指明，需你先定位）'}。\n"
            "严格遵守「只改该发现涉及的真实文件、不扩大范围」的约束。\n"
        )
        workspace_path, link_mapping = self._build_workspace(requirement_id, valid, ctx_doc)
        # 把 finding 涉及真实路径映射到工作区相对路径（供 Claude Code 精确定位）
        ws_file = finding_file
        for name, real in link_mapping.items():
            if finding_file and finding_file.startswith(real):
                # 把真实前缀替换为 ./<slug>
                rel = finding_file[len(real):].lstrip("/")
                ws_file = f"./{name}/{rel}" if rel else f"./{name}"
                break
        if callable(self._inject_build_skills):
            self._inject_build_skills(workspace_path, [])
        # 修复前拍工作树基线：Build 遗留的未提交改动不算本次越界（同步 git → to_thread）
        baseline = await asyncio.to_thread(self._snapshot_baseline, link_mapping)
        prompt = self._fix_prompt(finding, ws_file, link_mapping)
        allowed_tools = ["Edit", "Read", "Grep", "Glob", "Write", "Bash"]
        fix_at = datetime.now().isoformat()
        try:
            # 采纳修复复用构建阶段的执行器流式通道。edit_files=True 允许 CLI 在工作区内改码；
            # stage="review" 让「停止」端点能登记并取消对应子进程。
            async for chunk in self._run_shell_stream(
                    "claude", workspace_path, prompt, allowed_tools, cli_provider,
                    cli_provider.get("default_model"), edit_files=True,
                    requirement_id=requirement_id, stage="review"):
                if isinstance(chunk, str):
                    yield {"type": "content", "text": chunk}
                elif isinstance(chunk, dict):
                    # 工具调用事件透传为 tool 类型，便于前端展示进度
                    if chunk.get("type") == "content":
                        yield {"type": "content", "text": chunk.get("text", "")}
                    else:
                        yield {"type": "tool", "text": chunk.get("text", "")}
            # 修复完成：捕获实际 diff 并校验范围。capture 是同步函数（内部串行跑多条
            # git 子进程，单条 timeout 可达 120s），必须走 to_thread——直调会阻塞事件
            # 循环，同进程内所有 SSE 流与 HTTP 请求全部停摆（硬约束：异步禁直调同步子进程）。
            scope = await asyncio.to_thread(self._capture, link_mapping, finding_file,
                                            baseline)
            yield {"type": "diff", "diff": scope.get("diff", ""),
                   "changed_files": scope.get("changed_files", []),
                   "extra_files": scope.get("extra_files", []),
                   "scope_ok": scope.get("scope_ok", True)}
            # 落库修复状态
            await self._db.patch_review_finding(
                requirement_id, str(finding.get("id")),
                {"fix_status": "fixed", "fix_diff": scope.get("diff", ""),
                 "fix_error": "", "fix_at": fix_at,
                 "fix_scope_ok": scope.get("scope_ok", True),
                 "fix_extra_files": scope.get("extra_files", [])})
            yield {"type": "done", "fix_status": "fixed",
                   "scope_ok": scope.get("scope_ok", True),
                   "extra_files": scope.get("extra_files", [])}
        except Exception as e:
            logger.error(f"采纳修复失败（需求 {requirement_id}）: {e}", exc_info=True)
            await self._db.patch_review_finding(
                requirement_id, str(finding.get("id")),
                {"fix_status": "failed", "fix_error": str(e), "fix_at": fix_at})
            # 错误事件同时带 error 与 text：前端主判定用 error，text 用于日志展示；
            # 与 review.py 顶层异常下发的 {"error": ...} 保持同一形态。
            yield {"type": "error", "error": str(e),
                   "text": f"采纳修复失败：{e}"}
        finally:
            if callable(self._cleanup_workspace):
                self._cleanup_workspace(workspace_path)
            yield {"type": "cleanup", "text": "🧹 临时工作区已清理"}

    async def confirm_review_scope_item(self, requirement_id: str, scope_key: str,
                                        item_text: str,
                                        confirmation_input: Optional[str] = None,
                                        codebase_id: str = None) -> Dict[str, Any]:
        """确认 / 重新确认单个「评审范围待确认事项」（支持用户自定义输入）。

        与其它阶段的 confirm_pending_item 同构：建议值可直接采纳（留空），
        「需输入」类事项（时间范围 / 关键字）可填自定义值并留痕。

        codebase_id：确认记录落在对应系统名下（各库分支 / 路径 / 关键字各自确认）。
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        collecteds = [c for _, c in pairs if c.get("ok")]
        if not collecteds:
            raise ValueError("尚未绑定可用的代码库，无法确认评审范围")
        items, st = await self.resolve_review_scope_items(requirement_id, collecteds,
                                                          codebase_id=codebase_id)
        target = next((it for it in items if it["scope_key"] == scope_key), None)
        if target is None or (item_text and not decision_text_matches(target["text"], item_text)):
            raise ValueError(f"未找到评审范围待确认项：{item_text or scope_key}")
        val = (confirmation_input or "").strip()
        if scope_key.endswith(":time_range") and val and \
                not re.match(r"^\d{4}-\d{2}-\d{2}\s*~\s*\d{4}-\d{2}-\d{2}$", val):
            raise ValueError("时间窗格式应为：YYYY-MM-DD ~ YYYY-MM-DD（如 2024-01-01 ~ 2026-12-31）")
        now = datetime.now().isoformat()
        rec = dict((st.get("items") or {}).get(scope_key) or {})
        rec["confirmed_at"] = rec.get("confirmed_at") or now   # 重新确认幂等保持
        if confirmation_input is None:
            pass                                    # 无输入 = 仅确认，不动自定义值
        elif val:
            rec["confirmation"] = val               # 自定义值覆盖自动建议值
        else:
            rec.pop("confirmation", None)           # 留空确认 = 回到自动建议值
        candidate = {**st, "items": {**(st.get("items") or {}), scope_key: rec}}
        candidate.pop("stale_reason", None)
        candidate.pop("adjusted", None)
        keys = {it["scope_key"] for it in items}
        candidate["confirmed_at"] = (candidate.get("confirmed_at") or now) if all(
            (candidate["items"].get(k) or {}).get("confirmed_at") for k in keys) else None
        candidate["all_confirmed"] = bool(candidate.get("confirmed_at"))
        # 签名必须随生效值重算：签名按生效值派生（resolve 同口径），否则刚写入的
        # 自定义值会在下一次 resolve 里被当成「范围漂移」整包重置。
        # 先验证生效值能按自定义参数重采成功，再落库——避免保存一个「显示已确认、
        # 重跑却静默回退自动范围」的无效状态（2026-12-22 实测）。
        effective = await asyncio.to_thread(
            self.apply_confirmed_scope_overrides,
            collecteds, candidate, with_diff=False)
        candidate["signature"] = review_scope_signature(effective)
        await self._db.save_review_scope_state(requirement_id, candidate, codebase_id)
        return {"stage": REVIEW_STAGE_ID, "item": item_text, "scope_key": scope_key,
                "reconfirmed": bool(target.get("confirmed")),
                "confirmation_input": confirmation_input,
                "codebase_id": codebase_id or "",
                "all_confirmed": bool(candidate.get("confirmed_at")),
                "effective": [{
                    "since": c.get("since"), "until": c.get("until"),
                    "keywords": c.get("keywords"),
                    "total_commits": c.get("total_commits"),
                    "matched_commits": c.get("matched_commits"),
                } for c in effective]}
