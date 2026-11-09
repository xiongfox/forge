"""forge · 用户认证工具（零三方依赖）。

- 密码哈希：标准库 hashlib.pbkdf2_hmac（sha256 + 随机盐 + 10 万次迭代），
  存储格式 ``pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>``，避免引入 bcrypt/passlib。
- 会话令牌：secrets.token_urlsafe(32)，无状态随机串；会话本身（令牌 → 用户）落在
  SurrealDB 的 ``sessions`` 表，便于随时注销 / 列活动会话。

会话的存取在 stage_store.ForgeDB（users / sessions 两张表）；本模块只负责
「密码 ↔ 哈希」「令牌生成」这类纯函数。
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Optional

# 迭代次数：10 万次 pbkdf2-sha256 在普通机器上单次校验约数毫秒至十几毫秒，
# 兼顾安全性（暴力破解成本）与登录体验。
PBKDF2_ITERATIONS = 100_000

# 会话默认有效期（天）。本地工具设长一些，避免频繁重登；注销即时失效。
SESSION_TTL_DAYS = 30


def hash_password(password: str) -> str:
    """把明文密码哈希为可存储的字符串（含随机盐）。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    """恒定时间比对明文与存储哈希；stored 格式异常或为空一律判否。"""
    if not stored or "$" not in stored:
        return False
    try:
        _, iters_s, salt_hex, hash_hex = stored.split("$", 3)
        salt = bytes.fromhex(salt_hex)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters_s))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def generate_token() -> str:
    """生成会话令牌（URL 安全的 32 字节随机串）。"""
    return secrets.token_urlsafe(32)


def session_expiry() -> str:
    """返回会话过期时间（ISO 字符串）。"""
    return (datetime.now() + timedelta(days=SESSION_TTL_DAYS)).isoformat()
