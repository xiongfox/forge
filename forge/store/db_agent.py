"""Agent 域仓储：节点 / 任务 / 运行事件 / 门禁结论 / 需求锁。

五张表各自承担一件事，**刻意不合并**：

- `agent_nodes`：谁可以来领任务（身份 + 能力缓存 + 令牌哈希，明文令牌不落库）；
- `agent_tasks`：分发意图（不是执行许可——可否执行由节点拿到快照后自行判定）；
- `run_events`：过程留痕（一批一行，不是一条一行；单次运行可产生数千条事件）；
- `gate_results`：门禁结论（**只存结论不存判据**，服务端不做任何再计算）；
- `requirement_locks`：需求级互斥（跨节点并发控制**必须落库**，进程内锁在多节点下失效）。

约定：
- 所有 record id 都过 `safe_rid` 白名单，且 id 段控制在 64 字符内（超过会直接抛错）；
- 所有查询走 `_q` 常量字符串 + 参数绑定，外部输入不进 SQL 文本；
- `agent_tasks.status` 是独立闭集，**不复用** `failure_reason` 的 10 值闭集
  （`interrupted` 表示进程消失，不指向任何失败原因）。
"""

import hashlib
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from .common import (
    norm_mid,
    parse_records,
    record_id_to_str,
    safe_rid,
    select_one,
    strip_mid,
)

logger = logging.getLogger(__name__)

# 允许 Agent 认领的前置态：pending（新任务）与 lease 过期的 claimed/running
_TASK_ACTIVE = ("pending", "claimed", "running")
# 任务类型闭集：6 类本地操作 + 阶段运行
TASK_TYPES = frozenset({
    "stage_run", "sandbox_apply", "sandbox_discard",
    "review_collect", "ledger_recheck", "reference_refresh",
})


def _gate_write_allowed(prev: Dict[str, Any], evaluated_at: str,
                        execution_id: Optional[str]) -> bool:
    """新结论能否覆盖旧的（`gate_results` 是单 slot，UPSERT 无条件覆盖）。

    纯函数，便于单测——这条判据一旦写错会把所有门禁结论拒之门外（界面永远「未验证」），
    所以不塞进 SQL 的 WHERE 里靠数据库行为兜底。

    放行（任一成立）：
    1. **同 execution_id**：重传 / outbox 补发，天然幂等；
    2. **旧记录没有 evaluated_at**：升级前的记录，无从比较，允许覆盖；
    3. **新的不早于旧的**：正常推进。
    其余视为「另一次执行的迟到包」，丢弃。
    """
    prev_eid = str(prev.get("execution_id") or "")
    if execution_id and prev_eid and str(execution_id) == prev_eid:
        return True
    prev_ts = str(prev.get("evaluated_at") or "")
    if not prev_ts:
        return True
    if not evaluated_at:
        return False
    return str(evaluated_at) >= prev_ts


def _norm_task(rec: Optional[dict]) -> Optional[dict]:
    """record id 归一化为字符串（前端按 id 拼 URL，透传 RecordID 会变成 [object Object]）。"""
    if not isinstance(rec, dict):
        return rec
    if rec.get("id") is not None and not isinstance(rec["id"], str):
        rec["id"] = record_id_to_str(rec["id"])
    return rec


def _as_dt(value) -> Optional[datetime]:
    """时间字段归一化为「本地 naive datetime」；解析不了返回 None。

    为什么需要：SDK 可能把时间字段回成 `datetime` 对象，也可能是 ISO 字符串。
    直接拿 `str()` 比较，`2026-11-19 14:00` 与 `2026-11-19T14:00` 的字典序会给出
    完全相反的结论（空格 < 'T'），表现为「租约永远不超时」——任务永久卡在 running。
    tz-aware 一律先转本地再抹掉 tz，否则与 `datetime.now()`（naive）比较会抛 TypeError。
    """
    if value is None or value == "":
        return None
    dt = value if isinstance(value, datetime) else None
    if dt is None:
        try:
            dt = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


