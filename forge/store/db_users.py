"""用户与会话（users / sessions）。"""

import re
import logging

from datetime import datetime
from typing import (
    Optional,
    Dict,
    Any,
    List,
)

from .common import (
    parse_records,
    record_id_to_str,
    safe_rid,
    select_one,
)

logger = logging.getLogger(__name__)

class UsersRepoMixin:
    """用户与会话（users / sessions）。"""

    @staticmethod
    def _user_rid(user_id) -> str:
        """用户 id 归一化为 `users:<id>`（兼容裸 id / 带前缀 / RecordID 对象）。"""
        if user_id is None:
            return ""
        if not isinstance(user_id, str):
            tb = getattr(user_id, "table_name", None) or getattr(user_id, "tb", None)
            rid = getattr(user_id, "id", None)
            if tb and rid is not None:
                user_id = f"{tb}:{rid}"
            else:
                user_id = str(user_id)
        s = str(user_id)
        return s if s.startswith("users:") else f"users:{s}"

    async def count_users(self) -> int:
        res = await self._exec(lambda db: db.query("SELECT count() AS n FROM users GROUP ALL"))
        records = parse_records(res)
        if records and records[0].get("n") is not None:
            try:
                return int(records[0]["n"])
            except (TypeError, ValueError):
                return 0
        return 0

    async def get_user_by_username(self, username: str) -> Optional[dict]:
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM users WHERE username = $u LIMIT 1", {"u": username}
        ))
        records = parse_records(res)
        return records[0] if records else None

    async def get_user(self, user_id) -> Optional[dict]:
        rid = self._user_rid(user_id)
        if not rid:
            return None
        result = await self._q("SELECT * FROM $rid", {"rid": self._rid_obj(rid)})
        rec = select_one(result)
        if rec is not None and rec.get("id") is not None and not isinstance(rec["id"], str):
            rec["id"] = record_id_to_str(rec["id"])
        return rec

    async def list_users(self) -> List[dict]:
        """列出全部用户（不含 password_hash）。供协作人选择与前台用户管理。"""
        res = await self._exec(lambda db: db.query(
            "SELECT id, username, display_name, role, disabled, created_at, updated_at FROM users ORDER BY created_at ASC"
        ))
        records = parse_records(res)
        for r in records:
            if r.get("id") is not None and not isinstance(r["id"], str):
                r["id"] = record_id_to_str(r["id"])
        return records

    async def create_user(self, username: str, password: str, display_name: str = "",
                         role: str = "member") -> dict:
        """创建用户。用户名重复由库级唯一索引兜底，这里先显式查一次给友好报错。"""
        # 数据卫生：用户名虽只作数据值存储（rid 随机生成，无注入面），仍限制字符集，
        # 避免把 SurrealQL/HTML 载荷存进账号体系（P0-1 纵深防御的一环）。
        if not re.match(r"^[A-Za-z0-9_-]{1,32}$", username or ""):
            raise ValueError("用户名只能包含字母、数字、-、_（1-32 字符）")
        existing = await self.get_user_by_username(username)
        if existing:
            raise ValueError(f"用户名已存在：{username}")
        import uuid as _uuid
        uid = f"users:{_uuid.uuid4().hex[:8]}"
        now = datetime.now().isoformat()
        from ..auth import hash_password
        data = {
            "username": username,
            "display_name": display_name or username,
            "password_hash": hash_password(password),
            "role": role if role in ("admin", "member") else "member",
            "disabled": False,
            "created_at": now,
            "updated_at": now,
        }
        await self._q("CREATE $rid CONTENT $data",
                      {"rid": self._rid_obj(uid), "data": data})
        data["id"] = uid
        return data

    async def update_user(self, user_id, *, display_name: Optional[str] = None,
                          password: Optional[str] = None, role: Optional[str] = None,
                          disabled: Optional[bool] = None) -> dict:
        """更新用户资料（仅传入字段）。返回更新后的完整记录（不含 password_hash）。"""
        uid = safe_rid(self._user_rid(user_id), expect="users")
        data: Dict[str, Any] = {"updated_at": datetime.now().isoformat()}
        if display_name is not None:
            data["display_name"] = display_name
        if password is not None:
            from ..auth import hash_password
            data["password_hash"] = hash_password(password)
        if role is not None:
            data["role"] = role if role in ("admin", "member") else "member"
        if disabled is not None:
            data["disabled"] = bool(disabled)
        # MERGE 部分更新（等价原 SET 逐字段语义），rid 走 RecordID 参数绑定
        await self._q("UPDATE $rid MERGE $data",
                      {"rid": self._rid_obj(uid), "data": data})
        rec = await self.get_user(uid)
        if rec is None:
            raise ValueError(f"用户 {uid} 不存在")
        return rec

    async def delete_user(self, user_id) -> bool:
        uid = safe_rid(self._user_rid(user_id), expect="users")
        await self._q("DELETE $rid", {"rid": self._rid_obj(uid)})
        # 一并清理该用户的会话，避免残留令牌继续占用
        try:
            await self._q("DELETE sessions WHERE user = $u", {"u": uid})
        except Exception:
            pass
        return True

    async def ensure_admin(self, username: str = "admin", password: str = "admin123") -> bool:
        """首次启动种子：若 users 表为空，创建默认管理员账号。

        返回 True 表示「本次新创建了管理员」（调用方据此打印改密提醒）。
        """
        if await self.count_users() > 0:
            return False
        await self.create_user(username, password, display_name="管理员", role="admin")
        return True

    async def create_session(self, user_id, token: str) -> dict:
        """创建会话（令牌 → 用户），返回会话记录。"""
        from ..auth import session_expiry
        import uuid as _uuid
        # 纵深防御：user_id 过 users 表 rid 白名单（正常由已鉴权的 session 用户传入，
        # 这里保证即使上游漏校验也不会把畸形值写进 sessions）。
        uid = safe_rid(self._user_rid(user_id), expect="users")
        sid = f"sessions:{_uuid.uuid4().hex[:10]}"
        now = datetime.now().isoformat()
        data = {
            "token": token,
            "user": uid,
            "created_at": now,
            "expires_at": session_expiry(),
        }
        await self._q("CREATE $rid CONTENT $data",
                      {"rid": self._rid_obj(sid), "data": data})
        return data

    async def get_session_user(self, token: str) -> Optional[dict]:
        """按令牌取回对应用户（校验过期 / 账号禁用）。无效或过期返回 None。"""
        if not token:
            return None
        res = await self._exec(lambda db: db.query(
            "SELECT * FROM sessions WHERE token = $t LIMIT 1", {"t": token}
        ))
        records = parse_records(res)
        if not records:
            return None
        sess = records[0]
        exp = sess.get("expires_at")
        now_iso = datetime.now().isoformat()
        if exp and exp < now_iso:
            # 过期会话：清理后返回 None
            try:
                await self._exec(lambda db: db.query(
                    "DELETE sessions WHERE token = $t", {"t": token}
                ))
            except Exception:
                pass
            return None
        user = await self.get_user(sess.get("user"))
        if not user:
            return None
        if user.get("disabled"):
            return None
        return user

    async def delete_session(self, token: str) -> bool:
        if not token:
            return False
        await self._exec(lambda db: db.query(
            "DELETE sessions WHERE token = $t", {"t": token}
        ))
        return True
