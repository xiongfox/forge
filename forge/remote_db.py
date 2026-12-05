"""RemoteForgeDB：执行期的远端数据访问适配器（读快照 / 写缓冲 / 全程不出网）。

## 为什么需要它

控制面与执行面分离后，本地 ForgeAgent **不持有任何数据库凭据**（边界 B3）。
但执行链（`runners` / `build_sandbox` / `ledger` / `repo_state`）本来就要读需求正文、
代码库绑定、上游产出、阶段覆盖、评审发现——这些读全部经 `self.forge_db` / `self.state`。

于是这里不做「改写执行链」，而是**换掉它依赖的那个对象**：

- 读：命中一次拉取的执行快照（`GET /api/agent/tasks/{id}/snapshot`）；
- 写：进内存缓冲，运行结束后由结果提交（`POST /api/agent/tasks/{id}/result`）一次性上行。

一次运行要么整体落库，要么整体不落，不存在「跑到一半写了三张表」的半写状态；
断网也能跑完，结果先进本地 outbox 再重传。

## 为什么读 miss 要报错而不是回落「最新值」

执行途中管理员可能改模板 / 角色 / 覆盖配置。若 miss 时回落最新值，一次产出就可能
由两版配置拼出来，且事后无法从产出本身看出这件事。故快照命中失败即抛
`SnapshotMiss`——这是「本次运行缺了输入」的确定性故障，必须让它可见。

## 为什么 StageStateStore 能直接接上

`StageStateStore(forge_db=…)` 会把存储委派给 `SurrealStorageBackend`，后者只用
`ensure_schema` / `get_stage_state` / `list_stage_states` / `upsert_stage_state`
四个原语（rid 由 `store.backend.stage_state_rid` 统一生成）。这里按同一契约实现，
状态层（草稿 / 确认 / 迭代 / 反思历史）的逻辑一行不改地复用。
"""

import copy
import logging
from typing import Any, Dict, List, Optional

from .store.backend import stage_state_rid
from .store.common import norm_mid, review_findings_rid, review_scope_rid

logger = logging.getLogger(__name__)

# 结果提交里允许出现的写分区（闭集）。多写一类必须在服务端应用器里同步实现，
# 否则会被静默丢弃——这正是「点了没反应」类故障的来源，故用闭集显式拒绝。
WRITE_SECTIONS = ("stage_states", "review_findings", "review_scope", "runs", "task_results")


class SnapshotMiss(KeyError):
    """快照里缺少本次执行必需的输入。"""


