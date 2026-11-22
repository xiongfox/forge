"""角色注册表服务：读取 / 管理员编辑人格 / 引用统计。

角色人格的**唯一事实源**是 config/agents.yaml（system_prompt 字段）。本服务负责：
- list_roles()：给管理端列出角色 + 人格 + 被哪些内置阶段引用；
- update_role_prompt()：管理员改人格时**保留 YAML 注释**地写回文件（不用
  yaml.safe_dump——它会抹掉 agents.yaml 里大量说明注释），并触发调用方 reload。

设计约束（对应项目硬约束）：
- **角色 id 不可改**：这里只暴露 system_prompt 的编辑，绝不提供改键名的入口——
  role 名是提示词文件名 / 覆盖键 / {phase.<role>} 占位符 / 依赖图键，改名会静默打断多处。
- **人格写回保留注释**：用精确文本块替换（定位顶层键块 + 替换 system_prompt 值）。
- **新逻辑进服务**：API 层只做转发与权限校验，文件 IO 与 YAML 处理在这里。

引用统计只读 sdlc.yaml 的内置阶段（自定义阶段的角色关联在 pipeline_service 侧，
不在此服务反复读库），避免把服务变成跨层聚合器。
"""

from __future__ import annotations

import logging
import re
import yaml
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent
AGENTS_PATH = _ROOT / "config" / "agents.yaml"
SDLC_PATH = _ROOT / "config" / "sdlc.yaml"

# 顶层键：行首字母/下划线开头、后跟冒号（角色名 / 其他顶层配置）；空行与注释不算。
_TOP_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):\s*(?:#.*)?$")


def load_roles(path: Path = None) -> Dict[str, Any]:
    """读取角色注册表（每次现读，不缓存——写回后管理端立即能看到新值）。"""
    p = path or AGENTS_PATH
    with open(p, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _builtin_role_usage() -> Dict[str, List[str]]:
    """统计内置阶段引用的角色名 → 阶段 id 列表（只读 sdlc.yaml）。"""
    with open(SDLC_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    sdlc = cfg.get("sdlc") or {}
    # 内置阶段在 sdlc.stage_catalog（list）；兼容其它版本可能用的 stages（dict/list）。
    stages = sdlc.get("stage_catalog") or sdlc.get("stages") or {}
    items = stages.items() if isinstance(stages, dict) else [
        (s.get("id"), s) for s in stages
    ]
    usage: Dict[str, List[str]] = {}
    for sid, body in items:
        roles = list((body or {}).get("roles") or [])
        for role in roles:
            if isinstance(role, str) and role.strip():
                usage.setdefault(role.strip(), []).append(str(sid))
    return usage


def list_roles(path: Path = None) -> List[Dict[str, Any]]:
    """给管理端的结构化角色列表：名称 / 人格 / 是否有人格 / 内置阶段引用。"""
    roles = load_roles(path)
    usage = _builtin_role_usage()
    out: List[Dict[str, Any]] = []
    for name, body in roles.items():
        entry = body if isinstance(body, dict) else {}
        prompt = entry.get("system_prompt") or ""
        out.append({
            "name": name,
            # 中文名（agents.yaml 的 label 字段）；缺失时回落为英文 id，前端不展示空名。
            "label": (entry.get("label") or "").strip() or name,
            "has_persona": bool(prompt.strip()),
            "system_prompt": prompt,
            "allowed_tools": entry.get("allowed_tools") or [],
            "used_by_stages": usage.get(name, []),
            "builtin": True,
        })
    return out


def _find_role_block(lines: List[str], role: str) -> tuple[int, int]:
    """定位角色顶层块的 [起始行, 结束行)（结束=下一个顶层键或文件尾）。"""
    start = None
    for i, line in enumerate(lines):
        m = _TOP_KEY_RE.match(line)
        if m and m.group(1) == role:
            start = i
            break
    if start is None:
        raise KeyError(f"角色 {role!r} 未在 agents.yaml 注册")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if _TOP_KEY_RE.match(lines[j]):
            end = j
            break
    return start, end


def update_role_prompt(role: str, new_prompt: str, path: Path = None) -> Dict[str, Any]:
    """保留注释地写回某角色的 system_prompt。

    策略：定位角色顶层块 → 在块内找 `  system_prompt:` 行 → 把从该行到块末的
    内容整体替换为规范的 `  system_prompt: |` 块（YAML 字面量，保留逐行原文）。
    若块内没有 system_prompt（如 dev_engineer 只有 allowed_tools），追加到块末。

    返回 {"role": ..., "changed": bool, "path": ...}；内容相同则不写盘（幂等，
    避免无谓 mtime 变化）。
    """
    p = path or AGENTS_PATH
    text = p.read_text(encoding="utf-8")
    lines = text.splitlines()

    start, end = _find_role_block(lines, role)
    # 块内 system_prompt 行（严格 2 空格缩进的键）
    sp_line = None
    for j in range(start + 1, end):
        if re.match(r"^  system_prompt:\s*", lines[j]):
            sp_line = j
            break

    # 构造规范的 | 块：首行 `  system_prompt: |`，正文每行缩进 4 空格。
    body = new_prompt.splitlines() or [""]
    block = ["  system_prompt: |"] + ["    " + ln if ln else "" for ln in body]

    if sp_line is not None:
        # 替换从 system_prompt 行到块末（system_prompt 视为该角色最后字段，
        # 现有 12 角色均如此；若块内其后还有别的键，会在写回时被并入人格——
        # 这是刻意约束：人格编辑器只管 system_prompt，其它字段请走配置文件）。
        new_lines = lines[:sp_line] + block + lines[end:]
    else:
        # 无 system_prompt：插到块末（allowed_tools 之后）
        new_lines = lines[:end] + block + lines[end:]

    new_text = "\n".join(new_lines) + ("\n" if text.endswith("\n") else "")
    if new_text == text:
        return {"role": role, "changed": False, "path": str(p)}
    p.write_text(new_text, encoding="utf-8")
    logger.info("角色人格已写回: role=%s path=%s", role, p)
    return {"role": role, "changed": True, "path": str(p)}