class AgentRepoMixin:
    """节点 / 任务 / 运行事件 / 门禁结论的存储原语。"""

    # ------------------------------------------------------------------
    # 节点
    # ------------------------------------------------------------------
    async def create_agent_node(self, node_id: str, label: str, token_hash: str,
                                created_by: str = None, owner_user: str = None) -> dict:
        rid = safe_rid(f"agent_nodes:{node_id}", expect="agent_nodes")
        now = datetime.now().isoformat()
        data = {
            "node_id": node_id,
            "label": label or node_id,
            "token_hash": token_hash,
            "status": "active",
            "capabilities": {},
            "last_seen": None,
            # 节点归属人：产出署名里的「执行人」取自这里，**不信节点自报**
            # （节点只上报本地 OS 用户作展示，不能作为责任主体）。
            "owner_user": owner_user or created_by,
            "created_at": now,
            "created_by": created_by,
        }
        await self._q("CREATE $rid CONTENT $data", {"rid": self._rid_obj(rid), "data": data})
        return {"node_id": node_id, "label": data["label"], "status": "active",
                "owner_user": data["owner_user"],
                "created_at": now, "last_seen": None, "capabilities": {}}

    async def get_agent_node(self, node_id: str) -> Optional[dict]:
        try:
            rid = safe_rid(f"agent_nodes:{node_id}", expect="agent_nodes")
        except ValueError:
            return None
        return _norm_task(select_one(await self._q(
            "SELECT * FROM $rid", {"rid": self._rid_obj(rid)})))

    async def get_agent_node_by_token_hash(self, token_hash: str) -> Optional[dict]:
        """令牌哈希反查节点：只返回 active 的节点（吊销立即失效，无缓存窗口）。"""
        rows = parse_records(await self._q(
            "SELECT * FROM agent_nodes WHERE token_hash = $h AND status = 'active' LIMIT 1",
            {"h": token_hash}))
        return _norm_task(rows[0]) if rows else None

    async def list_agent_nodes(self) -> List[dict]:
        rows = parse_records(await self._q(
            "SELECT * FROM agent_nodes ORDER BY created_at ASC"))
        return [_norm_task(r) for r in rows]

    async def touch_agent_node(self, node_id: str, capabilities: Dict[str, Any] = None) -> None:
        rid = safe_rid(f"agent_nodes:{node_id}", expect="agent_nodes")
        patch: Dict[str, Any] = {"last_seen": datetime.now().isoformat()}
        if capabilities is not None:
            patch["capabilities"] = capabilities
        await self._q("UPDATE $rid MERGE $patch",
                      {"rid": self._rid_obj(rid), "patch": patch})

    async def revoke_agent_node(self, node_id: str) -> bool:
        """吊销节点：置 status=revoked。

        不物理删除的原因：任务记录里引用了 node_id，删掉节点会让历史任务变成「谁跑的不知道」。
        """
        rec = await self.get_agent_node(node_id)
        if rec is None:
            return False
        rid = safe_rid(f"agent_nodes:{node_id}", expect="agent_nodes")
        await self._q("UPDATE $rid MERGE $patch",
                      {"rid": self._rid_obj(rid), "patch": {"status": "revoked"}})
        return True

    # ------------------------------------------------------------------
    # 任务
    # ------------------------------------------------------------------
    async def create_agent_task(self, task_id: str, data: Dict[str, Any]) -> dict:
        rid = safe_rid(f"agent_tasks:{task_id}", expect="agent_tasks")
        now = datetime.now().isoformat()
        payload = {
            "task_id": task_id,
            "type": data.get("type"),
            "status": "pending",
            "requirement_id": norm_mid(data.get("requirement_id") or ""),
            "stage": data.get("stage") or "",
            "codebase_id": data.get("codebase_id") or "",
            "attempt_no": data.get("attempt_no"),
            "params": data.get("params") or {},
            "config_version": data.get("config_version"),
            # 需求锁的 scope（空 = 整需求串行）：结果提交时按同一个 key 释放，
            # 否则 lock_scope=codebase 的任务会去释放一把不存在的锁
            "lock_scope_key": data.get("lock_scope_key") or "",
            "lease_owner": None,
            "lease_expires_at": None,
            "claimed_at": None,
            "created_by": data.get("created_by"),
            "created_at": now,
            "finished_at": None,
            "outcome": None,
            "failure_reason": None,
            "execution_id": None,
            "late_upload": False,
        }
        await self._q("CREATE $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": payload})
        return _norm_task({**payload, "id": rid, "task_id": task_id})

    async def get_agent_task(self, task_id: str) -> Optional[dict]:
        try:
            rid = safe_rid(f"agent_tasks:{task_id}", expect="agent_tasks")
        except ValueError:
            return None
        return _norm_task(select_one(await self._q(
            "SELECT * FROM $rid", {"rid": self._rid_obj(rid)})))

    async def list_agent_tasks(self, status: str = None, requirement_id: str = None,
                               node_id: str = None, limit: int = 0) -> List[dict]:
        where, params = [], {}
        if status:
            where.append("status = $st")
            params["st"] = status
        if requirement_id:
            where.append("requirement_id = $mid")
            params["mid"] = norm_mid(requirement_id)
        if node_id:
            where.append("lease_owner = $node")
            params["node"] = node_id
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = parse_records(await self._q(
            f"SELECT * FROM agent_tasks{clause} ORDER BY created_at ASC", params))
        rows = [_norm_task(r) for r in rows]
        return rows[:limit] if limit > 0 else rows

    async def claim_next_agent_task(self, node_id: str, lease_seconds: int = 900) -> Optional[dict]:
        """认领一条 pending 任务并写租约（**拉取即认领**，不引第二次 POST）。

        原子性由「条件更新」保证：`WHERE id = $tid AND status = 'pending'`，更新结果为空
        说明已被别的节点抢走，返回 None 让调用方继续看下一条。不用 `SELECT` 后再
        `UPDATE` 的两段式，是因为两段之间必然存在窗口，而这里无锁可持有（跨进程）。
        """
        rows = parse_records(await self._q(
            "SELECT * FROM agent_tasks WHERE status = 'pending' ORDER BY created_at ASC LIMIT 5"))
        now = datetime.now()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        for row in rows:
            rid = record_id_to_str(row.get("id"))
            if not rid:
                continue
            updated = parse_records(await self._q(
                "UPDATE agent_tasks SET status = 'claimed', lease_owner = $node, "
                "lease_expires_at = $exp, claimed_at = $now "
                "WHERE id = $tid AND status = 'pending'",
                {"node": node_id, "exp": expires, "now": now.isoformat(),
                 "tid": self._rid_obj(rid)}))
            if updated:
                rec = _norm_task(updated[0])
                rec.setdefault("task_id", str(rid).split(":", 1)[-1])
                return rec
        return None

    async def update_agent_task(self, task_id: str, patch: Dict[str, Any]) -> None:
        rid = safe_rid(f"agent_tasks:{task_id}", expect="agent_tasks")
        payload = dict(patch or {})
        payload.pop("id", None)
        await self._q("UPDATE $rid MERGE $patch",
                      {"rid": self._rid_obj(rid), "patch": payload})

    async def renew_agent_lease(self, node_id: str, lease_seconds: int = 900,
                                active_task_ids: Optional[List[str]] = None) -> int:
        """心跳续租：只续本节点**确实仍在执行**的任务租约。

        没有续租，长阶段运行（十几分钟）会在租约到期时被判失联；但反过来，
        无条件按 `lease_owner` 全量续租会让「节点重启后遗留的 running 任务」
        永远不过期：新节点每次心跳都替死掉的协程续命，需求锁也随之永不放开，
        前端表现为「后台一直卡在运行中、也没法重跑」。

        `active_task_ids` 由节点上报当前真正在跑的任务 ID：
        - `None`：兼容尚未上报的旧节点，维持全量续租；
        - 列表（含空列表）：以列表为唯一准绳，不在其中的遗留任务当场收敛为
          `interrupted` 并释放对应需求锁（不写 `failure_reason`，见红线 7）。
        """
        rows = parse_records(await self._q(
            "SELECT * FROM agent_tasks WHERE lease_owner = $node "
            "AND status IN ['claimed', 'running']", {"node": node_id}))
        if not rows:
            return 0
        active = None if active_task_ids is None else {str(x) for x in active_task_ids}
        now = datetime.now()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        renewed = 0
        for row in rows:
            rid = record_id_to_str(row.get("id"))
            if not rid:
                continue
            tid = str(row.get("task_id") or rid.split(":", 1)[-1])
            if active is not None and tid not in active:
                await self._q("UPDATE $rid MERGE $patch",
                              {"rid": self._rid_obj(rid),
                               "patch": {"status": "interrupted", "outcome": "interrupted",
                                         "finished_at": now.isoformat(),
                                         "reason_detail": "执行节点重启或任务协程已不存在，"
                                                          "任务不可续跑，需重新发起"}})
                await self.release_requirement_lock(
                    row.get("requirement_id"), task_id=tid,
                    scope_key=row.get("lock_scope_key"), reason="执行节点重启，任务中断")
                continue
            await self._q("UPDATE $rid MERGE $patch",
                          {"rid": self._rid_obj(rid),
                           "patch": {"lease_expires_at": expires}})
            renewed += 1
        return renewed

    async def expire_agent_tasks(self, grace_seconds: int = 0) -> int:
        """把租约过期的运行中任务收敛为 `interrupted`（不假装能续跑）。

        语义边界：进程 / 节点消失后协程栈不可恢复，这里只做「中断留痕 + 提示重跑」，
        与 `StageRunStore.mark_interrupted_runs` 同一口径，且同样**不复用**
        `failure_reason`（那是个 10 值闭集，加值会污染失败归因）。
        """
        now = datetime.now()
        threshold = now - timedelta(seconds=grace_seconds)
        rows = parse_records(await self._q(
            "SELECT * FROM agent_tasks WHERE status IN ['claimed', 'running']"))
        marked = 0
        for row in rows:
            expires = _as_dt(row.get("lease_expires_at"))
            # 没有到期时间 = 没有「超时」这回事（历史数据 / 手工插入不判失联）
            if expires is None or expires > threshold:
                continue
            rid = record_id_to_str(row.get("id"))
            if not rid:
                continue
            await self._q(
                "UPDATE $rid MERGE $patch",
                {"rid": self._rid_obj(rid),
                 "patch": {"status": "interrupted", "outcome": "interrupted",
                           "finished_at": now.isoformat(),
                           "reason_detail": "租约超时：执行节点已失联，任务不可续跑，需重新发起"}})
            marked += 1
        if marked:
            logger.info("租约超时任务已收敛为 interrupted：%d 条", marked)
        return marked

    # ------------------------------------------------------------------
    # 反向取消通道（心跳捎带下行 + 节点回执）
    # ------------------------------------------------------------------
    async def list_unacked_cancelled_tasks(self, node_id: str,
                                           limit: int = 20) -> List[dict]:
        """本节点被取消但尚未回执的任务清单（心跳响应下发，节点据此杀本地进程）。

        控制面此前只能「宣布作废」：节点上的 LLM 进程会继续烧 token 跑完全程，
        结果因 execution_id 占位走幂等分支被丢弃。这里把未回执的取消清单随心跳
        带下去，节点终止后经 cancel-ack 回执，清单即不再重复下发。
        """
        rows = parse_records(await self._q(
            "SELECT * FROM agent_tasks WHERE lease_owner = $node "
            "AND status = 'cancelled' "
            "AND (cancel_acked IS NONE OR cancel_acked = false) LIMIT $limit",
            {"node": node_id, "limit": limit}))
        return [_norm_task(r) for r in rows]

    async def ack_task_cancel(self, task_id: str) -> None:
        """节点回执「本地执行已终止」：置位后心跳清单不再携带该任务。"""
        await self.update_agent_task(task_id, {"cancel_acked": True})

    # ------------------------------------------------------------------
    # 运行事件（一批一行）
    # ------------------------------------------------------------------
    async def append_run_events(self, execution_id: str, batch_no: int,
                                seq_from: int, seq_to: int,
                                events: List[dict], terminal: bool) -> None:
        safe_exec = "".join(ch for ch in str(execution_id) if ch.isalnum() or ch in "-_")
        if not safe_exec:
            raise ValueError("execution_id 为空，无法写入事件")
        rid = safe_rid(f"run_events:{safe_exec}_b{int(batch_no):04d}", expect="run_events")
        data = {
            "execution_id": str(execution_id),
            "batch_no": int(batch_no),
            "seq_from": int(seq_from),
            "seq_to": int(seq_to),
            "events": list(events or []),
            "terminal": bool(terminal),
            "at": datetime.now().isoformat(),
        }
        await self._q("UPSERT $rid CONTENT $data", {"rid": self._rid_obj(rid), "data": data})

    async def list_run_events(self, execution_id: str, after_seq: int = 0) -> List[dict]:
        """按 seq 增量取事件：浏览器断线重连后按 cursor 补发就是走这条。"""
        rows = parse_records(await self._q(
            "SELECT * FROM run_events WHERE execution_id = $e", {"e": str(execution_id)}))
        rows.sort(key=lambda r: int(r.get("batch_no") or 0))
        out: List[dict] = []
        for row in rows:
            for ev in (row.get("events") or []):
                try:
                    seq = int(ev.get("seq") or 0)
                except (TypeError, ValueError):
                    continue
                if seq > int(after_seq):
                    out.append(ev)
        return out

    # ------------------------------------------------------------------
    # 门禁结论（只存结论）
    # ------------------------------------------------------------------
    @staticmethod
    def _gate_rid(requirement_id, stage: str, codebase_id: str = None) -> str:
        """`gate_results` 的 rid 用固定长度摘要。

        为什么不用 `{mid}_{stage}_{sys}` 拼：`safe_rid` 限定 id 段 ≤64 字符，
        而 mid 32 + stage 30 + sys 32 很容易超出，超了会直接抛错（表现为「确认时 500」）。
        摘要与业务无关，查询一律走 `requirement_id` 字段。
        """
        key = f"{strip_mid(norm_mid(requirement_id))}|{stage}|{codebase_id or ''}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]
        return f"gate_results:{digest}"

    async def save_gate_result(self, requirement_id, stage: str, codebase_id: str,
                               passed: bool, blockers: List[dict],
                               evaluated_at: str, node_id: str,
                               config_version: str = None, code_version: str = None,
                               input_fingerprint: str = None, scope: str = None,
                               execution_id: str = None) -> dict:
        """写入门禁结论；**拒绝被更早的结论覆盖**，返回实际生效的那一条（附 `discarded`）。

        为什么需要这个判据：表按 `(需求, 阶段, 系统)` 只有一个 slot，UPSERT 是无条件覆盖。
        两个执行体先后收尾时，**先跑完但后上报**的那个会把新结论冲掉——界面上平白出现
        一排红色的阻塞项。confirm 侧有输入指纹兜底（不会因此错放行），但「显示成有阻塞」
        本身就是错误信息。

        为什么不做成 SQL 条件更新：SurrealQL 的 `WHERE evaluated_at <= $ts` 遇到历史记录
        的 `evaluated_at` 为空时比较结果为假，会让这类记录**永远写不进去**（锁死）。
        这里读后比、再写，写者只有「结果上报」一条路径，而且任务已有终态保护，
        并发窗口内最后写赢——与改动前行为一致，只是把「明显过时」的挡在门外。

        放行条件（任一）：同 `execution_id`（重传/补发幂等）／旧记录无 `evaluated_at`／
        新的不早于旧的。拿不到 `evaluated_at` 的调用方按「现在」处理，避免因缺时间字段
        把结论永久拒之门外。
        """
        rid = self._gate_rid(requirement_id, stage, codebase_id)
        prev = await self.get_gate_result(requirement_id, stage, codebase_id)
        if prev is not None and not _gate_write_allowed(
                prev, evaluated_at, execution_id):
            logger.warning(
                "门禁结论被判过期写入并丢弃：%s/%s 新 evaluated_at=%s（execution=%s）"
                " 旧 evaluated_at=%s（execution=%s）",
                requirement_id, stage, evaluated_at, execution_id,
                prev.get("evaluated_at"), prev.get("execution_id"))
            return {**prev, "discarded": True}
        data = {
            "requirement_id": norm_mid(requirement_id),
            "stage": stage,
            "codebase_id": codebase_id or "",
            "passed": bool(passed),
            "blockers": list(blockers or []),
            "evaluated_at": evaluated_at,
            "node_id": node_id,
            "config_version": config_version,
            "code_version": code_version,
            # 双轨判据：节点上报的完整确认结论（scope=confirm）+ 输入指纹。
            # 老记录没有这两个字段 → None，confirm 据此回落服务端现算（单机不回归）。
            "input_fingerprint": input_fingerprint,
            "scope": scope,
            # 是哪一次执行算出来的。指纹相同 ≠ 同一次执行（同输入重跑），
            # 靠这个字段才能分辨「重传」和「另一次执行」。
            "execution_id": execution_id,
        }
        await self._q("UPSERT $rid CONTENT $data", {"rid": self._rid_obj(rid), "data": data})
        return data

    async def list_gate_results(self, requirement_id) -> Dict[str, dict]:
        """按 (stage, codebase_id) 返回最近一次门禁结论，供 UI 渲染三态。

        服务端**不做任何再计算**：`passed=true` → 可确认；`passed=false` → 有阻塞；
        无记录 → 环境未验证（不能渲染成绿色）。
        """
        rows = parse_records(await self._q(
            "SELECT * FROM gate_results WHERE requirement_id = $mid",
            {"mid": norm_mid(requirement_id)}))
        out: Dict[str, dict] = {}
        for row in rows:
            key = f"{row.get('stage') or ''}|{row.get('codebase_id') or ''}"
            prev = out.get(key)
            if prev is None or str(row.get("evaluated_at") or "") > str(prev.get("evaluated_at") or ""):
                out[key] = row
        return out

    async def get_gate_result(self, requirement_id, stage: str,
                              codebase_id: str = None) -> Optional[dict]:
        """按 (需求, 阶段, 系统) 取最近的门禁结论，供 confirm 双轨消费。

        精确走 rid（与 save 同一个 `_gate_rid`），不扫描全表。
        未上报过返回 None —— confirm 据此判定「无节点结论」，回落服务端现算。
        """
        try:
            rid = self._gate_rid(requirement_id, stage, codebase_id)
        except ValueError:
            return None
        rows = parse_records(await self._q("SELECT * FROM $rid", {"rid": self._rid_obj(rid)}))
        return rows[0] if rows else None

    # ------------------------------------------------------------------
    # 需求锁（同需求并发互斥）
    # ------------------------------------------------------------------
    async def get_requirement_lock(self, requirement_id,
                                   scope_key: str = None) -> Optional[dict]:
        try:
            rid = requirement_lock_rid(requirement_id, scope_key)
        except ValueError:
            return None
        return _norm_task(select_one(await self._q(
            "SELECT * FROM $rid", {"rid": self._rid_obj(rid)})))

    async def acquire_requirement_lock(
            self, requirement_id, task_id: str, *, node_id: str = None,
            user: str = None, stage: str = None, ttl_seconds: int = 1800,
            scope_key: str = None, holder_boot_id: str = None) -> Dict[str, Any]:
        """抢需求锁。返回 `{"acquired": bool, "holder": {...}}`。

        为什么锁必须落库：并发控制原本靠 `StageRunManager._locks`（进程内
        `asyncio.Lock`），它只在一个进程内有效；拆成控制面 + 多执行节点后，
        「两个人各点一次运行」会生成两个任务、被两台机器同时领走，产出互相覆盖。

        为什么不用「先 SELECT 再 UPDATE」：两段之间必然有窗口。这里的做法是
        `CREATE` 抢占（同一 rid 二次创建必然失败）+ `CAS 更新`（以读到的
        `holder_task_id` 作为比较条件），两者都是单条语句的原子操作。
        """
        mid = norm_mid(requirement_id)
        rid = requirement_lock_rid(mid, scope_key)
        now = datetime.now()
        expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
        holder = {
            "requirement_id": mid,
            "scope_key": scope_key or "",
            "holder_task_id": str(task_id),
            "holder_node": node_id,
            # 控制面进程代：多控制面共享 DB 时，启动收敛只清已死 boot_id 的锁
            # （不传 = 执行节点持有，走 holder_node 口径）
            "holder_boot_id": holder_boot_id,
            "holder_user": user,
            "holder_stage": stage,
            "acquired_at": now.isoformat(),
            "heartbeat_at": now.isoformat(),
            "expires_at": expires,
            "status": "active",
        }
        patch = {k: holder[k] for k in (
            "holder_task_id", "holder_node", "holder_boot_id", "holder_user",
            "holder_stage", "acquired_at", "heartbeat_at", "expires_at", "status")}

        # ① 无锁记录 → CREATE（同一 rid 第二次 CREATE 会失败，天然互斥）
        cur = await self.get_requirement_lock(mid, scope_key)
        if cur is None:
            try:
                await self._q("CREATE $rid CONTENT $data",
                              {"rid": self._rid_obj(rid), "data": holder})
                return {"acquired": True, "holder": holder}
            except Exception as e:  # 并发创建失败 → 落到 CAS 分支
                logger.debug("需求锁已被并发创建（%s）：%s", mid, e)
                cur = await self.get_requirement_lock(mid, scope_key)

        # ② 已有锁且未过期 / 仍 active → 不抢
        if cur is not None and not _lock_takeable(cur, now):
            return {"acquired": False, "holder": cur}

        # ③ 已释放或已过期 → CAS 抢占。
        # 条件必须带上「读到的旧状态」，不能用 `status = 'active'`：已释放的锁
        # 状态是 `released`，写死 active 会让这类锁再也抢不到（需求被永久锁死）。
        old_task = str((cur or {}).get("holder_task_id") or "")
        old_status = str((cur or {}).get("status") or "")
        updated = parse_records(await self._q(
            "UPDATE $target MERGE $patch WHERE id = $target "
            "AND status = $old_status AND holder_task_id = $old",
            {"target": self._rid_obj(rid), "patch": patch,
             "old": old_task, "old_status": old_status}))
        if updated:
            return {"acquired": True, "holder": holder,
                    "taken_over_from": old_task or None}
        cur = await self.get_requirement_lock(mid, scope_key)
        return {"acquired": False, "holder": cur or {}}

    async def renew_requirement_lock(self, requirement_id, task_id: str,
                                     ttl_seconds: int = 1800,
                                     scope_key: str = None) -> bool:
        """续需求锁：只有持有者本人能续（否则会替别人续命）。"""
        rid = requirement_lock_rid(requirement_id, scope_key)
        now = datetime.now()
        updated = parse_records(await self._q(
            "UPDATE $target MERGE $patch WHERE id = $target "
            "AND status = 'active' AND holder_task_id = $tid",
            {"target": self._rid_obj(rid),
             "patch": {"expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
                       "heartbeat_at": now.isoformat()},
             "tid": str(task_id)}))
        return bool(updated)

    async def renew_requirement_locks_for_node(
            self, node_id: str, ttl_seconds: int = 1800,
            active_task_ids: Optional[List[str]] = None) -> int:
        """心跳续租：把本节点持有的需求锁一并续期。

        与任务租约同一份心跳、同一个 TTL——两个独立定时器必然漂移，
        表现出来就是「任务还在跑，锁先过期被别人抢走」。
        与 `renew_agent_lease` 同口径：节点上报了活跃任务清单时，只续清单内任务
        的锁，避免替已失活的僵尸任务续锁（这类锁由任务收敛路径释放）。
        """
        rows = parse_records(await self._q(
            "SELECT * FROM requirement_locks WHERE holder_node = $node AND status = 'active'",
            {"node": node_id}))
        active = None if active_task_ids is None else {str(x) for x in active_task_ids}
        renewed = 0
        for row in rows:
            tid = str(row.get("holder_task_id") or "")
            if not tid or (active is not None and tid not in active):
                continue
            rid = record_id_to_str(row.get("id"))
            if not rid:
                continue
            now = datetime.now()
            updated = parse_records(await self._q(
                "UPDATE $target MERGE $patch WHERE id = $target "
                "AND status = 'active' AND holder_task_id = $tid",
                {"target": self._rid_obj(rid),
                 "patch": {"expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
                           "heartbeat_at": now.isoformat()},
                 "tid": tid}))
            renewed += 1 if updated else 0
        return renewed

    async def release_requirement_lock(self, requirement_id, task_id: str = None,
                                       reason: str = None,
                                       scope_key: str = None) -> bool:
        """释放需求锁。给定 `task_id` 时只释放自己持有的那把（不能替别人放）。"""
        rid = requirement_lock_rid(requirement_id, scope_key)
        patch: Dict[str, Any] = {"status": "released", "released_at": datetime.now().isoformat()}
        if reason:
            patch["release_reason"] = reason
        if task_id:
            updated = parse_records(await self._q(
                "UPDATE $target MERGE $patch WHERE id = $target "
                "AND status = 'active' AND holder_task_id = $tid",
                {"target": self._rid_obj(rid), "patch": patch, "tid": str(task_id)}))
        else:
            updated = parse_records(await self._q(
                "UPDATE $target MERGE $patch WHERE id = $target AND status = 'active'",
                {"target": self._rid_obj(rid), "patch": patch}))
        return bool(updated)

    async def force_release_requirement_lock(self, requirement_id, by_user: str = None,
                                            reason: str = None,
                                            scope_key: str = None) -> bool:
        """管理员强制释放（写审计字段：谁、为什么）。

        与普通释放分开，是因为这是唯一会「解开别人正在跑的任务」的操作，
        必须能在事后回答「是谁放掉的」——否则两人对同一需求的执行记录无法解释。
        """
        rid = requirement_lock_rid(requirement_id, scope_key)
        now = datetime.now().isoformat()
        updated = parse_records(await self._q(
            "UPDATE $target MERGE $patch WHERE id = $target AND status = 'active'",
            {"target": self._rid_obj(rid),
             "patch": {"status": "released", "released_at": now,
                       "released_by": by_user, "release_reason": reason or "管理员强制释放",
                       "forced": True}}))
        return bool(updated)

    async def expire_requirement_locks(self, grace_seconds: int = 0) -> int:
        """把过期仍 active 的锁置 expired（不删记录：审计要能看出来「曾经被谁占过」）。"""
        threshold = datetime.now() - timedelta(seconds=grace_seconds)
        rows = parse_records(await self._q(
            "SELECT * FROM requirement_locks WHERE status = 'active'"))
        marked = 0
        for row in rows:
            expires = _as_dt(row.get("expires_at"))
            if expires is None or expires > threshold:
                continue
            rid = record_id_to_str(row.get("id"))
            if not rid:
                continue
            await self._q("UPDATE $target MERGE $patch WHERE id = $target",
                          {"target": self._rid_obj(rid),
                           "patch": {"status": "expired",
                                     "released_at": datetime.now().isoformat(),
                                     "release_reason": "租约超时自动过期"}})
            marked += 1
        if marked:
            logger.info("需求锁超时置为 expired：%d 条", marked)
        return marked

    async def list_requirement_locks(self, requirement_id=None) -> List[dict]:
        if requirement_id:
            rows = parse_records(await self._q(
                "SELECT * FROM requirement_locks WHERE requirement_id = $mid",
                {"mid": norm_mid(requirement_id)}))
        else:
            rows = parse_records(await self._q("SELECT * FROM requirement_locks"))
        return [_norm_task(r) for r in rows]

    # ------------------------------------------------------------------
    # 控制面进程注册表（boot_id）：多控制面共享 DB 时的锁归属判据
    # ------------------------------------------------------------------
    async def register_control_plane(self, boot_id: str, label: str = None,
                                     lease_seconds: int = 120) -> dict:
        """控制面启动时注册自己；倒计时租约是唯一存活判据（不用绝对时间，抗时钟漂移）。"""
        rid = safe_rid(f"control_planes:{boot_id}", expect="control_planes")
        now = datetime.now()
        data = {
            "boot_id": boot_id,
            "label": label or boot_id,
            "status": "active",
            "started_at": now.isoformat(),
            "last_seen": now.isoformat(),
            "lease_expires_at": (now + timedelta(seconds=lease_seconds)).isoformat(),
        }
        try:
            await self._q("CREATE $rid CONTENT $data",
                          {"rid": self._rid_obj(rid), "data": data})
        except Exception:
            # 同 boot_id 重注册（测试 / 复用）→ 原地续租，不抛错影响启动
            await self._q("UPDATE $rid MERGE $patch",
                          {"rid": self._rid_obj(rid), "patch": data})
        return data

    async def touch_control_plane(self, boot_id: str, lease_seconds: int = 120) -> bool:
        """心跳续租：只有 active 的本人能续；返回是否续到（False = 已 stopped / 记录丢失）。"""
        rid = safe_rid(f"control_planes:{boot_id}", expect="control_planes")
        now = datetime.now()
        updated = parse_records(await self._q(
            "UPDATE $rid MERGE $patch WHERE status = 'active'",
            {"rid": self._rid_obj(rid),
             "patch": {"last_seen": now.isoformat(),
                       "lease_expires_at": (now + timedelta(seconds=lease_seconds)).isoformat()}}))
        return bool(updated)

    async def mark_control_plane_stopped(self, boot_id: str) -> bool:
        """优雅退出标记：下次启动可立即识别，无需等心跳租约过期。"""
        rid = safe_rid(f"control_planes:{boot_id}", expect="control_planes")
        updated = parse_records(await self._q(
            "UPDATE $rid MERGE $patch",
            {"rid": self._rid_obj(rid),
             "patch": {"status": "stopped", "stopped_at": datetime.now().isoformat()}}))
        return bool(updated)

    async def list_control_planes(self) -> List[dict]:
        rows = parse_records(await self._q(
            "SELECT * FROM control_planes ORDER BY started_at ASC"))
        return [_norm_task(r) for r in rows]

    async def converge_stale_node_work(self, stale_after_seconds: float = 45) -> Dict[str, int]:
        """启动时收敛「上一代进程」遗留的 agent 任务与需求锁。

        为什么 `reconcile_orphans` 不够：它只收敛 stage_runs（控制面本地运行）。
        执行节点任务（agent_tasks）与需求锁（requirement_locks）只靠租约超时收敛，
        TTL 1800s——全栈重启后，重启前被认领的任务最长 30 分钟内一直显示「运行中」，
        需求锁一直「被占用」，用户既看到假运行又无法立即重跑。

        两套归属判据，**不合并**（节点与控制面是两种不同的进程身份）：
        1. 执行节点：`agent_nodes.last_seen`。节点心跳运行期 20s/次、空闲 ~1.5s/次；
           全栈重启停机（实测 ~55s）必然超过活节点的最大心跳间隙。阈值 45s 小于
           典型停机（死节点一定被识别）、大于活节点在重启窗口的最坏间隙（不误杀；
           即便误判，真实结果晚到仍走 late_upload 收敛，不丢数据）。已吊销 / 记录
           缺失的节点同样视为 stale。
        2. 控制面：`control_planes.lease_expires_at` 倒计时租约（心跳 20s 推 120s）
           或 status=stopped（优雅退出）。活进程的 boot_id 不在 stale 集合 →
           它的锁**必然不动**，这是相对旧 `local_` 前缀口径的本质修正（多控制面
           共享 DB 时，旧口径会让 A 重启误清 B 活着的锁）。

        收敛三件事：
        1. stale 节点名下 claimed/running 的任务 → interrupted（与 `expire_agent_tasks`
           同口径：不写 failure_reason，10 值闭集不污染）；
        2. stale 节点持有的 active 锁 → expired；
        3. stale 控制面 boot_id 持有的 active 锁 → expired；无 holder_boot_id 的
           老锁回退 `local_` 前缀口径（升级过渡窗口，新锁一律带 boot_id）。

        返回 {"tasks": x, "locks": y}。数据库不可用时抛错由调用方兜底（不影响启动）。
        """
        now = datetime.now()
        threshold = now - timedelta(seconds=stale_after_seconds)
        nodes = {str((n or {}).get("node_id") or ""): n
                 for n in await self.list_agent_nodes()}

        def _node_stale(node_id: str) -> bool:
            if not node_id or node_id not in nodes:
                return True  # 节点记录不存在 → 无人续租
            node = nodes[node_id]
            if str(node.get("status") or "") != "active":
                return True  # 已吊销 = 管理员显式收回执行资格，遗留任务无人续租
            seen = _as_dt(node.get("last_seen"))
            return seen is None or seen <= threshold

        stale_nodes = {nid for nid, n in nodes.items() if _node_stale(nid)}

        # 控制面：倒计时租约过期 或 优雅退出标记 = 已死进程。
        # 活进程的 boot_id 不在此集合 → 它持有的锁绝不动（多控制面安全的根本）。
        stale_boot_ids = set()
        for cp in await self.list_control_planes():
            bid = str(cp.get("boot_id") or "")
            if not bid:
                continue
            if str(cp.get("status") or "") != "active":
                stale_boot_ids.add(bid)
                continue
            expires = _as_dt(cp.get("lease_expires_at"))
            # 缺租约字段（历史数据）按「已死」处理：宁可让用户重跑，也不让需求被永久锁死
            if expires is None or expires <= now:
                stale_boot_ids.add(bid)

        # ① stale 节点的运行中任务 → interrupted
        marked_tasks = 0
        rows = parse_records(await self._q(
            "SELECT * FROM agent_tasks WHERE status IN ['claimed', 'running']"))
        for row in rows:
            owner = str(row.get("lease_owner") or "")
            # 无主任务（历史数据 / 手工插入）不判：没有「谁在跑」的事实就不编结论
            if owner and owner in stale_nodes:
                rid = record_id_to_str(row.get("id"))
                if not rid:
                    continue
                await self._q(
                    "UPDATE $rid MERGE $patch",
                    {"rid": self._rid_obj(rid),
                     "patch": {"status": "interrupted", "outcome": "interrupted",
                               "finished_at": now.isoformat(),
                               "reason_detail": "服务重启：执行节点已随上次进程终止，"
                                                "任务不可续跑，需重新发起"}})
                marked_tasks += 1

        # ② 需求锁归属收敛：stale 节点 / stale 控制面 / 老数据无 boot_id 的 local_ 锁
        marked_locks = 0
        locks = parse_records(await self._q(
            "SELECT * FROM requirement_locks WHERE status = 'active'"))
        for row in locks:
            holder_node = str(row.get("holder_node") or "")
            holder_boot = str(row.get("holder_boot_id") or "")
            holder_task = str(row.get("holder_task_id") or "")
            stale = bool(
                (holder_node and holder_node in stale_nodes)
                or (holder_boot and holder_boot in stale_boot_ids)
                # 老锁没有 boot_id：回退旧口径（新锁一律带 boot_id，不走这条）
                or (not holder_boot and holder_task.startswith("local_"))
            )
            if not stale:
                continue
            rid = record_id_to_str(row.get("id"))
            if not rid:
                continue
            await self._q(
                "UPDATE $target MERGE $patch WHERE id = $target",
                {"target": self._rid_obj(rid),
                 "patch": {"status": "expired",
                           "released_at": now.isoformat(),
                           "release_reason": "服务重启收敛：持锁进程已终止"}})
            marked_locks += 1

        if marked_tasks or marked_locks:
            logger.warning(
                "启动收敛：上代进程遗留任务 %d 条 → interrupted，需求锁 %d 条 → expired"
                "（stale 节点：%s，stale 控制面：%s）", marked_tasks, marked_locks,
                ", ".join(sorted(stale_nodes)) or "无",
                ", ".join(sorted(stale_boot_ids)) or "无")
        return {"tasks": marked_tasks, "locks": marked_locks}


def _lock_takeable(lock: Dict[str, Any], now: datetime) -> bool:
    """锁是否可被抢占：已非 active（released / expired）或已过期。"""
    if str(lock.get("status") or "") != "active":
        return True
    expires = _as_dt(lock.get("expires_at"))
    # 没有到期时间 = 老数据，按「可抢」处理：宁可让用户重跑，也不让需求被永久锁死
    return expires is None or expires <= now


def requirement_lock_rid(requirement_id, scope_key: str = None) -> str:
    """需求锁的 record id（按 scope 隔离：整需求 or 单代码库）。

    `scope_key` 为空 = 需求级串行（默认）；给定代码库 id = 该库独立串行
    （多系统确实需要并行时由调用方显式声明，**不让 UI 猜**）。
    """
    key = f"{strip_mid(norm_mid(requirement_id))}|{scope_key or ''}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]
    return f"requirement_locks:{digest}"
