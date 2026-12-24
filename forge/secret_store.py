"""供应商密钥的历史 `.env` 托管工具（保留用于兼容与清理旧记录）。

2026-12-22 起：LLM 配置页粘贴的明文 `api_key` 直接存入 `providers` 表（不再经过
本模块转成引用）；`${VAR}` 引用仍受支持，由 `env_expand.py` 在运行时插值。

本模块保留两件事：
- 兼容已存在的旧记录 `${FORGE_PROVIDER_KEY_<NAME>}`（仍能通过 `env_expand` 从
  `.env` / 进程环境解析出值）；
- 读取 / 清理这些旧托管行：`remove_provider_key()` 在删除供应商或改值时清理 `.env`，
  不残留失效密钥。`save_provider_key()` 仅为兼容旧调用保留。

变量命名：`FORGE_PROVIDER_KEY_<NAME 大写>`；`.env` 已被 `.gitignore` 排除，权限 0600。
写文件纪律（供 `save_provider_key` 使用）：只改目标变量行、原子替换、单引号转义，
日志与异常里绝不出现密钥原文。
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = _PROJECT_ROOT / ".env"

_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_PREFIX = "FORGE_PROVIDER_KEY_"

# `.env` 是进程级共享资源：并发保存两个供应商时不能交叉覆盖（read-modify-write）。
_ENV_LOCK = threading.Lock()


def env_file_path() -> Path:
    """`.env` 路径；`FORGE_ENV_FILE` 可覆盖（测试 / 非默认部署目录用）。"""
    override = (os.environ.get("FORGE_ENV_FILE") or "").strip()
    return Path(override) if override else DEFAULT_ENV_FILE


def provider_key_env_name(name: str) -> str:
    """供应商 `name` 对应的密钥环境变量名（固定规则，便于幂等覆盖与清理）。"""
    n = str(name or "").strip()
    if not _PROVIDER_NAME_RE.match(n):
        raise ValueError(f"非法的供应商名: {name!r}（仅允许字母/数字/下划线，≤64 字符）")
    return f"{_PREFIX}{n.upper()}"


def _env_line(var: str, value: str) -> str:
    """生成 `.env` 行。安全字符裸写；其余用单引号包住并转义单引号（bash source 兼容）。"""
    if re.match(r"^[A-Za-z0-9._:/+=@-]+$", value):
        body = value
    else:
        body = "'" + value.replace("'", "'\\''") + "'"
    return f"{var}={body}"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _upsert_line(var: str, line_value: str, path: Path) -> None:
    """在 `.env` 中替换 `var=` 行（没有则追加），保留其它内容与注释。"""
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = existing.splitlines()
    pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(var)}\s*=")
    replaced = False
    out = []
    for line in lines:
        if pat.match(line):
            if not replaced:
                out.append(line_value)
                replaced = True
            # 重复定义同一变量的旧行一并丢弃，避免「后出现的覆盖前面的」
            continue
        out.append(line)
    if not replaced:
        out.append(line_value)
    text = "\n".join(out) + "\n"
    _write_atomic(path, text)


def save_provider_key(name: str, secret: str, env_file: Optional[Path] = None) -> Optional[str]:
    """（历史兼容）把明文密钥落到 `.env` 并注入当前进程环境；新流程不再调用。

    返回可写入 `providers` 表的 `${VAR}` 引用；空密钥返回 None（调用方保持原值）。
    """
    value = str(secret or "").strip()
    if not value:
        return None
    if "\n" in value or "\r" in value:
        raise ValueError("api_key 不能包含换行符")
    var = provider_key_env_name(name)
    path = Path(env_file) if env_file else env_file_path()
    with _ENV_LOCK:
        _upsert_line(var, _env_line(var, value), path)
    # 进程内立即生效：运行中的后端 / 投影代理配置都靠 os.environ 解析 ${VAR}
    os.environ[var] = value
    logger.info("已将供应商 %s 的密钥保存到 %s（变量 %s）", name, path, var)
    return f"${{{var}}}"


def remove_provider_key(name: str, env_file: Optional[Path] = None) -> bool:
    """移除某个供应商的自动托管密钥（删供应商 / 切换到别的引用后调用，best-effort）。"""
    try:
        var = provider_key_env_name(name)
    except ValueError:
        return False
    path = Path(env_file) if env_file else env_file_path()
    with _ENV_LOCK:
        if not path.exists():
            os.environ.pop(var, None)
            return False
        lines = path.read_text(encoding="utf-8").splitlines()
        pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(var)}\s*=")
        kept = [line for line in lines if not pat.match(line)]
        changed = len(kept) != len(lines)
        if changed:
            text = "\n".join(kept) + ("\n" if kept else "")
            _write_atomic(path, text)
    os.environ.pop(var, None)
    return changed
