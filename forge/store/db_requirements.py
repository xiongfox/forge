"""需求实体 CRUD 与需求文档 / 引用快照。"""

import logging

from datetime import datetime
from typing import (
    Optional,
    Dict,
    Any,
    List,
)
from ..stage_references import purge_orphan_references

from .common import (
    norm_mid,
    parse_records,
    record_id_to_str,
    select_one,
)

logger = logging.getLogger(__name__)

class RequirementsRepoMixin:
    """需求实体 CRUD 与需求文档 / 引用快照。"""

    async def list_requirements(self) -> List[dict]:
        # P2-1：列表不返回正文 content（避免大负载）；正文改由 per-id GET 按需取回。
        # clarification 体量小（≤5 题），随列表返回，供前端渲染「澄清提示」徽标。
        res = await self._exec(lambda db: db.query(
            "SELECT id, name, created_at, updated_at, doc_path, doc_name, collaborators, clarification, owner, priority, due, status, closed_reason FROM requirements WHERE status != 'archived' OR status = NONE ORDER BY created_at DESC"
        ))
        records = parse_records(res)
        for r in records:
            # surrealdb SDK 可能返回 RecordID 对象，统一转字符串
            if r.get("id") is not None and not isinstance(r["id"], str):
                r["id"] = record_id_to_str(r["id"])
        return records

    async def list_archived_requirements(self) -> List[dict]:
        """回收站：仅 status=archived 的软删需求（关联数据全保留，可恢复）。

        与 list_requirements 严格互补——后者 `WHERE status != 'archived' OR status = NONE`，
        这里 `WHERE status = 'archived'`，两者并集才是全量需求，避免回收站漏项。
        按 updated_at 倒序：最近归档的排最前，符合「刚删的想找回」的使用场景。
        """
        res = await self._exec(lambda db: db.query(
            "SELECT id, name, created_at, updated_at, doc_path, doc_name, collaborators, clarification, owner, priority, due, status, closed_reason FROM requirements WHERE status = 'archived' ORDER BY updated_at DESC"
        ))
        records = parse_records(res)
        for r in records:
            if r.get("id") is not None and not isinstance(r["id"], str):
                r["id"] = record_id_to_str(r["id"])
        return records

    async def get_requirement(self, requirement_id: str) -> Optional[dict]:
        # 归一化：见 norm_mid 注释——不归一化会查不到需求，使调研/规划在「无需求正文」下臆造。
        # rid 走 RecordID 参数绑定（P0-1：db.select 对字符串 rid 是内联进 SQL 的，不可用于
        # 用户可控 id）。
        result = await self._q("SELECT * FROM $rid",
                               {"rid": self._rid_obj(norm_mid(requirement_id))})
        rec = select_one(result)
        if rec is not None and rec.get("id") is not None and not isinstance(rec["id"], str):
            rec["id"] = record_id_to_str(rec["id"])
        return rec

    async def create_requirement(self, requirement_id: str, title: str, content: str,
                             collaborators: Optional[List[str]] = None,
                             clarification: Optional[Dict[str, Any]] = None,
                             owner: Optional[str] = None,
                             priority: Optional[str] = None,
                             due: Optional[str] = None,
                             status: Optional[str] = None) -> dict:
        now = datetime.now().isoformat()
        data = {"name": title, "content": content, "created_at": now, "updated_at": now,
                "doc_path": None, "doc_name": None,
                "collaborators": list(collaborators or []),
                "owner": owner, "priority": priority, "due": due,
                "status": status or "open"}
        # 澄清轮（独立字段，绝不写回 content，见 forge/clarification.py）：None 不写，
        # 避免给未触发澄清的需求凭空种一个空字段。
        if clarification is not None:
            data["clarification"] = clarification
        # 归一化（同 get_requirement）：接口层可能传裸 id（如 `d5cb1c27`），
        # 不补前缀会新建出 `d5cb1c27:` 这种非 requirements 表的记录。
        await self._q("CREATE $rid CONTENT $data",
                      {"rid": self._rid_obj(norm_mid(requirement_id)), "data": data})
        return {"id": requirement_id, **data}

    async def update_requirement(self, requirement_id: str, title: Optional[str] = None,
                             content: Optional[str] = None,
                             references: Optional[List[dict]] = None,
                             collaborators: Optional[List[str]] = None,
                             clarification: Optional[Dict[str, Any]] = None,
                             owner: Optional[str] = None,
                             priority: Optional[str] = None,
                             due: Optional[str] = None,
                             status: Optional[str] = None,
                             closed_reason: Optional[str] = None) -> dict:
        """更新需求的标题/原文/参考引用/协作人员/澄清/生命周期字段（均可选，仅更新传入字段）。返回更新后的完整记录。

        references：需求级「文件引用」列表（外部接口 / 三方平台地址 / 参考文件等），
        结构见 server 端 RequirementReference。仅当显式传入时才覆盖，避免误清空既有引用。
        collaborators：协作人员（users 表 record id 列表），仅当显式传入时才覆盖。
        clarification：澄清字段（intake 澄清轮），仅当显式传入时才覆盖。
        owner / priority / due / status / closed_reason：需求生命周期字段（见 db 层注释）。
        """
        now = datetime.now().isoformat()
        data: Dict[str, Any] = {"updated_at": now}
        if clarification is not None:
            data["clarification"] = clarification
        if title is not None:
            data["name"] = title
        if owner is not None:
            data["owner"] = owner
        if priority is not None:
            data["priority"] = priority
        if due is not None:
            data["due"] = due
        if status is not None:
            data["status"] = status
            # 关闭/归档时记录时间；重新打开时清空关闭原因与时间
            if status in ("closed", "archived"):
                data["closed_at"] = now
            else:
                data["closed_at"] = None
                data["closed_reason"] = None
        if closed_reason is not None:
            data["closed_reason"] = closed_reason
        if content is not None:
            data["content"] = content
            # P1 孤儿引用回收：正文中的 (ref:<id>) 标记是引用关系的唯一事实源。
            # 凡本次更新改动了正文，就以标记为准回收「列表里有、正文已无标记」的
            # 孤儿引用（用户直接编辑正文删掉标记的场景——CitationList 删除流之外
            # 的反向守护）。孤儿不回收会持续注入每阶段 prompt（噪音 + token）。
            refs_in = references
            if refs_in is None:
                cur = await self.get_requirement(requirement_id) or {}
                refs_in = cur.get("references")
            if refs_in:
                kept = purge_orphan_references(content, refs_in)
                if len(kept) != len(refs_in):
                    data["references"] = kept
        if references is not None and "references" not in data:
            data["references"] = references
        if collaborators is not None:
            data["collaborators"] = list(collaborators)
        # MERGE 部分更新（等价原 SET f=$v 逐字段语义），rid 走 RecordID 参数绑定
        # 归一化（见 norm_mid）：裸 id 不补前缀会被 safe_rid 判非法 → 更新 400，
        # 而 get_requirement 能查到（它自己归一化了），表现为「读得到、改不了」。
        await self._q("UPDATE $rid MERGE $data",
                      {"rid": self._rid_obj(norm_mid(requirement_id)), "data": data})
        # 回读最新记录，便于前端直接刷新
        rec = await self.get_requirement(requirement_id)
        if rec is None:
            raise ValueError(f"需求 {requirement_id} 不存在或更新失败")
        return rec

    async def remove_collaborator_everywhere(self, user_id: str) -> int:
        """账号删除后，清理所有需求中残留的该用户协作人 id。

        旧实现只删 users / sessions，需求里的 collaborators 会留下悬空 id：侧栏照常
        把它显示成协作者，但协作人多选框没有对应按钮，用户既看不见也删不掉。
        兼容「裸 id」与「users:<id>」两种写法，返回被修正的需求条数。
        """
        uid = str(user_id)
        if not uid.startswith("users:"):
            uid = f"users:{uid}"
        res = await self._q("SELECT id, collaborators FROM requirements")
        cleaned = 0
        for rec in parse_records(res):
            rid = rec.get("id")
            if not rid:
                continue
            cur = [str(c) for c in (rec.get("collaborators") or [])]
            nxt = [c for c in cur if c != uid and f"users:{c}" != uid]
            if len(nxt) == len(cur):
                continue
            await self._q("UPDATE $rid SET collaborators = $next",
                          {"rid": self._rid_obj(norm_mid(str(rid))), "next": nxt})
            cleaned += 1
        return cleaned

    async def delete_requirement(self, requirement_id: str) -> bool:
        """删除需求实体（不含阶段状态 / 代码库绑定等关联数据，由调用方按需清理）。

        归一化不可省：`DELETE /api/requirements/{id}` 的前置鉴权走 get_requirement（内部
        归一化，裸 id 也能查到），若这里不过 norm_mid，裸 id 会被 safe_rid 判非法 →
        明明存在却返回「非法的 record id」，需求永远删不掉。
        """
        await self._q("DELETE $rid", {"rid": self._rid_obj(norm_mid(requirement_id))})
        return True

    async def archive_requirement(self, requirement_id: str,
                                  reason: Optional[str] = None) -> dict:
        """软删：标记 status=archived，不物理删除，保留全部关联数据（阶段/台账/副本）。

        与 delete_requirement（物理删）分离：常规「删除」入口应走软删，物理删仅供
        管理员显式清库。归档原因可选，落入 closed_reason 供回收站展示。
        """
        now = datetime.now().isoformat()
        await self._q("UPDATE $rid MERGE $data", {
            "rid": self._rid_obj(norm_mid(requirement_id)),
            "data": {"status": "archived", "archived_at": now,
                     "closed_reason": reason, "updated_at": now},
        })
        return await self.get_requirement(requirement_id)

    async def update_reference_snapshot(self, requirement_id: str,
                                        ref_id: str, snapshot: dict) -> dict:
        """把单条 url 引用的快照写回需求 references 列表（服务端预取 + 快照缓存）。

        按 ref_id 定位条目，整体替换其 snapshot 字段；ref 不存在（如已被删除）
        静默返回当前记录，不报错——预取是后台任务，不该因竞态炸掉。
        """
        rec = await self.get_requirement(requirement_id)
        if rec is None:
            raise ValueError(f"需求 {requirement_id} 不存在")
        refs = list(rec.get("references") or [])
        hit = False
        for r in refs:
            if (r or {}).get("id") == ref_id and (r or {}).get("kind") == "url":
                r["snapshot"] = snapshot
                hit = True
                break
        if hit:
            await self._q("UPDATE $rid MERGE $data", {
                "rid": self._rid_obj(norm_mid(requirement_id)),
                "data": {"references": refs, "updated_at": datetime.now().isoformat()},
            })
        return await self.get_requirement(requirement_id)

    async def set_requirement_doc(self, requirement_id: str, doc_path: str, doc_name: str) -> None:
        """记录需求对应的本地 Markdown 文档文件名（含 doc_updated_at）。"""
        now = datetime.now().isoformat()
        await self._q("UPDATE $rid MERGE $data", {
            "rid": self._rid_obj(norm_mid(requirement_id)),
            "data": {"doc_path": doc_path, "doc_name": doc_name, "doc_updated_at": now},
        })

    async def clear_requirement_doc(self, requirement_id: str) -> None:
        """清除需求文档路径字段（删除需求或文档时调用）。"""
        await self._q("UPDATE $rid MERGE $data", {
            "rid": self._rid_obj(norm_mid(requirement_id)),
            "data": {"doc_path": None, "doc_name": None, "doc_updated_at": None},
        })
