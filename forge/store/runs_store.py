"""stage_runs 可观测性埋点存储（P0-4 / M1-2）。

一次阶段运行一行，按 ``attempt_no`` 覆盖写三次：
  ① start()      → status=running + planned 配置
  ② 预检拒绝      → status=failed + reason ∈ {ctx_exceeded, eta_exceed}（+ 实际数字）
  ③ 终态          → success/partial/degraded/cancelled/failed + served_by.actual

设计约束（来自诊断报告 P0-4）：
- 写入点必须在 finally 且 `if full:` 之外——本模块只提供存储原语，写入时机由会话层
  （stage_run_manager）保证：会话层是 start/blocked/run_failed/done/error 的收敛点，
  所有终态都会落一行，哪怕零产出（这正是旧实现「跑完却没记录」的根因）。
- 失败率分母**排除**拦截类（ctx_exceeded / eta_exceed / blocked）与 cancelled；
  它们按 reason 单列「被拦截率」。拦截率只用于诊断归因，**不进考核**
  （把阈值调严就能刷高，成为目标必然跑偏）。
- 预算字段（prompt_est / prompt_budget / ctx_limit / max_tokens / served_by.actual）
  的数据源在 P0-5 / P0-6 / P0-8。本轮**留 None 并在 pending_fields 显式标注**，
  绝不编造数字——这是可观测底座，不是猜值填充器。

双后端契约（与 stage_states 一致）：配了 ForgeDB 走 SurrealDB（fail-closed），
否则走本地 JSON 文件。
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .common import norm_mid, parse_records, select_one

logger = logging.getLogger(__name__)

# failure_reason 10 值（运行时 6 + 编排 4）——报告 P0-4 定义，此处为唯一事实源。
FAILURE_REASONS = frozenset({
    "timeout", "cancelled", "nonzero_exit", "parse_miss", "truncated",  # 运行时
    "upstream_error",
    "zero_output", "contract_unmet", "ctx_exceeded", "eta_exceed",      # 编排
})
# 拦截类 reason：落 failed 但不计入失败率分母，单列被拦截率。
INTERCEPT_REASONS = frozenset({"ctx_exceeded", "eta_exceed"})
# 终态 outcome（stage_runs 口径）；success 与七态的 complete 等价。
TERMINAL_OUTCOMES = frozenset({
    "success", "complete", "partial", "degraded", "cancelled", "failed", "blocked",
})
# 本轮尚未接数据源的字段——显式标注，避免把 None 误读成「实测为 0」。
PENDING_FIELDS = (
    "prompt_est", "prompt_budget", "ctx_limit", "max_tokens", "tier",
    "served_by.actual",
)

# 进程重启后遗留的 `running` 记录：后台 asyncio 任务已随进程消失，无法续跑，只能标记
# 「被中断」并由用户决定重跑。**不复用 failure_reason**——那是个 10 值闭集，加值会污染
# 失败归因；用 status/outcome 单独表达，统计口径里也单列（不进失败率分母，也不算成功）。
INTERRUPTED_STATUS = "interrupted"


# 运行结果归一化枚举：把 (status, outcome) 收敛成**单一结论**。
# 与 FAILURE_REASONS 的区别：failure_reason 是「失败归因」（10 值闭集），
# result 是「这次运行整体结论」（成功 / 部分成功 / 降级 / 失败 / 被拦截 / 被中断）。
# 前端上色与文案只认 result，不自行组合 status/outcome（否则又是一套平行口径）。
RUN_RESULTS = (
    "running", "success", "partial", "degraded",
    "failed", "blocked", "cancelled", "interrupted", "unknown",
)


def summarize_run(rec: Dict[str, Any], attempts: int = 1) -> Dict[str, Any]:
    """把一条 stage_runs 记录归一化成「最近一次运行」视图（前端直接可渲染）。

    为什么需要这一层：stage_runs 一直有数据（attempt_no / failure_reason /
    interrupted / 起止时间），但此前只有 /api/run-metrics 用它，前端拿不到 →
    运行失败只剩 3 秒 toast。这里把 (status, outcome) 收敛成单一 result，
    归因文案留给前端，本模块只给事实。

    口径：
    - `interrupted`（进程重启遗留）走 status，**不复用 failure_reason**（10 值闭集不可污染）；
    - `duration_ms` 只在起止时间都在时给值，缺一不给（不猜、不填 0）；
    - `attempts` 由调用方给出（该阶段的尝试条数），不取自单条记录。
    """
    status = str(rec.get("status") or "")
    outcome = str(rec.get("outcome") or "")
    if status == INTERRUPTED_STATUS or outcome == INTERRUPTED_STATUS:
        result = "interrupted"
    elif status == "running":
        result = "running"
    elif status == "blocked" or outcome == "blocked":
        result = "blocked"
    elif outcome in ("success", "complete"):
        result = "success"
    elif outcome == "partial":
        result = "partial"
    elif outcome == "degraded":
        result = "degraded"
    elif outcome == "cancelled" or status == "cancelled":
        result = "cancelled"
    elif outcome == "failed" or status == "error":
        result = "failed"
    else:
        result = "unknown"
    started = rec.get("started_at") or None
    finished = rec.get("finished_at") or None
    duration_ms: Optional[int] = None
    if started and finished:
        try:
            t0 = datetime.fromisoformat(str(started))
            t1 = datetime.fromisoformat(str(finished))
            duration_ms = int((t1 - t0).total_seconds() * 1000)
        except Exception:
            duration_ms = None
    return {
        "result": result,
        "status": status or None,
        "outcome": outcome or None,
        # 归因原值（10 值闭集之一）；中断不带 failure_reason
        "failure_reason": rec.get("failure_reason") or None,
        "reason_detail": rec.get("reason_detail") or None,
        "blocked_type": rec.get("blocked_type") or None,
        "attempt_no": rec.get("attempt_no") or None,
        "attempts": max(1, int(attempts or 1)),
        "started_at": started,
        "finished_at": finished,
        "duration_ms": duration_ms,
    }


def new_attempt_no() -> str:
    """生成 attempt_no（一次 start = 一个）。uuid4 hex 满足 safe_rid 白名单。"""
    import uuid
    return uuid.uuid4().hex


class StageRunStore:
    """stage_runs 存储：SurrealDB / 本地文件二选一，按 attempt_no 覆盖写。"""

    def __init__(self, forge_db=None, state_dir: str = None):
        self.forge_db = forge_db
        self.state_dir = Path(state_dir or (
            Path(os.environ.get("FORGE_STATE_DIR", ""))
            or Path.cwd() / "data" / "stage_runs"))
        if forge_db is None:
            self.state_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _rid(attempt_no: str) -> str:
        return f"stage_runs:{attempt_no}"

    # ---- 覆盖写（三次写同一 attempt_no） ----
    async def upsert_run(self, run: Dict[str, Any]) -> None:
        attempt = run.get("attempt_no")
        if not attempt:
            raise ValueError("upsert_run 缺少 attempt_no")
        if self.forge_db is not None:
            await self.forge_db.ensure_schema()
            data = {k: v for k, v in run.items() if k != "id"}
            await self.forge_db._q(
                "UPSERT $rid CONTENT $data",
                {"rid": self.forge_db._rid_obj(self._rid(attempt)), "data": data},
            )
            return
        (self.state_dir / f"{attempt}.json").write_text(
            json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")

    async def get_run(self, attempt_no: str) -> Optional[Dict[str, Any]]:
        if self.forge_db is not None:
            await self.forge_db.ensure_schema()
            result = await self.forge_db._q(
                "SELECT * FROM $rid", {"rid": self.forge_db._rid_obj(self._rid(attempt_no))})
            return select_one(result)
        p = self.state_dir / f"{attempt_no}.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    async def list_runs(self, requirement_id: str = None,
                        stage: str = None, limit: int = 0) -> List[Dict[str, Any]]:
        """列举运行记录，可按需求 / 阶段过滤。limit>0 时按 started_at 倒序截断。"""
        if self.forge_db is not None:
            await self.forge_db.ensure_schema()
            where, params = [], {}
            if requirement_id:
                where.append("requirement_id = $mid")
                params["mid"] = norm_mid(requirement_id)
            if stage:
                where.append("stage_id = $sid")
                params["sid"] = stage
            clause = (" WHERE " + " AND ".join(where)) if where else ""
            result = await self.forge_db._q(f"SELECT * FROM stage_runs{clause}", params)
            rows = parse_records(result)
        else:
            rows = []
            for p in self.state_dir.glob("*.json"):
                try:
                    rows.append(json.loads(p.read_text(encoding="utf-8")))
                except Exception:
                    continue
            if requirement_id:
                mid = norm_mid(requirement_id)
                rows = [r for r in rows if r.get("requirement_id") in (requirement_id, mid)]
            if stage:
                rows = [r for r in rows if r.get("stage_id") == stage]
        rows.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        return rows[:limit] if limit > 0 else rows

    async def stats(self, requirement_id: str = None, stage: str = None) -> Dict[str, Any]:
        """按报告口径聚合：失败率分母排除拦截/取消，单列被拦截率 + 正向指标。"""
        return compute_run_stats(await self.list_runs(requirement_id, stage))

    async def mark_interrupted_runs(self, reason: str = "service_restart") -> int:
        """把上次进程遗留的 `status=running` 记录收敛为 `interrupted`。

        为什么必须有：`RunSession` 与它持有的 asyncio.Task 只存在于进程内存，进程退出即
        消失；但 stage_runs 里那条 running 记录不会自己结束。不收敛的话，统计与运维视图
        会永远显示「运行中」，而实际上没有任何任务在跑（也无法续跑——协程栈不可序列化）。

        语义边界：这是**中断标记 + 提示重跑**，不是恢复执行。返回被标记的条数。
        幂等：只挑 status=running，重复调用不会改动已收敛的记录。
        """
        rows = await self.list_runs()
        stale = [r for r in rows if r.get("status") == "running"]
        now = datetime.now().isoformat()
        marked = 0
        for row in stale:
            rec = dict(row)
            rec.pop("id", None)  # upsert 用 attempt_no 生成 rid，不接受外部 id
            rec.update({
                "status": INTERRUPTED_STATUS,
                "outcome": INTERRUPTED_STATUS,
                "finished_at": now,
                "reason_detail": f"进程重启：运行任务已随进程结束，需手动重跑（{reason}）",
            })
            try:
                await self.upsert_run(rec)
                marked += 1
            except Exception as e:
                logger.warning(f"标记中断运行失败（{rec.get('attempt_no')}）: {e}")
        return marked


def compute_run_stats(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """纯函数：从运行记录算诊断指标。不依赖存储，便于单测锁定口径。

    失败率 = failed / (success+partial+degraded+failed)，分母**排除**
             running / cancelled / blocked / ctx_exceeded / eta_exceed。
    被拦截率 = 拦截数 / (拦截数 + 真正执行数)，不用总请求数（避免探活/重试污染）。
    正向指标 = 拦截后 30 分钟内同 (需求, 阶段, 系统) 是否以其它配置成功重跑。
    """
    from datetime import datetime, timedelta

    terminal = [r for r in runs if r.get("outcome") in TERMINAL_OUTCOMES
                or r.get("status") in ("done", "error", "blocked")]
    succeeded, failed, partial = 0, 0, 0
    intercepted, executed = 0, 0
    cancel_count = 0
    intercept_rows = []
    for r in terminal:
        reason = r.get("failure_reason")
        outcome = r.get("outcome") or (
            "failed" if r.get("status") == "error" else
            "blocked" if r.get("status") == "blocked" else "success")

        is_intercept = outcome == "blocked" or reason in INTERCEPT_REASONS
        if is_intercept:
            intercepted += 1
            intercept_rows.append(r)
            continue
        executed += 1
        if outcome == "cancelled" or reason == "cancelled":
            cancel_count += 1
        elif outcome == "failed" or (r.get("status") == "error" and not reason):
            failed += 1
        elif outcome in ("partial", "degraded"):
            partial += 1
        else:
            succeeded += 1

    failure_denom = succeeded + partial + failed  # 排除 cancel/intercept
    rerun_ok = 0
    for ic in intercept_rows:
        if _has_successful_rerun_after(ic, runs, minutes=30):
            rerun_ok += 1

    return {
        "total": len(runs),
        "terminal": len(terminal),
        # 被进程重启打断、无法续跑的记录：单列，既不算成功也不进失败率分母
        # （不是运行质量问题，是进程生命周期问题）。
        "interrupted": sum(1 for r in runs if r.get("status") == INTERRUPTED_STATUS),
        "succeeded": succeeded,
        "partial": partial,
        "failed": failed,
        "cancelled": cancel_count,
        "intercepted": intercepted,
        "executed": executed,
        "failure_rate": round(failed / failure_denom, 4) if failure_denom else None,
        "intercept_rate": round(intercepted / (intercepted + executed), 4)
        if (intercepted + executed) else None,
        # 正向指标：拦截后 30min 内有成功重跑的拦截占比。高=拦得对且可操作；
        # 低=拦得对但没给用户足够提示。仅诊断归因，不进考核。
        "rerun_after_intercept_rate": round(rerun_ok / intercepted, 4) if intercepted else None,
        "failure_reason_breakdown": _reason_breakdown(terminal),
    }


def _reason_breakdown(runs: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in runs:
        reason = r.get("failure_reason")
        if not reason:
            continue
        out[reason] = out.get(reason, 0) + 1
    return dict(sorted(out.items()))


def _has_successful_rerun_after(intercept: Dict[str, Any], runs: List[Dict[str, Any]],
                                minutes: int = 30) -> bool:
    """拦截后 window 内，同 (需求, 阶段, 系统) 是否有成功/部分成功且配置不同的记录。"""
    from datetime import datetime, timedelta

    def parse(ts):
        try:
            return datetime.fromisoformat(ts)
        except (TypeError, ValueError):
            return None

    t0 = parse(intercept.get("finished_at") or intercept.get("started_at"))
    if t0 is None:
        return False
    for r in runs:
        if r is intercept:
            continue
        if (r.get("requirement_id") != intercept.get("requirement_id")
                or r.get("stage_id") != intercept.get("stage_id")
                or (r.get("codebase_id") or "") != (intercept.get("codebase_id") or "")):
            continue
        outcome = r.get("outcome") or (
            "success" if r.get("status") == "done" else "")
        if outcome not in ("success", "complete", "partial"):
            continue
        t1 = parse(r.get("started_at"))
        if t1 is not None and timedelta(0) <= t1 - t0 <= timedelta(minutes=minutes):
            # "以其它配置成功重跑"：provider/model 至少一项与拦截那次不同。
            if (r.get("planned_provider"), r.get("planned_model")) != (
                    intercept.get("planned_provider"), intercept.get("planned_model")):
                return True
    return False
