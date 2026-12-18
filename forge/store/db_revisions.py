"""阶段产出的不可变版本链（`stage_doc_revisions`）。

## 为什么需要它

`stage_states.draft_content` 是**当前指针**，一次 `UPSERT` 就覆盖。单机单人时这没问题；
一旦多人共享一个需求，立刻出现两个后果：历史没了（无法回答「上一版是谁写的」），
后写者静默覆盖先写者（无法解释「我明明跑完了，草稿却不是我那份」）。

所以写入路径改为「**先追加不可变 revision，再移动指针**」：

```
append_stage_revision(...)  →  stage_doc_revisions:{digest}_r0003   （不可变）
                            →  stage_states.draft_content            （指针，可移动）
```

`draft_content` 仍然存在——门禁、下游输入、现有 UI 全部照旧读它，零改动。

## 三个不变量

1. **正文只哈希内容本身**（`doc_meta.content_hash`）：不含时间、不含执行人，
   否则「重传幂等」与「用户没改动」都识别不出来。
2. **同一内容的重复写入不产生新版本**：返回 `unchanged=True`，版本号不涨。
3. **冲突不静默覆盖**：`status='conflict'` 的版本保留在链上但**不移动指针**，
   由人在界面上决定采用哪一版（`adopt`）。
"""

import hashlib
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..doc_meta import content_hash, diff_summary
from .common import (
    norm_mid,
    parse_records,
    record_id_to_str,
    safe_rid,
    select_one,
    strip_mid,
)

logger = logging.getLogger(__name__)

# 版本来源闭集（与 `doc_meta.SOURCE_LABELS` 对应）
REVISION_SOURCES = frozenset({"agent", "manual", "fix", "repair", "adopt"})
# 版本状态：current（指针所指）/ superseded（被更新版本取代）/ conflict（并发冲突待决）
REVISION_STATUSES = frozenset({"current", "superseded", "conflict"})


def revision_rid(requirement_id, stage_id: str, codebase_id: str,
                 revision_no: int) -> str:
    """revision 的 record id。

    为什么不拼 `{mid}_{stage}_{sys}_r{n}`：`safe_rid` 要求 id 段 ≤64 字符，
    mid(32) + stage(20) + sys(32) 很容易超，超了直接抛错（表现为「结果提交 500」）。
    摘要与业务无关——查询一律走 `requirement_id / stage_id` 字段过滤。
    """
    key = f"{strip_mid(norm_mid(requirement_id))}|{stage_id}|{codebase_id or ''}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
    return f"stage_doc_revisions:{digest}_r{int(revision_no):04d}"


def _norm_rev(rec: Optional[dict]) -> Optional[dict]:
    if not isinstance(rec, dict):
        return rec
    if rec.get("id") is not None and not isinstance(rec["id"], str):
        rec["id"] = record_id_to_str(rec["id"])
    return rec