class RemoteForgeDB:
    """执行期数据访问：读走快照索引，写进内存缓冲，全程不出网。"""

    def __init__(self, snapshot: Dict[str, Any], local_paths: Dict[str, str] = None):
        """snapshot：服务端下发的执行快照；local_paths：节点本地的「逻辑库 id → 路径」映射。

        local_paths 只在本进程内存里合成到 binding 上（B4：路径不上行），
        判据代码（`repo_state.local_state` / `build_sandbox` / `ledger.endpoints`）
        读到的仍是一个完整 binding，因此零改动。
        """
        self.snapshot = snapshot or {}
        self._local_paths = dict(local_paths or {})

        self.requirement_id = norm_mid(self.snapshot.get("requirement_id") or "")
        self.config_version = self.snapshot.get("config_version")
        self.execution_id = self.snapshot.get("execution_id")

        requirement = self.snapshot.get("requirement")
        self._requirement = copy.deepcopy(requirement) if requirement else None

        self._bindings = self._index_bindings(self.snapshot.get("bindings") or [])

        self._overrides = copy.deepcopy(self.snapshot.get("overrides") or {})
        self._custom_stages = copy.deepcopy(self.snapshot.get("custom_stages") or [])
        self._templates = copy.deepcopy(self.snapshot.get("templates") or {})

        # 状态：同时维护「复合键视图」与「rid 视图」，两种契约各自命中
        self._states_by_key: Dict[tuple, Dict[str, Any]] = {}
        self._states_by_rid: Dict[str, Dict[str, Any]] = {}
        self._index_states(self.snapshot.get("states") or [])

        # 公域素材清单：抓取与落库都在控制面完成（「GET /api/media/<id>」先查库再读文件），
        # 节点只读这份快照。节点自己抓的图既没有入库记录、前端也取不到，故 save 不落库。
        self._media: List[Dict[str, Any]] = copy.deepcopy(self.snapshot.get("media") or [])

        review = self.snapshot.get("review") or {}
        self._review_findings = copy.deepcopy(review.get("findings") or {})
        self._review_scope = copy.deepcopy(review.get("scope") or {})

        self._writes: Dict[str, Any] = {
            "stage_states": {},
            "review_findings": {},
            "review_scope": {},
            "runs": {},
            # 三类本地操作（review_collect / ledger_recheck / reference_refresh）的返回值。
            # 它们不改写产出正文，只是把「本机算出来的事实」带回控制面供人查看。
            "task_results": {},
        }
        logger.info(
            "RemoteForgeDB 就绪：requirement=%s 状态 %d 条 绑定 %d 个 自定义阶段 %d 个 "
            "覆盖 %d 条（execution=%s config_version=%s）",
            self.requirement_id or "-", len(self._states_by_rid), len(self._bindings),
            len(self._custom_stages), len(self._overrides), self.execution_id,
            self.config_version,
        )

    # ------------------------------------------------------------------
    # 索引
    # ------------------------------------------------------------------
    def _index_bindings(self, bindings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """绑定补本地路径：key 依次尝试「完整 id → 裸 id」，命中即合入 local_path。"""
        out = []
        for b in bindings:
            rec = copy.deepcopy(b)
            rec.setdefault("id", "")
            rec.pop("local_path", None)  # 服务端已剥除；防御快照里残留
            full = str(rec.get("id") or "")
            bare = full.split(":", 1)[1] if ":" in full else full
            for key in (full, bare, rec.get("name")):
                if key and key in self._local_paths:
                    rec["local_path"] = self._local_paths[key]
                    break
            out.append(rec)
        return out

    def _index_states(self, states: List[Dict[str, Any]]) -> None:
        for item in states:
            sid = item.get("stage_id") or ""
            cb = item.get("codebase_id") or ""
            rec = copy.deepcopy(item.get("state") or {})
            rec.setdefault("stage_id", sid)
            rec["codebase_id"] = cb
            rec.setdefault("requirement_id", self.requirement_id)
            self._states_by_key[(sid, cb)] = rec
            self._states_by_rid[stage_state_rid(self.requirement_id, sid, cb)] = rec

    # ------------------------------------------------------------------
    # 生命周期原语（SurrealStorageBackend 契约）
    # ------------------------------------------------------------------
    async def ensure_schema(self) -> None:
        """快照模式下无 schema 可建；保留方法以兼容 StorageBackend 调用点。"""
        return None

    async def get_stage_state(self, record_id: str) -> Optional[Dict[str, Any]]:
        """按 rid 取状态：命中返回副本，未命中返回 None（「本阶段还没跑过」是正常态）。"""
        rec = self._states_by_rid.get(str(record_id))
        return copy.deepcopy(rec) if rec is not None else None

    async def list_stage_states(self, requirement_id) -> Dict[tuple, Dict[str, Any]]:
        """复合键视图 `(stage_id, codebase_id)`；只返回本需求的状态。"""
        mid = norm_mid(requirement_id)
        if mid != self.requirement_id:
            return {}
        return {k: copy.deepcopy(v) for k, v in self._states_by_key.items()}

    async def upsert_stage_state(self, record_id: str, data: Dict[str, Any]) -> None:
        rid = str(record_id)
        payload = dict(data or {})
        # 同一运行内多次保存（草稿 → 反思刷新）按 rid 覆盖，与 DB 语义一致
        self._writes["stage_states"][rid] = payload
        self._states_by_rid[rid] = payload
        sid = payload.get("stage_id")
        if sid:
            self._states_by_key[(sid, payload.get("codebase_id") or "")] = payload

    async def delete_stage_states(self, requirement_id, except_stage_ids=()) -> int:
        raise PermissionError("Agent 执行期不允许删除阶段产出（请走控制面接口）")

    async def delete_stage_state_for_stage(self, requirement_id, stage_id: str) -> int:
        raise PermissionError("Agent 执行期不允许删除阶段产出（请走控制面接口）")

    # ------------------------------------------------------------------
    # 需求 / 绑定
    # ------------------------------------------------------------------
    # ---- 公域素材（只读快照）----
    async def list_media(self, requirement_id, limit: int = 100) -> List[Dict[str, Any]]:
        """本需求的素材池，来自控制面下发的快照（抓取已在控制面完成并落库）。"""
        return [dict(m) for m in self._media[:limit]]

    async def save_media(self, rec: Dict[str, Any]) -> Optional[dict]:
        """节点侧不落库：返回 None，让调用方把该候选当作「未入库」跳过。

        不抛异常是刻意的——`harvest` 的抓取循环对单个候选失败是「跳过继续」，
        抛异常会把整轮素材准备打断（最终提示词里连已有清单都拿不到）。
        """
        return None

    async def get_requirement(self, requirement_id) -> Optional[dict]:
        mid = norm_mid(requirement_id)
        if self._requirement is None:
            raise SnapshotMiss(f"执行快照缺少需求正文：{mid}")
        if mid != self.requirement_id:
            raise SnapshotMiss(
                f"执行快照只含需求 {self.requirement_id}，请求的是 {mid}——"
                f"一次快照只服务一次运行，跨需求读取属于越界")
        return copy.deepcopy(self._requirement)

    async def list_codebase_bindings(self, requirement_id) -> List[Dict[str, Any]]:
        mid = norm_mid(requirement_id)
        if mid != self.requirement_id:
            return []
        return copy.deepcopy(self._bindings)

    # ------------------------------------------------------------------
    # 阶段覆盖 / 自定义阶段 / 模板
    # ------------------------------------------------------------------
    async def list_stage_overrides(self, requirement_id) -> Dict[str, Dict[str, Any]]:
        return copy.deepcopy(self._overrides)

    async def get_stage_override(self, requirement_id, stage_id: str) -> Optional[dict]:
        rec = (self._overrides or {}).get(stage_id)
        return copy.deepcopy(rec) if rec is not None else None

    async def list_custom_stages(self, requirement_id) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._custom_stages)

    async def list_all_custom_stages(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._custom_stages)

    async def get_stage_template(self, stage_id: str) -> Optional[dict]:
        rec = (self._templates or {}).get(stage_id)
        return copy.deepcopy(rec) if rec is not None else None

    async def list_stage_templates(self) -> list:
        return copy.deepcopy(list((self._templates or {}).values()))

    # ------------------------------------------------------------------
    # 评审：发现与范围状态
    # ------------------------------------------------------------------
    def _findings_rid(self, requirement_id) -> str:
        return review_findings_rid(requirement_id)

    def _scope_rid(self, requirement_id, codebase_id: str = None) -> str:
        """与 `ReviewRepoMixin._scope_rid` 同口径（唯一生成点在 `store.common`）。"""
        return review_scope_rid(requirement_id, codebase_id)

    async def get_review_findings(self, requirement_id) -> Optional[dict]:
        rid = self._findings_rid(requirement_id)
        buffered = self._writes["review_findings"].get(rid)
        if buffered is not None:
            return copy.deepcopy(buffered)
        rec = self._review_findings.get(rid)
        return copy.deepcopy(rec) if rec is not None else None

    async def save_review_findings(self, requirement_id, content_hash: str,
                                  findings: List[dict]) -> dict:
        rid = self._findings_rid(requirement_id)
        rec = {"requirement_id": norm_mid(requirement_id),
               "content_hash": content_hash,
               "findings": [dict(f) for f in (findings or [])]}
        self._writes["review_findings"][rid] = rec
        return copy.deepcopy(rec)

    async def patch_review_finding(self, requirement_id, finding_id: str,
                                   patch: Dict[str, Any]) -> Optional[dict]:
        """逐条采纳 / 修复状态回写：先就地改内存副本，再整体进缓冲。"""
        doc = await self.get_review_findings(requirement_id) or {}
        findings = doc.get("findings") or []
        hit = None
        for f in findings:
            if str(f.get("id")) == str(finding_id):
                f.update(patch or {})
                hit = f
                break
        if hit is None:
            return None
        rid = self._findings_rid(requirement_id)
        doc["findings"] = findings
        self._writes["review_findings"][rid] = doc
        return copy.deepcopy(hit)

    async def get_review_scope_state(self, requirement_id, codebase_id: str = None) -> Optional[dict]:
        rid = self._scope_rid(requirement_id, codebase_id)
        buffered = self._writes["review_scope"].get(rid)
        if buffered is not None:
            return copy.deepcopy(buffered.get("data"))
        rec = self._review_scope.get(rid)
        return copy.deepcopy(rec) if rec is not None else None

    async def save_review_scope_state(self, requirement_id, data: dict,
                                      codebase_id: str = None) -> None:
        rid = self._scope_rid(requirement_id, codebase_id)
        self._writes["review_scope"][rid] = {
            "requirement_id": norm_mid(requirement_id),
            "codebase_id": codebase_id or "",
            "data": dict(data or {}),
        }

    async def delete_review_scope_state(self, requirement_id, codebase_id: str = None) -> None:
        rid = self._scope_rid(requirement_id, codebase_id)
        self._writes["review_scope"][rid] = {
            "requirement_id": norm_mid(requirement_id),
            "codebase_id": codebase_id or "",
            "data": None,
        }

    # ------------------------------------------------------------------
    # 运行埋点
    # ------------------------------------------------------------------
    def record_run(self, run: Dict[str, Any]) -> None:
        """stage_runs 进缓冲：同一 attempt_no 覆盖（start → 终态共三次写）。"""
        attempt = (run or {}).get("attempt_no")
        if not attempt:
            raise ValueError("record_run 缺少 attempt_no")
        self._writes["runs"][attempt] = dict(run)

    def save_task_result(self, key: str, value: Any) -> None:
        """本地操作的返回值进缓冲，随结果提交上行。

        key 用任务语义命名（如 `review_collect` / `reference_refresh:<ref_id>`），
        同一 key 覆盖（同一次任务只跑一遍）。不接受空 key——那会让多类结果互相覆盖。
        """
        if not str(key or "").strip():
            raise ValueError("save_task_result 需要非空 key")
        self._writes["task_results"][str(key)] = value

    async def list_runs(self, requirement_id: str = None, stage: str = None,
                        limit: int = 0) -> List[Dict[str, Any]]:
        rows = list(self._writes["runs"].values())
        if requirement_id:
            mid = norm_mid(requirement_id)
            rows = [r for r in rows if norm_mid(r.get("requirement_id") or "") == mid]
        if stage:
            rows = [r for r in rows if r.get("stage_id") == stage]
        return rows[:limit] if limit > 0 else rows

    # ------------------------------------------------------------------
    # 结果收集
    # ------------------------------------------------------------------
    def collect(self) -> Dict[str, Any]:
        """把缓冲整理成结果提交的 `writes` 结构（与服务端应用器一一对应）。"""
        return {
            "stage_states": {rid: rec for rid, rec in self._writes["stage_states"].items()},
            "review_findings": {rid: rec for rid, rec in self._writes["review_findings"].items()},
            "review_scope": [v for v in self._writes["review_scope"].values()],
            "runs": [r for r in self._writes["runs"].values()],
            "task_results": dict(self._writes["task_results"]),
        }

    def has_writes(self) -> bool:
        return any(bool(v) for v in self._writes.values())

    # ------------------------------------------------------------------
    # 管理面方法：Agent 侧不可达
    # ------------------------------------------------------------------
    def __getattr__(self, name: str):
        """未实现的 ForgeDB 方法一律拒绝。

        为什么不静默返回 None：管理面方法（建用户 / 删需求 / 改绑定 / 改模板）在 Agent
        侧被误调用，说明有代码把控制面逻辑塞进了执行链。静默 None 会让它跑到下一行
        才炸在无关的地方；这里直接给出「Agent 无此权限」，故障点即调用点。
        """
        if name.startswith("_"):
            raise AttributeError(name)

        async def _denied(*args, **kwargs):
            raise PermissionError(
                f"RemoteForgeDB 不提供 {name}()：Agent 只读执行快照、只写运行结果，"
                f"管理面操作必须走控制面接口")

        return _denied


class RemoteRunStore:
    """`StageRunStore` 的远端替身：只做「进缓冲」，由结果提交统一上行。

    与 `StageRunStore` 的差异是刻意的——执行期不查库、不统计，只记录本次运行的
    三次覆盖写（start / 拦截 / 终态）。统计口径仍在服务端，避免两处算同一件事。
    """

    def __init__(self, remote: RemoteForgeDB):
        self._remote = remote

    async def upsert_run(self, run: Dict[str, Any]) -> None:
        self._remote.record_run(run)

    async def get_run(self, attempt_no: str) -> Optional[Dict[str, Any]]:
        for rec in self._remote.snapshot.get("runs") or []:
            if rec.get("attempt_no") == attempt_no:
                return dict(rec)
        return None

    async def list_runs(self, requirement_id: str = None, stage: str = None,
                        limit: int = 0) -> List[Dict[str, Any]]:
        return await self._remote.list_runs(requirement_id, stage, limit)