class RevisionsRepoMixin:
    """版本链的存储原语（追加 / 查询 / 状态流转）。"""

    async def list_stage_revisions(self, requirement_id, stage_id: str,
                                   codebase_id: str = None) -> List[dict]:
        """按版本号升序返回某 (需求, 阶段, 系统) 的全部版本（含正文）。"""
        rows = parse_records(await self._q(
            "SELECT * FROM stage_doc_revisions WHERE requirement_id = $mid "
            "AND stage_id = $sid AND codebase_id = $cb",
            {"mid": norm_mid(requirement_id), "sid": stage_id,
             "cb": codebase_id or ""}))
        rows = [_norm_rev(r) for r in rows]
        rows.sort(key=lambda r: int(r.get("revision_no") or 0))
        return rows

    async def get_current_revision(self, requirement_id, stage_id: str,
                                   codebase_id: str = None) -> Optional[dict]:
        """当前指针所指的版本。历史数据可能没有 `current` 标记，此时取最后一版。"""
        rows = await self.list_stage_revisions(requirement_id, stage_id, codebase_id)
        if not rows:
            return None
        current = [r for r in rows if str(r.get("status") or "") == "current"]
        return (current or rows)[-1]

    async def get_stage_revision(self, requirement_id, stage_id: str,
                                 codebase_id: str, revision_no: int) -> Optional[dict]:
        try:
            rid = revision_rid(requirement_id, stage_id, codebase_id, revision_no)
        except (TypeError, ValueError):
            return None
        return _norm_rev(select_one(await self._q(
            "SELECT * FROM $rid", {"rid": self._rid_obj(rid)})))

    async def set_revision_status(self, revision_rid_str: str, status: str,
                                  note: str = None) -> None:
        if status not in REVISION_STATUSES:
            raise ValueError(f"非法版本状态：{status!r}（允许 {sorted(REVISION_STATUSES)}）")
        rid = safe_rid(revision_rid_str, expect="stage_doc_revisions")
        patch: Dict[str, Any] = {"status": status}
        if note:
            patch["status_note"] = note
        await self._q("UPDATE $rid MERGE $patch",
                      {"rid": self._rid_obj(rid), "patch": patch})

    async def append_stage_revision(
            self, requirement_id, stage_id: str, codebase_id: str = None,
            content: str = "", *, source: str = "agent",
            actor_user: str = None, actor_label: str = None,
            actor_node: str = None, node_label: str = None,
            execution_id: str = None, provider: str = None, model: str = None,
            config_version: str = None, base_revision: int = None,
            status: str = "current", note: str = None) -> dict:
        """追加一版正文。返回新记录；内容与上一版相同时返回 `unchanged=True`。

        `status` 由调用方决定：默认 `current`（移动指针）；并发冲突时传 `conflict`
        （留在链上但不移动指针）；迟到结果传 `superseded`（有更新版本时只留痕）。
        """
        if source not in REVISION_SOURCES:
            raise ValueError(f"非法版本来源：{source!r}（允许 {sorted(REVISION_SOURCES)}）")
        if status not in REVISION_STATUSES:
            raise ValueError(f"非法版本状态：{status!r}（允许 {sorted(REVISION_STATUSES)}）")

        mid = norm_mid(requirement_id)
        cb = codebase_id or ""
        rows = await self.list_stage_revisions(mid, stage_id, cb)
        last = rows[-1] if rows else None
        digest = content_hash(content)

        # 内容没变 = 没有新版本（重传 / 无改动的重复保存）。不涨版本号，
        # 否则每次断线重发都会在变更记录里堆一条「无变化」。
        if last is not None and last.get("content_hash") == digest \
                and str(last.get("status") or "") != "conflict":
            logger.debug("版本内容未变，不新增：%s/%s r%s",
                         mid, stage_id, last.get("revision_no"))
            return {**last, "unchanged": True}

        no = int((last or {}).get("revision_no") or 0) + 1
        diff = diff_summary((last or {}).get("content") or "", content)
        now = datetime.now().isoformat()

        # 新版本成为 current 时，旧 current 降级为 superseded（指针语义：全局只有一版 current）
        if status == "current":
            for r in rows:
                if str(r.get("status") or "") == "current":
                    await self.set_revision_status(r["id"], "superseded")

        data = {
            "requirement_id": mid,
            "stage_id": stage_id,
            "codebase_id": cb,
            "revision_no": no,
            "content": content or "",
            "content_hash": digest,
            "content_length": len(content or ""),
            "base_revision": base_revision,
            "source": source,
            "status": status,
            "actor_user": actor_user,
            "actor_label": actor_label or actor_user,
            "actor_node": actor_node,
            "node_label": node_label or actor_node,
            "execution_id": execution_id,
            "provider": provider,
            "model": model,
            "config_version": config_version,
            "diff": diff,
            "note": note,
            "created_at": now,
        }
        rid = revision_rid(mid, stage_id, cb, no)
        try:
            await self._q("CREATE $rid CONTENT $data",
                          {"rid": self._rid_obj(rid), "data": data})
        except Exception as e:
            # 并发追加同一个版本号（两个执行同时判定 last+1）：重算一次版本号。
            # 只重试一次——连续两次撞上说明有更底层的重复写入，报错比静默覆盖好。
            logger.warning("版本号冲突（%s r%s），重算后重试：%s", stage_id, no, e)
            rows = await self.list_stage_revisions(mid, stage_id, cb)
            last_no = int((rows[-1] if rows else {}).get("revision_no") or 0)
            no = last_no + 1
            data["revision_no"] = no
            rid = revision_rid(mid, stage_id, cb, no)
            await self._q("CREATE $rid CONTENT $data",
                          {"rid": self._rid_obj(rid), "data": data})
        return _norm_rev({**data, "id": rid})


# ---------------------------------------------------------------------------
# 指针对账（apply_result 两写之间的崩溃兜底）
# ---------------------------------------------------------------------------
# apply_result 的写回顺序是「先 append_stage_revision 写版本链、再 upsert_stage_state
# 写指针」，db_core._exec 的重试只覆盖单次操作——两个 await 之间进程崩溃会留下
# 「有版本、没状态」：产出在界面彻底消失、pending / 门禁按没跑过算。版本链是不可变
# 唯一历史（本模块红线），所以崩溃窗口可以事后修复：把链上 status=current 且指针
# 没跟上的版本回放到状态指针上。
_POINTER_RECONCILE_LIMIT = 50


async def reconcile_pointer_lag(db, hours: int = 24) -> int:
    """对账「有版本、没指针」的阶段状态。返回补齐的条数。

    只回放**内容与署名指针**（draft_content / last_* 字段）；reflection、gate 结论、
    changed_files 等随执行 payload 下发的派生字段在崩溃时已丢失，不伪造——反思缺失
    会走 reflection_stale 重新判定，契约回归按现有代码重算，语义自洽。

    范围限定：status=current 且 execution_id 非空（Agent 结果路径；人工编辑路径
    本就在同一进程内连续写，不走这里）且 created_at 在 window 内（默认 24h），
    避免全表扫描。指针已 ≥ 该版本号的跳过（幂等，可周期调用）。
    """
    from datetime import timedelta

    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
    rows = parse_records(await db._q(
        "SELECT * FROM stage_doc_revisions WHERE status = 'current' "
        "AND execution_id IS NOT NONE AND created_at > $cutoff LIMIT $limit",
        {"cutoff": cutoff, "limit": _POINTER_RECONCILE_LIMIT}))
    fixed = 0
    for rev in rows:
        # Python 侧再过滤一次：不依赖 SurrealQL 方言对 IS NOT NONE / 时间比较的
        # 具体行为，过滤条件与查询保持同一口径。
        if str(rev.get("status") or "") != "current" \
                or not rev.get("execution_id") \
                or str(rev.get("created_at") or "") <= cutoff:
            continue
        mid = str(rev.get("requirement_id") or "")
        sid = str(rev.get("stage_id") or "")
        cb = str(rev.get("codebase_id") or "")
        rev_no = int(rev.get("revision_no") or 0)
        if not mid or not sid or rev_no <= 0:
            continue
        # 单一事实源：record id 只认 stage_state_rid（控制面快照同款）
        from .backend import stage_state_rid
        rid = stage_state_rid(mid, sid, cb or None)
        state = await db.get_stage_state(rid)
        if state and int(state.get("last_revision_no") or 0) >= rev_no:
            continue  # 指针已跟上（正常路径 / 已对账）
        patch = {
            "requirement_id": mid,
            "stage_id": sid,
            "codebase_id": cb,
            "draft_content": rev.get("content") or "",
            "last_revision_no": rev_no,
            "last_doc_hash": rev.get("content_hash"),
            "last_actor": rev.get("actor_user") or rev.get("actor_node"),
            "last_actor_label": rev.get("actor_label") or rev.get("node_label"),
            "last_node": rev.get("actor_node"),
            "last_node_label": rev.get("node_label"),
            "last_model": rev.get("model"),
            "last_run_id": rev.get("execution_id"),
            "last_revision_at": rev.get("created_at"),
        }
        if state:
            # 已有状态记录（旧指针落后）：MERGE 只动指针与署名，不覆盖其余字段
            patch["last_actor_note"] = "指针对账补齐（版本链为准）"
            await db._q("UPDATE $rid MERGE $patch",
                        {"rid": db._rid_obj(rid), "patch": patch})
        else:
            # 状态记录整个缺失（upsert 前崩溃）：按草稿重建最小状态。
            # minor_version 取 0 保守起步——版本号链仍是权威，这里只是看板指针。
            full = {**patch, "status": "draft", "minor_version": 0,
                    "created_at": rev.get("created_at") or datetime.now().isoformat(),
                    "token_usage": {}}
            await db._q("UPSERT $rid CONTENT $data",
                        {"rid": db._rid_obj(rid), "data": full})
        fixed += 1
        logger.warning("指针对账：%s/%s 补齐到 r%s（execution=%s）",
                       mid, sid, rev_no, rev.get("execution_id"))
    return fixed
